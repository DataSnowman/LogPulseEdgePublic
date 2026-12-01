"""Upload the current runtime wheel to the configured Lakehouse's Files/wheels."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import zipfile
from contextlib import contextmanager
from email.parser import Parser
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID


API = "https://api.fabric.microsoft.com/v1"
PACKAGE = "xray_predictive_maintenance_data"


def write_json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


def _az_command(arguments: tuple[str, ...], *, windows: bool | None = None) -> list[str]:
    if windows is None:
        windows = os.name == "nt"
    if windows:
        launcher = shutil.which("az.cmd") or shutil.which("az")
        if not launcher:
            raise FileNotFoundError("Azure CLI was not found on PATH")
        launcher_path = Path(launcher)
        if launcher_path.suffix.lower() == ".cmd":
            cli_python = launcher_path.resolve().parent.parent / "python.exe"
            if not cli_python.is_file():
                raise FileNotFoundError("Azure CLI's bundled Python executable was not found")
            return [str(cli_python), "-IBm", "azure.cli", *arguments]
        return [launcher, *arguments]
    return ["az", *arguments]


def run_az(*arguments: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    started = time.perf_counter()
    try:
        return subprocess.run(
            _az_command(arguments),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    finally:
        print(
            f"Timing Azure CLI {' '.join(arguments[:2])}: "
            f"{time.perf_counter() - started:.3f}s",
            file=sys.stderr, flush=True,
        )


class AzureTokens:
    """Keep expiring Azure CLI tokens in memory for one helper invocation."""

    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def get(self, resource: str) -> str:
        return self.get_with_expiry(resource)[0]

    def get_with_expiry(self, resource: str) -> tuple[str, float]:
        with self._lock:
            cached = self._tokens.get(resource)
            if cached and time.time() < cached[1] - 120:
                return cached
            result = run_az(
                "account", "get-access-token", "--resource", resource,
                "--query", "{accessToken:accessToken,expires_on:expires_on}",
                "--only-show-errors", "--output", "json", timeout=60,
            )
            value = json.loads(result.stdout)
            token = value.get("accessToken")
            expires = float(value.get("expires_on") or 0)
            if not isinstance(token, str) or not token or expires <= time.time() + 120:
                raise ValueError("Azure CLI did not return a usable, unexpired access token")
            self._tokens[resource] = (token, expires)
            return token, expires


class StorageCredential:
    def __init__(self) -> None:
        self.tokens = AzureTokens()

    def get_token(self, *scopes: str, **kwargs):
        from azure.core.credentials import AccessToken

        if scopes != ("https://storage.azure.com/.default",):
            raise ValueError("Unexpected OneLake token scope")
        token, expires = self.tokens.get_with_expiry("https://storage.azure.com/")
        return AccessToken(token, int(expires))


_STORAGE_CREDENTIAL = StorageCredential()
_STORAGE_CLIENTS = threading.local()


def storage_request(*arguments: str):
    """Keep the helpers' CLI-shaped interface, but transfer bytes in this process."""
    try:
        from azure.core.exceptions import AzureError
        from azure.storage.filedatalake import FileSystemClient
    except ImportError as error:
        raise RuntimeError(
            "OneLake SDK dependencies are missing; run .\\scripts\\preflight.ps1 -Install "
            "(Windows) or sh scripts/preflight.sh --install (macOS/Linux)"
        ) from error

    kind, action = arguments[2:4]
    pairs = arguments[4:]
    if len(pairs) % 2:
        raise ValueError("Expected paired OneLake storage options")
    options = dict(zip(pairs[::2], pairs[1::2]))
    common = {"--account-name", "--blob-endpoint", "--auth-mode", "--file-system"}
    supported = {
        ("file", "exists"): {"--path"},
        ("file", "show"): {"--path"},
        ("file", "upload"): {"--path", "--source", "--overwrite"},
        ("file", "download"): {"--path", "--destination"},
        ("file", "list"): {"--path", "--recursive"},
        ("directory", "exists"): {"--name"},
        ("directory", "create"): {"--name"},
    }
    if (
        (kind, action) not in supported
        or len(options) * 2 != len(pairs)
        or set(options) != common | supported[(kind, action)]
        or options["--account-name"] != "onelake"
        or options["--auth-mode"] != "login"
    ):
        raise ValueError("Unsupported OneLake storage command/options")
    endpoint = urlsplit(options["--blob-endpoint"])
    host = endpoint.hostname or ""
    if (
        endpoint.scheme != "https"
        or not (host == "onelake.dfs.fabric.microsoft.com" or host.endswith("-onelake.dfs.fabric.microsoft.com"))
        or endpoint.username or endpoint.password or endpoint.port
        or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment
    ):
        raise ValueError("Unexpected OneLake storage endpoint")
    workspace_id = str(UUID(options["--file-system"]))
    if action == "upload" and options["--overwrite"] != "false":
        raise ValueError("OneLake uploads must not overwrite existing files")
    if action == "list" and options["--recursive"] not in {"true", "false"}:
        raise ValueError("Expected a boolean OneLake recursive option")

    # Each worker owns its HTTP connection pool; all workers share the token cache.
    if not hasattr(_STORAGE_CLIENTS, "clients"):
        _STORAGE_CLIENTS.clients = {}
    key = (host, workspace_id)
    if key not in _STORAGE_CLIENTS.clients:
        _STORAGE_CLIENTS.clients[key] = FileSystemClient(
            account_url=f"https://{host}", file_system_name=workspace_id,
            credential=_STORAGE_CREDENTIAL, connection_timeout=60, read_timeout=60,
        )
    filesystem = _STORAGE_CLIENTS.clients[key]
    try:
        if kind == "directory":
            directory = filesystem.get_directory_client(options["--name"])
            if action == "exists":
                return {"exists": directory.exists()}
            directory.create_directory()
            return None
        if action == "list":
            return [
                {"name": item.name}
                for item in filesystem.get_paths(
                    path=options["--path"], recursive=options["--recursive"] == "true",
                )
            ]
        remote = filesystem.get_file_client(options["--path"])
        if action == "exists":
            return {"exists": remote.exists()}
        if action == "show":
            properties = remote.get_file_properties()
            return {"etag": properties["etag"], "size": properties["size"]}
        if action == "upload":
            source = Path(options["--source"])
            with source.open("rb") as stream:
                # create_file takes the conditional header; IfMissing means existing
                # content is never replaced. upload_data leaks these kwargs to requests.
                size = source.stat().st_size
                created = remote.create_file(if_none_match="*")
                offset = 0
                while chunk := stream.read(4 * 1024 * 1024):
                    remote.append_data(chunk, offset=offset, length=len(chunk))
                    offset += len(chunk)
                remote.flush_data(size, if_match=created["etag"])
            return None
        with Path(options["--destination"]).open("xb") as stream:
            remote.download_file().readinto(stream)
        return None
    except AzureError as error:
        # Existing callers distinguish missing mirror paths from real failures by code.
        raise subprocess.CalledProcessError(
            1, ["onelake", kind, action],
            stderr=f"{getattr(error, 'error_code', '')}: {error}",
        ) from error


def az(*arguments: str):
    if arguments[:2] == ("storage", "fs"):
        started = time.perf_counter()
        try:
            return storage_request(*arguments)
        finally:
            print(
                f"Timing OneLake {' '.join(arguments[2:4])}: "
                f"{time.perf_counter() - started:.3f}s",
                file=sys.stderr, flush=True,
            )
    result = run_az(
        *arguments,
        "--only-show-errors",
        "--output",
        "json",
    )
    return json.loads(result.stdout) if result.stdout.strip() else None


def rest(url: str):
    if not url.startswith(f"{API}/"):
        raise ValueError("Unexpected Fabric API URL")
    return az(
        "rest", "--method", "get", "--resource", "https://api.fabric.microsoft.com",
        "--headers", "x-ms-fabric-skill=spark-cli", "--url", url,
    )


def guid(value, label: str) -> str:
    if not value:
        raise ValueError(f"{label} needs a discovered ID in targets.local.json")
    return str(UUID(str(value)))


def match_target(item: dict, target: dict, label: str) -> None:
    if guid(item["id"], label) != guid(target["id"], label):
        raise ValueError(f"{label} ID mismatch")
    if target.get("name") and item["displayName"] != target["name"]:
        raise ValueError(f"{label} name/ID mismatch")


def validate_wheel(wheel: Path, source: Path, version: str) -> None:
    if wheel.name != f"{PACKAGE}-{version}-py3-none-any.whl":
        raise ValueError(f"Expected the {version} runtime wheel, not {wheel.name}")
    with zipfile.ZipFile(wheel) as archive:
        metadata = Parser().parsestr(
            archive.read(f"{PACKAGE}-{version}.dist-info/METADATA").decode("utf-8")
        )
        if (
            metadata.get("Name", "").replace("_", "-") != "xray-predictive-maintenance-data"
            or metadata["Version"] != version
        ):
            raise ValueError("Wheel package/version metadata mismatch")
        expected = {f"{PACKAGE}/{path.relative_to(source).as_posix()}" for path in source.rglob("*.py")}
        packaged = {name for name in archive.namelist() if name.startswith(f"{PACKAGE}/") and name.endswith(".py")}
        if not expected or packaged != expected:
            raise ValueError("Wheel does not match the runtime source files; rebuild it")
        for name in expected:
            if archive.read(name) != (source.parent / name).read_bytes():
                raise ValueError(f"Wheel is out of date at {name}; rebuild it")


@contextmanager
def measure_stage(timings: dict[str, float] | None, name: str):
    if timings is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        timings[name] = round(time.perf_counter() - started, 3)



def copy_file(
    storage: list[str], lakehouse_id: str, source: Path, relative_path: str, *,
    diagnostics: dict | None = None, directory_prepared: bool = False, checkpoint=None,
) -> dict:
    """Copy existing bytes without overwriting different content; verify readback."""
    parts = relative_path.split("/")
    if not parts or parts[0] != "Files" or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Expected a relative Lakehouse Files path")
    remote = f"{lakehouse_id}/{relative_path}"
    timings = diagnostics.setdefault("stage_timings_seconds", {}) if diagnostics is not None else None
    with measure_stage(timings, "local_hash"):
        content = source.read_bytes()
        if diagnostics is not None:
            diagnostics["bytes"] = len(content)
        digest = hashlib.sha256(content).hexdigest()
        del content
    inputs = {"path": remote, "sha256": digest}
    saved = checkpoint.get(f"file:{remote}", inputs) if checkpoint else None
    if saved and saved["status"] == "complete":
        verified = saved["result"]
        if verified.get("readback_verified") and verified.get("etag") and verified.get("sha256") == digest:
            if az("storage", "fs", "file", "exists", *storage, "--path", remote)["exists"]:
                actual = az("storage", "fs", "file", "show", *storage, "--path", remote)
                if actual == {"etag": verified["etag"], "size": verified["size"]}:
                    print(f"Checkpoint verified: {relative_path}", flush=True)
                    return {**verified, "state": "checkpoint-reused"}
    with measure_stage(timings, "exists"):
        exists = az("storage", "fs", "file", "exists", *storage, "--path", remote)["exists"]
    if not exists:
        directory = remote.rsplit("/", 1)[0]
        if not directory_prepared:
            with measure_stage(timings, "ensure_directory"):
                if not az("storage", "fs", "directory", "exists", *storage, "--name", directory)["exists"]:
                    az("storage", "fs", "directory", "create", *storage, "--name", directory)
        with measure_stage(timings, "upload"):
            az(
                "storage", "fs", "file", "upload", *storage,
                "--path", remote, "--source", str(source), "--overwrite", "false",
            )
    before = az("storage", "fs", "file", "show", *storage, "--path", remote)
    with measure_stage(timings, "readback"):
        with tempfile.TemporaryDirectory(prefix="logpulse-copy-") as temporary:
            downloaded = Path(temporary) / source.name
            az(
                "storage", "fs", "file", "download", *storage,
                "--path", remote, "--destination", str(downloaded),
            )
            if hashlib.sha256(downloaded.read_bytes()).hexdigest() != digest:
                raise ValueError(
                    f"Remote file SHA-256 mismatch at {relative_path}; no overwrite or retry "
                    "attempted. Inspect the existing remote file before resolving the conflict."
                )
    after = az("storage", "fs", "file", "show", *storage, "--path", remote)
    if before != after or not isinstance(after.get("etag"), str) or after["size"] != source.stat().st_size:
        raise ValueError(f"Remote file changed during verification at {relative_path}; no checkpoint recorded")
    result = {
        "state": "reused" if exists else "uploaded",
        "path": relative_path,
        "sha256": digest,
        "readback_verified": True,
        **after,
    }
    if checkpoint:
        checkpoint.put(f"file:{remote}", inputs, "complete", result)
    return result


def upload_wheel(targets: dict, wheel: Path) -> dict:
    tenant = guid(targets["tenant_id"], "Tenant")
    if guid(az("account", "show", "--query", "tenantId"), "Signed-in tenant") != tenant:
        raise ValueError("Azure CLI tenant mismatch; sign in to the configured tenant")

    capacity_id = guid(targets["capacity"]["id"], "Capacity")
    capacities = []
    url = f"{API}/capacities"
    while url:
        page = rest(url)
        capacities.extend(page["value"])
        url = page.get("continuationUri")
    matches = [item for item in capacities if guid(item["id"], "Capacity") == capacity_id]
    if len(matches) != 1:
        raise ValueError("Configured existing capacity was not uniquely found")
    match_target(matches[0], targets["capacity"], "Capacity")
    if matches[0]["state"] != "Active":
        raise ValueError("Configured capacity is not Active")

    workspace_id = guid(targets["ml_workspace"]["id"], "ML workspace")
    workspace = rest(f"{API}/workspaces/{workspace_id}")
    match_target(workspace, targets["ml_workspace"], "ML workspace")
    if guid(workspace.get("capacityId"), "Workspace capacity") != capacity_id:
        raise ValueError("ML workspace is not assigned to the configured capacity")

    lakehouse_id = guid(targets["lakehouse"]["id"], "Lakehouse")
    lakehouse = rest(f"{API}/workspaces/{workspace_id}/lakehouses/{lakehouse_id}")
    match_target(lakehouse, targets["lakehouse"], "Lakehouse")
    files = urlsplit(lakehouse["properties"]["oneLakeFilesPath"])
    host = files.hostname or ""
    if (
        files.scheme not in {"abfss", "https"}
        or (files.scheme == "https" and files.username)
        or files.query or files.fragment or files.password or files.port
        or not (host == "onelake.dfs.fabric.microsoft.com" or host.endswith("-onelake.dfs.fabric.microsoft.com"))
    ):
        raise ValueError("Unexpected OneLake Files endpoint")

    storage = [
        "--account-name", "onelake", "--blob-endpoint", f"https://{host}",
        "--auth-mode", "login", "--file-system", workspace_id,
    ]
    result = copy_file(storage, lakehouse_id, wheel, f"Files/wheels/{wheel.name}")
    return {
        **result,
        "workspace_id": workspace_id,
        "lakehouse_id": lakehouse_id,
        "notebook_path": f"/lakehouse/default/Files/wheels/{wheel.name}",
    }


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    args = parser.parse_args()
    try:
        project = tomllib.loads((root / "python/pyproject.toml").read_text(encoding="utf-8"))
        version = project["project"]["version"]
        wheel = root / "fabric/build/wheels" / f"{PACKAGE}-{version}-py3-none-any.whl"
        validate_wheel(wheel, root / "python/src" / PACKAGE, version)
        targets = json.loads(args.targets.read_text(encoding="utf-8"))
        print(json.dumps(upload_wheel(targets, wheel), indent=2))
        return 0
    except subprocess.CalledProcessError as error:
        print(f"ERROR: Azure CLI failed; no retry attempted.\n{error.stderr}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("ERROR: Azure CLI timed out; inspect remote state before retrying.", file=sys.stderr)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

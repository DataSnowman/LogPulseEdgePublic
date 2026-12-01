"""Upload existing ML artifacts; never build, generate, publish the App or run notebooks."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

try:
    from . import deploy_notebooks as notebooks
    from .prepare_targets import load_variables
    from . import upload_wheel as files
    from .deployment_state import CheckpointStore, fingerprint
except ImportError:
    import deploy_notebooks as notebooks
    from prepare_targets import load_variables
    import upload_wheel as files
    from deployment_state import CheckpointStore, fingerprint


class PrerequisiteMissing(RuntimeError):
    pass


def local_artifacts(root: Path) -> tuple[dict[str, Any], Path, str, dict[str, Any]]:
    try:
        from xray_predictive_maintenance_data.fabric_support import validate_dataset
    except ImportError as error:
        raise ValueError(
            "The existing Python runtime environment is required. "
            "Prepare it separately; this upload command never installs dependencies."
        ) from error
    definitions, wheel, filename = notebooks._local_artifacts(root, require_wheel=True)
    for name, definition in definitions.items():
        if definition.get("nbformat") != 4 or not isinstance(definition.get("cells"), list):
            raise ValueError(f"Existing notebook {name} is invalid; prepare it separately")
    pilot = validate_dataset(root / "fabric/staging/pilot-gold")
    return definitions, wheel, filename, pilot["staged"]


def selected_config(root: Path) -> dict[str, Any]:
    example = json.loads(
        (root / "fabric/config/fabric-ingestion.example.json").read_text(encoding="utf-8")
    )
    local = root / "fabric/config/fabric-ingestion.local.json"
    overrides = json.loads(local.read_text(encoding="utf-8")) if local.exists() else {}
    if not isinstance(overrides, dict):
        raise ValueError("Local ingestion config must be an object")

    def apply(base: dict[str, Any], selected: dict[str, Any]) -> None:
        for key, value in selected.items():
            if key not in base:
                raise ValueError(f"Unknown local config field {key!r}; review it separately")
            if value is None or value == "":
                continue
            if type(value) is not type(base[key]):
                raise ValueError(f"Local config field {key!r} has an unexpected type")
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                apply(base[key], value)
            else:
                base[key] = copy.deepcopy(value)

    apply(example, overrides)
    return example


def initial_config(root: Path, workspace_name: str, database_name: str) -> dict[str, Any]:
    example = selected_config(root)
    source = example["app_source"]
    for key, value in (("workspace_name", workspace_name), ("sql_database_name", database_name)):
        if source.get(key) and source[key] != value:
            raise ValueError(f"Configured app_source.{key} conflicts with the verified App source")
        source[key] = value
    if not workspace_name or not database_name:
        raise ValueError("Verified App workspace and managed SQL names are required for initial config")
    version = example["models"]["approved_version"]
    if not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]*", version):
        raise ValueError("The initial model selection must be an explicit numeric version string")
    if example.get("schedule_enabled") is not False:
        raise ValueError("Scheduling must remain disabled")
    if example["batch_notebooks"] != {
        "ingestion": "02_operational_ingestion", "scoring": "03_score_operational",
    }:
        raise ValueError("Local batch notebook names conflict; review them separately, not during upload")
    return example


def verify_env(root: Path, targets: dict[str, Any]) -> None:
    selectors = {
        "FABRIC_TENANT_ID": targets.get("tenant_id"),
        "FABRIC_WORKSPACE_NAME": (targets.get("workspace") or {}).get("name"),
    }
    for section, prefix in (
        ("capacity", "FABRIC_CAPACITY"), ("app_workspace", "APP_WORKSPACE"),
        ("ml_workspace", "ML_WORKSPACE"), ("lakehouse", "ML_LAKEHOUSE"),
    ):
        for field in ("name", "id"):
            selectors[f"{prefix}_{field.upper()}"] = (targets.get(section) or {}).get(field)
    for key, value in load_variables(root).items():
        saved = selectors[key]
        if value and saved:
            if key.endswith("_ID"):
                saved = notebooks._guid(saved, key)
            if value != saved:
                raise ValueError(f"Env selector {key} conflicts with saved targets; no state changed")


def download(storage: list[str], remote: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix="logpulse-read-") as directory:
        path = Path(directory) / "readback"
        files.az(
            "storage", "fs", "file", "download", *storage,
            "--path", remote, "--destination", str(path),
        )
        return path.read_bytes()


def read_config(storage: list[str], lakehouse_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    relative = "Files/config/fabric-ingestion.json"
    remote = f"{lakehouse_id}/{relative}"
    if not files.az("storage", "fs", "file", "exists", *storage, "--path", remote)["exists"]:
        return None
    content = download(storage, remote)
    config = json.loads(content.decode("utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError("Existing remote config is not an object; it will not be overwritten")
    if not isinstance(config.get("models"), dict):
        raise ValueError("Existing remote config has no valid models object; it will not be overwritten")
    return config, {
        "state": "preserved", "path": relative,
        "sha256": hashlib.sha256(content).hexdigest(), "readback_verified": True,
        "approved_version": (config.get("models") or {}).get("approved_version"),
    }


def app_source(
    client: notebooks.FabricClient, targets: dict[str, Any], config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    target = targets.get("app_workspace") or {}
    if not target.get("id"):
        raise PrerequisiteMissing("App workspace ID is unresolved; run the Rayfin deployment lane first")
    workspace_id = notebooks._guid(target["id"], "App workspace")
    try:
        workspace = client.get(f"{notebooks.API}/workspaces/{workspace_id}").body
    except notebooks.FabricApiError as error:
        if error.status == 404:
            raise PrerequisiteMissing("App workspace is absent; run the resource/App lane first") from error
        raise
    notebooks._match_target(workspace, target, "App workspace")
    if notebooks._guid(workspace.get("capacityId"), "App capacity") != notebooks._guid(
        targets["capacity"]["id"], "Selected capacity",
    ):
        raise ValueError("App workspace is not on the selected capacity")
    configured = config.get("app_source") or {}
    if not isinstance(configured, dict):
        raise ValueError("app_source must be an object; existing config will not be changed")
    if configured.get("workspace_name") not in {None, "", workspace["displayName"]}:
        raise ValueError("Existing config points to a different App workspace; it will not be changed")
    inventory = notebooks._get_pages(client, f"{notebooks.API}/workspaces/{workspace_id}/items")
    databases = [
        item for item in inventory if item["type"] == "SQLDatabase"
        and (not configured.get("sql_database_name")
             or item["displayName"] == configured["sql_database_name"])
        and any(app["type"] == "AppBackend" and app["displayName"] == item["displayName"]
                for app in inventory)
    ]
    if not databases:
        raise PrerequisiteMissing("The matching Rayfin App/managed SQL pair is absent; deploy the App first")
    if len(databases) != 1:
        raise ValueError("App-managed SQL source is ambiguous; supply its exact name")
    notebooks._guid(databases[0]["id"], "App-managed SQL")
    return workspace, databases[0]


def mirror_columns(storage: list[str], database_id: str, schema: str, table: str) -> set[str]:
    directory = f"{database_id}/Tables/{schema}/{table}/_delta_log"
    try:
        entries = files.az(
            "storage", "fs", "file", "list", *storage, "--path", directory, "--recursive", "false",
        )
    except subprocess.CalledProcessError as error:
        if "PathNotFound" in (error.stderr or ""):
            raise PrerequisiteMissing(f"SQL mirror {schema}.{table} is not available in OneLake yet") from error
        raise
    commits = sorted(
        (entry["name"] for entry in entries if re.search(r"/[0-9]{20}\.json$", entry["name"])),
        reverse=True,
    )
    previous = None
    for path in commits:
        version = int(path.rsplit("/", 1)[1].removesuffix(".json"))
        if previous is not None and version != previous - 1:
            break
        previous = version
        metadata = [
            action["metaData"]
            for line in download(storage, path).decode("utf-8").splitlines()
            if (action := json.loads(line)).get("metaData")
        ]
        if metadata:
            fields = json.loads(metadata[-1]["schemaString"])["fields"]
            return {field["name"] for field in fields}
    raise PrerequisiteMissing(
        f"Cannot verify the current {schema}.{table} schema from available Delta JSON history; "
        "verify the mirror separately, not by creating substitute data"
    )


def catalog_tables(
    workspace_id: str, lakehouse_id: str, lakehouse_name: str, *, schema_name: str = "appdata",
) -> list[dict[str, Any]]:
    base = (
        f"https://onelake.table.fabric.microsoft.com/delta/{workspace_id}/{lakehouse_id}"
        "/api/2.1/unity-catalog/tables"
    )
    query = {"catalog_name": f"{lakehouse_name}.Lakehouse", "schema_name": schema_name}
    tables = []
    while True:
        try:
            page = files.az(
                "rest", "--method", "get", "--resource", "https://storage.azure.com/",
                "--url", f"{base}?{urlencode(query)}",
            )
        except subprocess.CalledProcessError as error:
            if any(code in (error.stderr or "") for code in ("SCHEMA_DOES_NOT_EXIST", "SCHEMA_NOT_FOUND")):
                return []
            raise
        if not isinstance(page.get("tables"), list):
            raise ValueError("OneLake catalog did not return a table inventory")
        tables.extend(page["tables"])
        if not page.get("next_page_token"):
            return tables
        query["page_token"] = page["next_page_token"]


def shortcuts(
    client: notebooks.FabricClient, targets: dict[str, Any], lakehouse: dict[str, Any],
    config: dict[str, Any], workspace: dict[str, Any], database: dict[str, Any],
) -> list[dict[str, Any]]:
    ws, lh = targets["ml_workspace"]["id"], targets["lakehouse"]["id"]
    source = config.get("app_source") or {}
    if not isinstance(source, dict):
        raise ValueError("app_source must be an object")
    schema = source.get("schema", "dbo")
    if not isinstance(schema, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ValueError("Source schema must be a simple SQL schema name")
    storage = notebooks._storage_options(workspace["id"], lakehouse)
    expected = {}
    for table, mapping in (("LogRecords", "mirror_columns"), ("LogUploads", "upload_columns")):
        columns = config[mapping]
        if not isinstance(columns, dict) or not columns:
            raise ValueError(f"{mapping} must be a nonempty column mapping")
        if any(not isinstance(value, str) or not value for value in columns.values()):
            raise ValueError(f"Every {mapping} entry must name a source column")
        actual = mirror_columns(storage, database["id"], schema, table)
        if missing := set(columns.values()) - actual:
            raise ValueError(f"SQL mirror {table} lacks configured columns: {sorted(missing)}")
        expected[table] = {
            "workspaceId": workspace["id"], "itemId": database["id"], "path": f"Tables/{schema}/{table}",
        }
    route = f"{notebooks.API}/workspaces/{ws}/items/{lh}/shortcuts"
    existing = notebooks._get_pages(client, route)
    try:
        tables = catalog_tables(ws, lh, lakehouse["displayName"])
    except subprocess.CalledProcessError as error:
        if not re.search(r'"code"\s*:\s*"PathNotFound"', error.stderr or ""):
            raise
        destination = notebooks._storage_options(ws, lakehouse)
        if files.az(
            "storage", "fs", "directory", "exists", *destination,
            "--name", f"{lh}/Tables/appdata",
        )["exists"]:
            raise
        tables = []
    missing = []
    for name, target in expected.items():
        matches = [
            item for item in existing if item["name"].casefold() == name.casefold()
            and item["path"].strip("/").casefold() == "tables/appdata"
        ]
        if len(matches) > 1:
            raise ValueError(f"Duplicate appdata.{name} shortcuts")
        if matches:
            if matches[0].get("target", {}).get("oneLake") != target:
                raise ValueError(f"appdata.{name} points to a different source; no overwrite attempted")
        elif any(item["name"].casefold() == name.casefold() for item in tables):
            raise ValueError(f"appdata.{name} is an existing table, not the expected shortcut")
        else:
            missing.append(name)
    for name in missing:
        response = client.request("POST", route + "?shortcutConflictPolicy=Abort", {
            "path": "Tables/appdata", "name": name, "target": {"oneLake": expected[name]},
        })
        notebooks._wait_for_definition_write(client, response)
    verified = notebooks._get_pages(client, route) if missing else existing
    tables = catalog_tables(ws, lh, lakehouse["displayName"]) if missing else tables
    for name, target in expected.items():
        if not any(item["name"] == name and item["path"].strip("/") == "Tables/appdata"
                   and item.get("target", {}).get("oneLake") == target for item in verified):
            raise ValueError(f"Shortcut readback mismatch for appdata.{name}")
        if not any(item["name"] == name and item.get("data_source_format", "").upper() == "DELTA"
                   for item in tables):
            raise PrerequisiteMissing(f"appdata.{name} is not visible as DELTA in the catalog yet")
    return [
        {"name": f"appdata.{name}", "state": "created" if name in missing else "reused", "target": target}
        for name, target in expected.items()
    ]


def deploy_notebook_artifacts(client, targets, definitions, filename, checkpoint, workers, record):
    def signature(definition):
        return fingerprint({
            "cells": notebooks._cell_signature(definition),
            "lakehouse": (definition.get("metadata") or {}).get("dependencies", {}).get("lakehouse"),
        })

    pending = {}
    reused = []
    inputs = {
        name: {"definition": definition, "wheel": filename}
        for name, definition in definitions.items()
    }
    workspace = targets["ml_workspace"]["id"]
    for name in definitions:
        saved = checkpoint.get(f"notebook-definition:{name}", inputs[name])
        if saved and saved["status"] == "complete":
            item_id = notebooks._guid(saved["result"]["id"], f"Notebook {name}")
            item = client.get(f"{notebooks.API}/workspaces/{workspace}/items/{item_id}").body or {}
            if (item.get("id") != item_id or item.get("displayName") != name
                    or item.get("type") != "Notebook" or not saved["result"].get("readback_verified")):
                raise ValueError(f"Checkpointed notebook {name} no longer matches Fabric inventory")
            actual, _ = notebooks._get_definition(client, workspace, item_id)
            if signature(actual) != saved["remote_sha256"]:
                raise ValueError(f"Notebook {name} changed remotely after verification; inspect before resuming")
            item = {**saved["result"], "state": "checkpoint-reused"}
            record(item)
            reused.append(item)
        else:
            pending[name] = definitions[name]

    def verified(item):
        record(item)
        if item.get("readback_verified"):
            actual, _ = notebooks._get_definition(client, workspace, item["id"])
            checkpoint.put(
                f"notebook-definition:{item['displayName']}", inputs[item["displayName"]],
                "complete", item, remote_sha256=signature(actual),
            )

    result = notebooks.deploy_only(
        targets, pending, filename, client, workers=workers, on_result=verified,
    ) if pending else {"notebooks": [], "execution_started": False}
    result["notebooks"] += reused
    return result


def deploy(root: Path, targets: dict[str, Any], output: Path, *, workers: int = 3,
           checkpoint_path: Path | None = None, stage: str = "all",
           wait_for_mirror: int = 0) -> dict[str, Any]:
    started = time.perf_counter()
    if output.exists():
        raise ValueError("The evidence file already exists; choose a new --output path to preserve it")
    if stage not in {"all", "artifacts", "source", "config"} or wait_for_mirror < 0:
        raise ValueError("Invalid ML stage or mirror wait timeout")
    verify_env(root, targets)
    definitions, wheel, filename, pilot = local_artifacts(root)
    if not 1 <= workers <= 10:
        raise ValueError("Upload workers must be between 1 and 10")
    client = notebooks.FabricClient()
    _, _, lakehouse, ws, lh = notebooks._target_resources(client, targets)
    if not lakehouse["properties"].get("defaultSchema"):
        raise ValueError("The actual ML Lakehouse must be schema-enabled")
    storage = notebooks._storage_options(ws, lakehouse)
    checkpoint = CheckpointStore(checkpoint_path, targets)
    result: dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "workspace_id": ws, "lakehouse_id": lh, "files": {}, "notebooks": {},
        "timings_seconds": {}, "app_publication": "not requested by ML upload",
        "notebook_execution": "not run; manual next step",
    }
    evidence_lock = threading.RLock()

    def save() -> None:
        with evidence_lock:
            files.write_json_atomic(output, result)

    def record_notebook(item: dict[str, Any]) -> None:
        with evidence_lock:
            result["notebooks"][item["displayName"]] = item
            files.write_json_atomic(output, result)

    def failure(phase: str, error: Exception, diagnostics: dict | None = None) -> None:
        result[phase] = {
            "state": "prerequisite-missing" if isinstance(error, PrerequisiteMissing) else "failed",
            "error": str(error),
            **(diagnostics or {}),
        }
        print(f"ERROR: {phase}: {error}", file=sys.stderr)
        save()

    errors = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)
    try:
        version = pilot["dataset_version"]
        staged = root / "fabric/staging/pilot-gold"
        copies = [] if stage in {"source", "config"} else [
            (path, f"Files/pilot-gold/{version}/{path.relative_to(staged).as_posix()}")
            for path in sorted(staged.rglob("*")) if path.is_file()
        ] + [(wheel, f"Files/wheels/{filename}")]
        directories = {
            relative.rsplit("/", 1)[0] for _, relative in copies
        }
        if copies:
            directories |= {"Files/pilot-gold", f"Files/pilot-gold/{version}"}
        blocked: dict[str, str] = {}
        phase = time.perf_counter()
        def ensure_directory(directory: str) -> str | None:
            try:
                remote = f"{lh}/{directory}"
                if not files.az("storage", "fs", "directory", "exists", *storage, "--name", remote)["exists"]:
                    files.az("storage", "fs", "directory", "create", *storage, "--name", remote)
                return None
            except errors as error:
                return f"{directory}\0{error}"

        depth_directories = sorted(directories, key=lambda value: (value.count("/"), value))
        for depth in sorted({directory.count("/") for directory in depth_directories}):
            level = [
                directory for directory in depth_directories
                if directory.count("/") == depth
                and not any(directory == parent or directory.startswith(parent + "/") for parent in blocked)
            ]
            if not level:
                continue
            with ThreadPoolExecutor(max_workers=min(workers, len(level))) as pool:
                pending = {pool.submit(ensure_directory, directory): directory for directory in level}
                for future in as_completed(pending):
                    directory = pending[future]
                    directory_failure = future.result()
                    if directory_failure:
                        failed_directory, error_text = directory_failure.split("\0", 1)
                        blocked[failed_directory] = error_text
                        print(f"ERROR: {failed_directory}: {error_text}", file=sys.stderr)
        result["timings_seconds"]["file_directory_preparation"] = round(time.perf_counter() - phase, 3)
        allowed = []
        for path, relative in copies:
            reason = next(
                (error for parent, error in blocked.items() if relative.startswith(parent + "/")), None,
            )
            if reason:
                result["files"][relative] = {"path": relative, "state": "failed", "error": reason}
            else:
                allowed.append((path, relative))
        save()
        file_diagnostics: dict[str, dict] = {relative: {} for _, relative in allowed}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {
                pool.submit(files.copy_file, storage, lh, path, relative,
                            diagnostics=file_diagnostics[relative],
                            directory_prepared=True, checkpoint=checkpoint): relative
                for path, relative in allowed
            }
            for future in as_completed(pending):
                relative = pending[future]
                try:
                    result["files"][relative] = future.result()
                except errors as error:
                    result["files"][relative] = {"path": relative, "state": "failed", "error": str(error)}
                    print(f"ERROR: {relative}: {error}", file=sys.stderr)
                result["files"][relative].update(file_diagnostics[relative])
                save()
        result["timings_seconds"]["files"] = round(time.perf_counter() - phase, 1)

        notebook_phase = time.perf_counter()
        notebook_pool = ThreadPoolExecutor(max_workers=1)
        notebook_future = None if stage in {"source", "config"} else notebook_pool.submit(
            deploy_notebook_artifacts, client, targets, definitions, filename,
            checkpoint, workers, record_notebook,
        )

        config = None
        source = None
        phase = time.perf_counter()
        config_diagnostics: dict = {}
        try:
            existing = read_config(storage, lh) if stage != "artifacts" else None
            if stage == "artifacts":
                result["config"] = {"state": "not-requested"}
                result["shortcuts"] = {"state": "not-requested"}
            elif existing:
                config, result["config"] = existing
                save()
            else:
                base = selected_config(root)
                source = app_source(client, targets, base)
                config = initial_config(root, source[0]["displayName"], source[1]["displayName"])
                with tempfile.TemporaryDirectory(prefix="logpulse-config-") as directory:
                    path = Path(directory) / "fabric-ingestion.json"
                    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
                    result["config"] = files.copy_file(
                        storage, lh, path, "Files/config/fabric-ingestion.json", diagnostics=config_diagnostics,
                    )
                    result["config"].update(config_diagnostics)
                    result["config"]["approved_version"] = config["models"]["approved_version"]
                save()
        except errors as error:
            failure("config", error, config_diagnostics)
            config = None
        result["timings_seconds"]["config"] = round(time.perf_counter() - phase, 1)
        if stage == "config":
            result["shortcuts"] = {"state": "not-requested"}
        if config is not None:
            phase = time.perf_counter()
            try:
                source = source or app_source(client, targets, config)
                app_workspace, sql_database = source
                result["app_source"] = {
                    "workspace": {
                        "id": app_workspace["id"],
                        "displayName": app_workspace["displayName"],
                    },
                    "sql_database": {
                        "id": sql_database["id"],
                        "displayName": sql_database["displayName"],
                        "type": sql_database.get("type", "SQLDatabase"),
                    },
                }
                if stage == "config":
                    save()
                    verified_shortcuts = None
                else:
                    deadline = time.monotonic() + wait_for_mirror
                    while True:
                        try:
                            verified_shortcuts = shortcuts(client, targets, lakehouse, config, *source)
                            break
                        except PrerequisiteMissing:
                            if time.monotonic() >= deadline:
                                raise
                            print("Waiting up to 30s for the SQL mirror; artifacts are already checkpointed.", flush=True)
                            time.sleep(min(30, max(0, deadline - time.monotonic())))
                    result["shortcuts"] = {"state": "verified", "items": verified_shortcuts}
                    checkpoint.put("shortcuts", {"config_sha256": result["config"]["sha256"],
                                                "sql_database_id": sql_database["id"]},
                                   "complete", result["shortcuts"])
                    save()
            except errors as error:
                failure("shortcuts", error)
            result["timings_seconds"]["shortcuts"] = round(time.perf_counter() - phase, 1)
        elif stage not in {"artifacts", "config"}:
            result["shortcuts"] = {"state": "prerequisite-missing", "error": "Valid config/source required"}
        try:
            result["notebook_deployment"] = notebook_future.result() if notebook_future else {"state": "not-requested"}
        except errors as error:
            failure("notebook_deployment", error)
        finally:
            notebook_pool.shutdown(wait=True)
        result["timings_seconds"]["notebooks"] = round(time.perf_counter() - notebook_phase, 1)
        failed_files = any(item["state"] == "failed" for item in result["files"].values())
        failed_phases = any(
            result[key].get("state") in {"failed", "prerequisite-missing"}
            for key in ("config", "shortcuts", "notebook_deployment")
        )
        result["state"] = "partial" if failed_files or failed_phases else "verified"
        return result
    finally:
        result["timings_seconds"]["total"] = round(time.perf_counter() - started, 1)
        result.setdefault("state", "failed")
        save()
        summary = root / "fabric/build/deployment-summary.md"
        lines = [
            "", f"## ML artifact upload {result['started_at']}", "",
            f"- Result: **{result['state']}**. App publication: not requested.",
            f"- Evidence: `{output.name}`.",
            f"- ML workspace: https://app.fabric.microsoft.com/groups/{ws}/list",
            f"- Lakehouse: https://app.fabric.microsoft.com/groups/{ws}/lakehouses/{lh}",
        ]
        for item in result["files"].values():
            lines.append(f"- `{item.get('path', 'File')}`: {item['state']}; SHA-256 `{item.get('sha256', 'unverified')}`.")
        for item in result["notebooks"].values():
            lines.append(f"- {item['displayName']}: {item['state']}. {item.get('url', '')}")
        for key in ("config", "shortcuts", "notebook_deployment"):
            if result.get(key, {}).get("error"):
                lines.append(f"- {key}: {result[key]['error']}")
        if result.get("config", {}).get("sha256"):
            lines.append(
                f"- Config: {result['config']['state']}; SHA-256 `{result['config']['sha256']}`; "
                f"model selection `{result['config'].get('approved_version')}`."
            )
        lines.append(f"- Timings (seconds): `{json.dumps(result['timings_seconds'], sort_keys=True)}`.")
        lines += [
            "- Notebook execution and browser/upload testing: not run; manual next steps.",
            "- [README manual next steps](../../README.md#after-deployment-manual-next-steps).", "",
        ]
        with summary.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(lines))


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-local", action="store_true", help="Read-only existing-artifact validation")
    mode.add_argument("--upload", action="store_true", help="Upload existing artifacts to saved verified targets")
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    parser.add_argument("--output", type=Path, help="New evidence path; existing files are never replaced")
    parser.add_argument("--workers", type=int, default=10, choices=range(1, 11))
    parser.add_argument("--checkpoint", type=Path, help="Durable per-file and notebook-definition state")
    parser.add_argument("--stage", choices=("all", "artifacts", "source", "config"), default="all")
    parser.add_argument("--wait-for-mirror", type=int, default=0,
                        help="Wait only for mirror prerequisites, without repeating uploads")
    args = parser.parse_args()
    try:
        if args.check_local:
            definitions, wheel, _, pilot = local_artifacts(root)
            result = {
                "state": "existing-artifacts-verified", "notebooks": list(definitions),
                "wheel": wheel.name, "pilot": pilot["dataset_version"],
                "builds_started": False, "network_used": False,
            }
        else:
            output = args.output or root / "fabric/build" / (
                "ml-artifact-deployment-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".json"
            )
            result = deploy(root, notebooks._load_targets(args.targets), output, workers=args.workers,
                            checkpoint_path=args.checkpoint, stage=args.stage,
                            wait_for_mirror=args.wait_for_mirror)
        print(json.dumps(result, indent=2))
        return 0 if result["state"] != "partial" else 1
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}. No automatic build, install or write retry was attempted.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

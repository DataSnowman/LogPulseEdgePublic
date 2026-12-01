"""Safely deploy and run the predictive-maintenance notebooks in Fabric."""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import UUID

try:
    from .deployment_state import CheckpointStore
    from .upload_wheel import AzureTokens, PACKAGE, az, measure_stage, run_az, upload_wheel, validate_wheel
except ImportError:
    from deployment_state import CheckpointStore
    from upload_wheel import AzureTokens, PACKAGE, az, measure_stage, run_az, upload_wheel, validate_wheel


API = "https://api.fabric.microsoft.com/v1"
RUN_ORDER = (
    "00_load_pilot",
    "01_train_evaluate",
    "02_operational_ingestion",
    "03_score_operational",
    "native_endpoint_demo",
)
RUN_STAGES = {
    "load": RUN_ORDER[:1],
    "prepare": RUN_ORDER[:2],
    "operational": RUN_ORDER[2:],
}
WHEEL_CELL_PREFIX = '%pip install "/lakehouse/default/Files/wheels/'
APPROVED_MODEL_GUARD_TAG = "logpulse-verify-approved-model-v1"
APPROVED_MODEL_GUARD_SOURCE = '''import json
from pathlib import Path

from mlflow import MlflowClient
from mlflow.exceptions import MlflowException

_approved_config = json.loads(Path("/lakehouse/default/Files/config/fabric-ingestion.json").read_text())
_approved_model = _approved_config.get("models", {})
if _approved_model.get("model_name") != "XRayMaintenanceModel" or str(_approved_model.get("approved_version")) != "1":
    raise RuntimeError("Training must retain the approved XRayMaintenanceModel version 1 selection")
try:
    _preexisting_approved_version = MlflowClient().get_model_version("XRayMaintenanceModel", "1")
except MlflowException as error:
    raise RuntimeError("Approved XRayMaintenanceModel version 1 must exist before training; refusing to treat a new candidate as approved") from error
if _preexisting_approved_version.status != "READY":
    raise RuntimeError("Approved XRayMaintenanceModel version 1 is not READY before training")
print("Verified the pre-existing XRayMaintenanceModel version 1 before candidate training")
'''
ACTIVE_JOB_STATES = {"NotStarted", "Pending", "Queued", "Preparing", "InProgress", "Running"}
SUCCESS_JOB_STATES = {"Completed", "Succeeded"}
FAILED_JOB_STATES = {"Cancelled", "Canceled", "Failed", "Error"}
OPERATION_SUCCESS_STATES = {"Succeeded", "Completed"}
OPERATION_FAILED_STATES = {"Failed", "Cancelled", "Canceled"}
POLL_TIMEOUT_SECONDS = 4 * 60 * 60
# Fabric's Retry-After hints can be tens of seconds; polling sooner is cheap and removes idle gaps between notebooks.
POLL_MAX_DELAY_SECONDS = 5
# Each deploy-only worker scopes this counter to its own notebook.
_NOTEBOOK_DIAGNOSTICS: ContextVar[dict[str, Any] | None] = ContextVar("notebook_diagnostics", default=None)


def read_json_utf8_sig(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


@dataclass(frozen=True)
class NotebookSpec:
    filename: str
    display_name: str
    install_wheel: bool = False
    require_approved_v1: bool = False


NOTEBOOKS = (
    NotebookSpec("00_load_pilot.ipynb", "00_load_pilot", True),
    NotebookSpec("01_train_evaluate.ipynb", "01_train_evaluate", True, True),
    NotebookSpec("02_operational_ingestion.ipynb", "02_operational_ingestion", True),
    NotebookSpec("03_score_operational.ipynb", "03_score_operational", True),
    NotebookSpec("run_operational_batch.ipynb", "run_operational_batch"),
    NotebookSpec(
        "native_endpoint_demo.ipynb",
        "native_endpoint_demo",
    ),
)
LEGACY_NOTEBOOK_NAMES = {
    "02_train_evaluate": "01_train_evaluate",
    "01_operational_ingestion": "02_operational_ingestion",
    "04_run_batch": "run_operational_batch",
    "LoadXRayMaintenanceData": "00_load_pilot",
    "TrainXRayMaintenanceModel": "01_train_evaluate",
    "BuildXRayMaintenanceFeatures": "02_operational_ingestion",
    "InferXRayMaintenance": "03_score_operational",
    "RunXRayMaintenanceBatch": "run_operational_batch",
}


class FabricApiError(RuntimeError):
    def __init__(self, status: int, url: str, message: str, retry_after: int | None = None):
        super().__init__(f"Fabric API {status} for {url}: {message}")
        self.status = status
        self.url = url
        self.retry_after = retry_after


@dataclass
class FabricResponse:
    status: int
    headers: Any
    body: Any


class FabricClient:
    def __init__(self, *, skill_name: str = "spark-cli") -> None:
        self._opener = urlopen
        self.tokens = AzureTokens()
        self.skill_name = skill_name

    @staticmethod
    def validate_url(url: str) -> None:
        parts = urlsplit(url)
        host = parts.hostname or ""
        is_fabric_api = host in ("api.fabric.microsoft.com", "msitapi.fabric.microsoft.com")
        is_fabric_redirect = (
            host.startswith(("wabi-", "df-"))
            and host.endswith("-redirect.analysis.windows.net")
        )
        if (
            parts.scheme != "https"
            or not (is_fabric_api or is_fabric_redirect)
            or parts.username
            or parts.password
            or parts.port
        ):
            raise ValueError(f"Unexpected Fabric API URL: {url}")

    def _access_token(self) -> str:
        return self.tokens.get("https://api.fabric.microsoft.com")

    def request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> FabricResponse:
        self.validate_url(url)
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self._access_token()}",
            "Accept": "application/json",
            "x-ms-fabric-skill": self.skill_name,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(request, timeout=60) as response:
                body = response.read()
                parsed = json.loads(body) if body else None
                return FabricResponse(response.status, response.headers, parsed)
        except HTTPError as error:
            diagnostics = _NOTEBOOK_DIAGNOSTICS.get()
            if diagnostics is not None and error.code == 429:
                diagnostics["http_429_count"] += 1
            raw = error.read()
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                body = {"message": raw.decode("utf-8", errors="replace")}
            retry_after = _retry_after(error.headers)
            message = body.get("message") or body.get("errorCode") or str(body)
            raise FabricApiError(error.code, url, str(message), retry_after) from error
        except URLError as error:
            raise RuntimeError(f"Fabric request failed for {url}: {error.reason}") from error

    def get(self, url: str) -> FabricResponse:
        attempts = 0
        while True:
            try:
                return self.request("GET", url)
            except FabricApiError as error:
                if error.status != 429 or attempts >= 3:
                    raise
                time.sleep(error.retry_after or min(30 * (2 ** attempts), 120))
                attempts += 1

    def wait_for_operation(self, location: str, retry_after: int | None) -> dict[str, Any]:
        self.validate_url(location)
        deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
        delay = min(retry_after or 1, POLL_MAX_DELAY_SECONDS)
        while time.monotonic() < deadline:
            time.sleep(max(1, delay))
            response = self.get(location)
            operation = response.body or {}
            status = operation.get("status")
            if status in OPERATION_SUCCESS_STATES:
                return operation
            if status in OPERATION_FAILED_STATES:
                raise RuntimeError(f"Fabric operation failed: {operation}")
            delay = min(_retry_after(response.headers) or min(10, max(2, delay * 2)), POLL_MAX_DELAY_SECONDS)
        raise TimeoutError(f"Timed out waiting for Fabric operation at {location}")


def _retry_after(headers: Any) -> int | None:
    value = headers.get("Retry-After") if headers else None
    try:
        return max(1, int(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _guid(value: Any, label: str) -> str:
    if not value:
        raise ValueError(f"{label} needs an ID in targets.local.json")
    try:
        return str(UUID(str(value)))
    except ValueError as error:
        raise ValueError(f"{label} ID is not a valid GUID") from error


def _match_target(item: dict[str, Any], target: dict[str, Any], label: str) -> None:
    if _guid(item.get("id"), label) != _guid(target.get("id"), label):
        raise ValueError(f"{label} ID mismatch")
    if target.get("name") and item.get("displayName") != target["name"]:
        raise ValueError(f"{label} name/ID mismatch")


def _get_pages(client: FabricClient, url: str) -> list[dict[str, Any]]:
    items = []
    while url:
        response = client.get(url)
        page = response.body or {}
        items.extend(page.get("value", []))
        continuation_uri = page.get("continuationUri")
        continuation_token = page.get("continuationToken")
        if continuation_uri:
            client.validate_url(continuation_uri)
            url = continuation_uri
        elif continuation_token:
            parts = urlsplit(url)
            query = dict(parse_qsl(parts.query))
            query["continuationToken"] = continuation_token
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
        else:
            url = ""
    return items


def _list_notebooks(client: FabricClient, workspace_id: str) -> list[dict[str, Any]]:
    return _get_pages(client, f"{API}/workspaces/{workspace_id}/items?type=Notebook")


def _list_jobs(
    client: FabricClient,
    workspace_id: str,
    item_id: str,
) -> list[dict[str, Any]]:
    url = f"{API}/workspaces/{workspace_id}/items/{item_id}/jobs/instances"
    return _get_pages(client, url)


def _tenant_id() -> str:
    result = run_az(
        "account", "show", "--query", "tenantId", "--only-show-errors", "--output", "tsv",
        timeout=60,
    )
    return _guid(result.stdout.strip(), "Signed-in tenant")


def _target_resources(
    client: FabricClient,
    targets: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, str]:
    tenant_id = _guid(targets.get("tenant_id"), "Tenant")
    if _tenant_id() != tenant_id:
        raise ValueError("Azure CLI tenant mismatch; sign in to the configured tenant")

    capacity_target = targets["capacity"]
    capacity_id = _guid(capacity_target.get("id"), "Capacity")
    capacities = _get_pages(client, f"{API}/capacities")
    capacity_matches = [item for item in capacities if _guid(item.get("id"), "Capacity") == capacity_id]
    if len(capacity_matches) != 1:
        raise ValueError("Configured existing capacity was not uniquely found")
    capacity = capacity_matches[0]
    _match_target(capacity, capacity_target, "Capacity")
    if capacity.get("state") != "Active":
        raise ValueError("Configured capacity is not Active")

    workspace_target = targets["ml_workspace"]
    workspace_id = _guid(workspace_target.get("id"), "ML workspace")
    workspace_response = client.get(f"{API}/workspaces/{workspace_id}")
    workspace = workspace_response.body or {}
    _match_target(workspace, workspace_target, "ML workspace")
    if _guid(workspace.get("capacityId"), "Workspace capacity") != capacity_id:
        raise ValueError("ML workspace is not assigned to the configured capacity")

    lakehouse_target = targets["lakehouse"]
    lakehouse_id = _guid(lakehouse_target.get("id"), "Lakehouse")
    lakehouse_response = client.get(
        f"{API}/workspaces/{workspace_id}/lakehouses/{lakehouse_id}"
    )
    lakehouse = lakehouse_response.body or {}
    _match_target(lakehouse, lakehouse_target, "Lakehouse")
    if lakehouse_target.get("enable_schemas") is not True:
        raise ValueError("targets.local.json must identify a schema-enabled ML Lakehouse")
    if not (lakehouse.get("properties") or {}).get("oneLakeFilesPath"):
        raise ValueError("Fabric did not return the ML Lakehouse OneLake Files path")
    return capacity, workspace, lakehouse, workspace_id, lakehouse_id


def _storage_options(workspace_id: str, lakehouse: dict[str, Any]) -> list[str]:
    files = urlsplit(lakehouse["properties"]["oneLakeFilesPath"])
    host = files.hostname or ""
    if (
        files.scheme not in {"abfss", "https"}
        or (files.scheme == "https" and files.username)
        or files.query or files.fragment or files.password or files.port
        or not (
            host == "onelake.dfs.fabric.microsoft.com"
            or host.endswith("-onelake.dfs.fabric.microsoft.com")
        )
    ):
        raise ValueError("Unexpected OneLake Files endpoint")
    return [
        "--account-name", "onelake",
        "--blob-endpoint", f"https://{host}",
        "--auth-mode", "login",
        "--file-system", workspace_id,
    ]


def _read_remote_config(
    workspace_id: str,
    lakehouse_id: str,
    lakehouse: dict[str, Any],
    *,
    require_approved_model: bool = True,
) -> dict[str, Any]:
    storage = _storage_options(workspace_id, lakehouse)
    remote_path = f"{lakehouse_id}/Files/config/fabric-ingestion.json"
    if not az("storage", "fs", "file", "exists", *storage, "--path", remote_path).get("exists"):
        raise ValueError("Required Lakehouse Files/config/fabric-ingestion.json is missing")
    with tempfile.TemporaryDirectory(prefix="logpulse-notebooks-") as directory:
        local_path = Path(directory) / "fabric-ingestion.json"
        az(
            "storage", "fs", "file", "download", *storage,
            "--path", remote_path, "--destination", str(local_path),
        )
        config = json.loads(local_path.read_text(encoding="utf-8"))
    models = config.get("models") or {}
    if models.get("model_name") != "XRayMaintenanceModel":
        raise ValueError("Lakehouse config must identify XRayMaintenanceModel")
    if require_approved_model and str(models.get("approved_version")) != "1":
        raise ValueError("Lakehouse config must reference approved XRayMaintenanceModel version 1")
    for key in ("feature_snapshots", "batch_watermarks", "predictions"):
        if not (config.get("tables") or {}).get(key):
            raise ValueError(f"Lakehouse config is missing tables.{key}")
    return config


def preflight(
    client: FabricClient,
    targets: dict[str, Any],
    notebooks: dict[str, dict[str, Any]] | None = None,
    *,
    notebook_items_out: list[dict[str, Any]] | None = None,
    remote_definitions_out: dict[str, dict[str, Any]] | None = None,
    require_approved_model: bool = True,
    require_config: bool = True,
) -> dict[str, Any]:
    capacity, workspace, lakehouse, workspace_id, lakehouse_id = _target_resources(client, targets)
    config = _read_remote_config(
        workspace_id,
        lakehouse_id,
        lakehouse,
        require_approved_model=require_approved_model,
    ) if require_config else {}
    approved_version = (config.get("models") or {}).get("approved_version")
    result = {
        "capacity": capacity.get("displayName"),
        "workspace": workspace.get("displayName"),
        "lakehouse": lakehouse.get("displayName"),
        "approved_model": (config.get("models") or {}).get("model_name"),
        "approved_version": str(approved_version) if approved_version is not None else None,
        "workspace_id": workspace_id,
        "lakehouse_id": lakehouse_id,
    }
    if notebooks is not None:
        items = _list_notebooks(client, workspace_id)
        if notebook_items_out is not None:
            notebook_items_out.extend(items)
        result["notebooks"] = _validate_remote_notebooks(
            client,
            workspace_id,
            notebooks,
            items=items,
            remote_definitions=remote_definitions_out,
        )
    return result


def _source_text(cell: dict[str, Any]) -> str:
    source = cell.get("source", [])
    return "".join(source) if isinstance(source, list) else str(source)


def _cell_signature(notebook: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (cell.get("cell_type", ""), _source_text(cell))
        for cell in notebook.get("cells", [])
    )


def _is_managed_wheel_cell(cell: dict[str, Any]) -> bool:
    if cell.get("cell_type") != "code":
        return False
    source = _source_text(cell).strip()
    return (
        source.startswith(WHEEL_CELL_PREFIX)
        and source.endswith('.whl"')
        and "\n" not in source
    )


def _without_managed_cells(notebook: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(notebook)
    result["cells"] = [
        cell for cell in result.get("cells", [])
        if not _is_managed_wheel_cell(cell) and not _is_approved_model_guard(cell)
    ]
    return result


def _validate_remote_notebooks(
    client: FabricClient,
    workspace_id: str,
    notebooks: dict[str, dict[str, Any]],
    *,
    items: list[dict[str, Any]] | None = None,
    remote_definitions: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    if items is None:
        items = _list_notebooks(client, workspace_id)
    _reject_legacy_notebooks(items, set(notebooks))
    result = []
    specs = [spec for spec in NOTEBOOKS if spec.display_name in notebooks]
    for spec in specs:
        matches = [
            item for item in items
            if item.get("displayName") == spec.display_name
        ]
        if len(matches) > 1:
            raise ValueError(f"Multiple Notebook items named {spec.display_name!r} exist")
        if not matches:
            result.append({"displayName": spec.display_name, "state": "will-create"})
            continue
        item_id = _guid(matches[0].get("id"), f"Notebook {spec.display_name}")
        remote, _ = _get_definition(client, workspace_id, item_id)
        if remote_definitions is not None:
            remote_definitions[item_id] = remote
        if _cell_signature(_without_managed_cells(remote)) != _cell_signature(
            _without_managed_cells(notebooks[spec.display_name])
        ):
            raise ValueError(
                f"Remote notebook {spec.display_name!r} has different cell content; "
                "inspect it before updating rather than overwriting operator changes"
            )
        result.append({"displayName": spec.display_name, "state": "will-reuse"})
    return result


def _reject_legacy_notebooks(
    items: list[dict[str, Any]], selected_names: set[str],
) -> None:
    for item in items:
        old_name = item.get("displayName")
        new_name = LEGACY_NOTEBOOK_NAMES.get(old_name)
        if new_name in selected_names:
            raise ValueError(
                f"Existing notebook {old_name!r} uses a legacy name for {new_name!r}; "
                "this checkout's names apply to future deployments only. "
                "Use the existing deployment's checkout or explicitly migrate its "
                "notebook names and batch configuration before deploying here. "
                "No notebook will be renamed or duplicated automatically"
            )


def _set_lakehouse(
    notebook: dict[str, Any],
    workspace_id: str,
    lakehouse_id: str,
    lakehouse_name: str,
) -> None:
    metadata = notebook.setdefault("metadata", {})
    dependencies = metadata.setdefault("dependencies", {})
    if not isinstance(dependencies, dict):
        raise ValueError("Notebook metadata.dependencies is not an object")
    lakehouse = dependencies.setdefault("lakehouse", {})
    if not isinstance(lakehouse, dict):
        raise ValueError("Notebook Lakehouse dependency metadata is not an object")
    lakehouse.update({
        "known_lakehouses": [{"id": lakehouse_id}],
        "default_lakehouse": lakehouse_id,
        "default_lakehouse_name": lakehouse_name,
        "default_lakehouse_workspace_id": workspace_id,
    })


def _ensure_wheel_cell(notebook: dict[str, Any], wheel_filename: str) -> None:
    cells = notebook.get("cells")
    if not isinstance(cells, list):
        raise ValueError("Notebook has no cells array")
    managed = [index for index, cell in enumerate(cells) if _is_managed_wheel_cell(cell)]
    source = f'{WHEEL_CELL_PREFIX}{wheel_filename}"\n'
    if managed:
        first = managed[0]
        cell = cells[first]
        if _source_text(cell) != source:
            cell["source"] = [source]
        for index in reversed(managed[1:]):
            del cells[index]
        del cells[first]
        insertion = next(
            (index for index, existing in enumerate(cells) if existing.get("cell_type") == "code"),
            len(cells),
        )
        cells.insert(insertion, cell)
        return
    insertion = next(
        (index for index, cell in enumerate(cells) if cell.get("cell_type") == "code"),
        len(cells),
    )
    cell_id = hashlib.sha1(f"runtime-wheel:{wheel_filename}".encode("utf-8")).hexdigest()[:8]
    cells.insert(insertion, {
        "cell_type": "code",
        "execution_count": None,
        "id": cell_id,
        "metadata": {},
        "outputs": [],
        "source": [source],
    })


def _is_approved_model_guard(cell: dict[str, Any]) -> bool:
    return (
        cell.get("cell_type") == "code"
        and APPROVED_MODEL_GUARD_TAG in (cell.get("metadata") or {}).get("tags", [])
    )


def _ensure_approved_model_guard(notebook: dict[str, Any]) -> None:
    cells = notebook.get("cells")
    if not isinstance(cells, list):
        raise ValueError("Notebook has no cells array")
    managed = [index for index, cell in enumerate(cells) if _is_approved_model_guard(cell)]
    if managed:
        cell = cells[managed[0]]
        for index in reversed(managed):
            del cells[index]
    else:
        cell = {
            "cell_type": "code",
            "execution_count": None,
            "id": hashlib.sha1(APPROVED_MODEL_GUARD_TAG.encode("utf-8")).hexdigest()[:8],
            "metadata": {},
            "outputs": [],
        }
    cell["source"] = APPROVED_MODEL_GUARD_SOURCE.splitlines(keepends=True)
    cell["metadata"] = dict(cell.get("metadata") or {})
    tags = list(cell["metadata"].get("tags", []))
    if APPROVED_MODEL_GUARD_TAG not in tags:
        tags.append(APPROVED_MODEL_GUARD_TAG)
    cell["metadata"]["tags"] = tags
    wheel_index = next(
        (index for index, existing in enumerate(cells) if _is_managed_wheel_cell(existing)),
        None,
    )
    if wheel_index is None:
        insertion = next(
            (index for index, existing in enumerate(cells) if existing.get("cell_type") == "code"),
            len(cells),
        )
    else:
        insertion = wheel_index + 1
    cells.insert(insertion, cell)


def _definition_part(notebook: dict[str, Any]) -> dict[str, Any]:
    content = (json.dumps(notebook, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    return {
        "path": "notebook-content.ipynb",
        "payload": base64.b64encode(content).decode("ascii"),
        "payloadType": "InlineBase64",
    }


def _definition_payload(notebook: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": "ipynb",
        "parts": [_definition_part(notebook)],
    }


def _get_definition(
    client: FabricClient,
    workspace_id: str,
    item_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    url = f"{API}/workspaces/{workspace_id}/notebooks/{item_id}/getDefinition?format=ipynb"
    response = client.request("POST", url, {})
    if response.status == 202:
        location = response.headers.get("Location")
        if not location:
            raise RuntimeError("Fabric accepted getDefinition without a Location header")
        client.wait_for_operation(location, _retry_after(response.headers))
        result = client.get(f"{location.rstrip('/')}/result")
        body = result.body or {}
    else:
        body = response.body or {}
    definition = body.get("definition") or {}
    parts = definition.get("parts") or []
    content = next((part for part in parts if part.get("path") == "notebook-content.ipynb"), None)
    if not content or content.get("payloadType") != "InlineBase64":
        raise ValueError(f"Notebook {item_id} did not return an ipynb definition")
    notebook = json.loads(base64.b64decode(content["payload"], validate=True).decode("utf-8-sig"))
    return notebook, parts


def _wait_for_definition_write(
    client: FabricClient,
    response: FabricResponse,
) -> None:
    if response.status == 202:
        location = response.headers.get("Location")
        if not location:
            raise RuntimeError("Fabric accepted a notebook write without a Location header")
        client.wait_for_operation(location, _retry_after(response.headers))
    elif response.status not in {200, 201}:
        raise RuntimeError(f"Unexpected notebook write response: HTTP {response.status}")


def _upsert_notebook(
    client: FabricClient,
    workspace_id: str,
    lakehouse_id: str,
    lakehouse_name: str,
    spec: NotebookSpec,
    source_notebook: dict[str, Any],
    wheel_filename: str,
    *,
    prepare_runtime: bool = True,
    notebook_items: list[dict[str, Any]] | None = None,
    remote_definitions: dict[str, dict[str, Any]] | None = None,
    verify_readback: bool = False,
    stage_timings: dict[str, float] | None = None,
) -> dict[str, Any]:
    def write_definition(url: str, payload: dict[str, Any]) -> FabricResponse:
        with measure_stage(stage_timings, "submit_write"):
            response = client.request("POST", url, payload)
        with measure_stage(stage_timings if response.status == 202 else None, "wait_for_write"):
            _wait_for_definition_write(client, response)
        return response

    items = notebook_items if notebook_items is not None else _list_notebooks(client, workspace_id)
    _reject_legacy_notebooks(items, {spec.display_name})
    matches = [
        item for item in items
        if item.get("displayName") == spec.display_name
    ]
    if len(matches) > 1:
        raise ValueError(f"Multiple Notebook items named {spec.display_name!r} exist")

    created = not matches
    if created:
        notebook = copy.deepcopy(source_notebook)
    else:
        item = matches[0]
        item_id = _guid(item.get("id"), f"Notebook {spec.display_name}")
        if remote_definitions is not None and item_id in remote_definitions:
            remote = remote_definitions[item_id]
        else:
            remote, _ = _get_definition(client, workspace_id, item_id)
        if _cell_signature(_without_managed_cells(remote)) != _cell_signature(
            _without_managed_cells(source_notebook)
        ):
            raise ValueError(
                f"Remote notebook {spec.display_name!r} has different cell content; "
                "inspect it before updating rather than overwriting operator changes"
            )
        notebook = copy.deepcopy(remote)

    before_cells = _cell_signature(notebook)
    before_lakehouse = copy.deepcopy(
        (notebook.get("metadata") or {}).get("dependencies", {}).get("lakehouse")
    )
    if prepare_runtime and spec.install_wheel:
        _ensure_wheel_cell(notebook, wheel_filename)
    if prepare_runtime and spec.require_approved_v1:
        _ensure_approved_model_guard(notebook)
    _set_lakehouse(notebook, workspace_id, lakehouse_id, lakehouse_name)
    changes = []
    if before_cells != _cell_signature(notebook):
        changes.append("managed runtime cells")
    after_lakehouse = (notebook.get("metadata") or {}).get("dependencies", {}).get("lakehouse")
    if before_lakehouse != after_lakehouse:
        changes.append("default Lakehouse binding")
    if created:
        body = {
            "displayName": spec.display_name,
            "type": "Notebook",
            "definition": _definition_payload(notebook),
        }
        response = write_definition(f"{API}/workspaces/{workspace_id}/items", body)
        if response.status == 201 and (response.body or {}).get("id"):
            item = response.body
            if item.get("displayName", spec.display_name) != spec.display_name:
                raise RuntimeError("Fabric returned a different notebook name after creation")
        else:
            with measure_stage(stage_timings, "resolve_created_item"):
                after = [
                    item for item in _list_notebooks(client, workspace_id)
                    if item.get("displayName") == spec.display_name
                ]
            if len(after) != 1:
                raise RuntimeError(f"Notebook {spec.display_name!r} creation could not be verified")
            item = after[0]
        state = "created"
    else:
        item = matches[0]
        item_id = _guid(item.get("id"), f"Notebook {spec.display_name}")
        if notebook != remote:
            write_definition(
                f"{API}/workspaces/{workspace_id}/notebooks/{item_id}/updateDefinition",
                {"definition": _definition_payload(notebook)},
            )
            state = "updated-definition"
        else:
            state = "reused"

    item_id = _guid(item.get("id"), f"Notebook {spec.display_name}")
    if verify_readback:
        if state == "reused":
            actual = remote
        else:
            with measure_stage(stage_timings, "readback_definition"):
                actual, _ = _get_definition(client, workspace_id, item_id)
        if _cell_signature(actual) != _cell_signature(notebook):
            raise ValueError(f"Notebook {spec.display_name!r} cell-source readback mismatch")
        binding = (actual.get("metadata") or {}).get("dependencies", {}).get("lakehouse") or {}
        if any(binding.get(key) != after_lakehouse.get(key) for key in (
            "default_lakehouse", "default_lakehouse_workspace_id",
            "default_lakehouse_name", "known_lakehouses",
        )):
            raise ValueError(f"Notebook {spec.display_name!r} Lakehouse binding readback mismatch")
    print(f"Notebook {spec.display_name}: {state}; helper changes: {', '.join(changes) or 'none'}")
    return {
        "id": item_id,
        "displayName": spec.display_name,
        "state": state,
        "changes": changes,
        **({"readback_verified": True} if verify_readback else {}),
    }


def _job_status(job: dict[str, Any]) -> str:
    return str(job.get("status") or "")


def _record_timing(timings: dict[str, float], name: str, started_at: float) -> None:
    elapsed = round(time.perf_counter() - started_at, 1)
    timings[name] = elapsed
    print(f"Timing {name}: {elapsed:.1f}s")


def _run_notebook(
    client: FabricClient,
    workspace_id: str,
    lakehouse_id: str,
    item: dict[str, Any],
    lakehouse_name: str,
    *,
    checkpoint: CheckpointStore | None = None,
    inputs: Any = None,
    retry_failed: bool = False,
) -> dict[str, Any]:
    item_id = _guid(item["id"], f"Notebook {item['displayName']}")
    notebook, _ = _get_definition(client, workspace_id, item_id)

    def execution_metadata(metadata, *, cell=False):
        keys = ("tags", "parameters", "configuration") if cell else (
            "dependencies", "environment", "environmentId", "spark_compute",
            "session_options", "parameters", "configuration", "runtime",
        )
        result = {key: metadata[key] for key in keys if key in metadata}
        microsoft = metadata.get("microsoft") or {}
        language = {key: microsoft[key] for key in ("language", "language_group") if key in microsoft}
        if language:
            result["microsoft"] = language
        if not cell:
            for key in ("kernelspec", "kernel_info", "language_info"):
                name = (metadata.get(key) or {}).get("name")
                if name:
                    result[key] = {"name": name}
        return result

    code_cells = [cell for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"]
    execution_inputs = {
        "workspace_id": workspace_id, "notebook_id": item_id, "lakehouse_id": lakehouse_id,
        "lakehouse_name": lakehouse_name, "cells": _cell_signature({"cells": code_cells}),
        "metadata": execution_metadata(notebook.get("metadata") or {}),
        "cell_metadata": [execution_metadata(cell.get("metadata") or {}, cell=True) for cell in code_cells],
        "inputs": inputs,
    }
    store = checkpoint if checkpoint is not None else CheckpointStore(None, {})
    name = f"notebook:{item['displayName']}"
    record = store.get(name, execution_inputs, strict=True)
    base = f"{API}/workspaces/{workspace_id}/items/{item_id}/jobs/instances"
    location = None
    job_id = None
    retry_after = None

    def save(status, result=None, **details):
        return store.put(name, execution_inputs, status, result,
                         notebook_id=item_id, workspace_id=workspace_id, **details)

    def validate_location(raw):
        try:
            client.validate_url(raw)
            parts = urlsplit(raw)
            candidate = _guid(parts.path.rstrip("/").rsplit("/", 1)[-1], "Notebook job")
            expected = f"/workspaces/{workspace_id}/items/{item_id}/jobs/instances/{candidate}"
            if not parts.path.rstrip("/").lower().endswith(expected.lower()) or parts.query or parts.fragment:
                raise ValueError("Job identity mismatch")
            return candidate
        except (ValueError, TypeError, AttributeError):
            raise RuntimeError("Accepted notebook job Location is invalid; inspect the saved job before resuming") from None

    def inspect_job():
        try:
            response = client.get(location)
        except FabricApiError as error:
            if error.status == 404:
                raise RuntimeError("Checkpoint notebook job was deleted or is missing; inspect it before any new run") from None
            raise
        job = response.body or {}
        if (str(job.get("id", "")).lower() != job_id
                or job.get("jobType") != "RunNotebook"
                or str(job.get("itemId", item_id)).lower() != item_id
                or str(job.get("workspaceId", workspace_id)).lower() != workspace_id.lower()):
            raise RuntimeError("Checkpoint notebook job identity mismatch; inspect it before any new run")
        return response, job

    if record:
        if record.get("notebook_id") != item_id or record.get("workspace_id") != workspace_id:
            raise RuntimeError("Checkpoint notebook identity mismatch")
        location = record.get("location")
        if location:
            job_id = validate_location(location)
            if record.get("job_id") and record["job_id"] != job_id:
                raise RuntimeError("Checkpoint notebook job identity mismatch")
        else:
            baseline = record.get("baseline_job_ids")
            if not isinstance(baseline, list):
                raise RuntimeError("Checkpoint lacks submission baseline; inspect notebook job history")
            candidates = [job for job in _list_jobs(client, workspace_id, item_id)
                          if job.get("jobType") == "RunNotebook"
                          and str(job.get("id", "")).lower() not in baseline]
            if len(candidates) != 1:
                raise RuntimeError(
                    "Uncertain notebook submission: inspect notebook job history against the checkpoint baseline; "
                    f"found {len(candidates)} candidates. No job was resubmitted"
                )
            job_id = _guid(candidates[0].get("id"), "Reconciled notebook job")
            location = f"{base}/{job_id}"
            save("running", job_id=job_id, location=location, baseline_job_ids=baseline)
        response, job = inspect_job()
        status = _job_status(job)
        if status in SUCCESS_JOB_STATES:
            result = {"id": job_id, "displayName": item["displayName"], "status": status}
            save("complete", result, job_id=job_id, location=location)
            return result
        if status in FAILED_JOB_STATES:
            save("failed", job_id=job_id, location=location, remote_status=status)
            if not retry_failed:
                raise RuntimeError(f"Notebook {item['displayName']} job {job_id} failed; use --retry-failed explicitly")
            location = None
        elif record["status"] in {"complete", "failed"}:
            raise RuntimeError("Checkpoint notebook terminal status no longer matches the exact remote job; inspect it")
        else:
            save("running", job_id=job_id, location=location)
            retry_after = _retry_after(response.headers)

    if location is None:
        jobs = _list_jobs(client, workspace_id, item_id)
        active = [job for job in jobs
                  if job.get("jobType") == "RunNotebook" and _job_status(job) in ACTIVE_JOB_STATES]
        if len(active) > 1:
            raise RuntimeError(f"Multiple active notebook jobs exist for {item['displayName']!r}; inspect them first")
        if active:
            job_id = _guid(active[0].get("id"), "Active notebook job")
            location = f"{base}/{job_id}"
            save("running", job_id=job_id, location=location)
    if location is None:
        payload = {
            "executionData": {
                # Job runs refuse the notebooks' %pip wheel install unless inline installation is enabled.
                "parameters": {"_inlineInstallationEnabled": {"value": True, "type": "bool"}},
                "configuration": {
                    "defaultLakehouse": {
                        "name": lakehouse_name, "id": lakehouse_id, "workspaceId": workspace_id,
                    },
                },
            },
        }
        baseline = [str(job["id"]).lower() for job in jobs if job.get("id")]
        save("submitting", baseline_job_ids=baseline)
        response = client.request(
            "POST",
            f"{API}/workspaces/{workspace_id}/items/{item_id}/jobs/instances?jobType=RunNotebook",
            payload,
        )
        location = response.headers.get("Location")
        # Persist acceptance before parsing/validating anything that could fail.
        if location:
            persisted_location = location
            try:
                parts = urlsplit(location)
                if parts.username or parts.password or parts.query or parts.fragment:
                    persisted_location = "<redacted unsafe job Location>"
            except ValueError:
                persisted_location = "<redacted malformed job Location>"
            save("running", location=persisted_location, baseline_job_ids=baseline)
        if response.status != 202:
            raise RuntimeError(f"Unexpected job submission response: HTTP {response.status}; inspect checkpoint before retry")
        if not location:
            raise RuntimeError(
                f"Fabric accepted {item['displayName']} without a job Location; "
                "inspect recent jobs before any retry"
            )
        job_id = validate_location(location)
        save("running", job_id=job_id, location=location, baseline_job_ids=baseline)
        print(f"Submitted {item['displayName']} job {job_id}")
        retry_after = _retry_after(response.headers)

    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    delay = min(retry_after or 1, POLL_MAX_DELAY_SECONDS)
    while time.monotonic() < deadline:
        time.sleep(max(1, delay))
        response, job = inspect_job()
        status = _job_status(job)
        print(f"{item['displayName']}: {status or 'unknown'}")
        if status in SUCCESS_JOB_STATES:
            result = {"id": job_id, "displayName": item["displayName"], "status": status}
            save("complete", result, job_id=job_id, location=location)
            return result
        if status in FAILED_JOB_STATES:
            save("failed", job_id=job_id, location=location, remote_status=status)
            raise RuntimeError(f"Notebook {item['displayName']} job {job_id} failed; use --retry-failed explicitly")
        delay = min(_retry_after(response.headers) or min(10, max(2, delay * 2)), POLL_MAX_DELAY_SECONDS)
    raise TimeoutError(f"Timed out waiting for notebook {item['displayName']}")


def _load_targets(path: Path) -> dict[str, Any]:
    targets = json.loads(path.read_text(encoding="utf-8"))
    for key in ("tenant_id", "capacity", "ml_workspace", "lakehouse"):
        if key not in targets:
            raise ValueError(f"targets.local.json is missing {key}")
    return targets


def _local_artifacts(
    root: Path,
    *,
    require_wheel: bool,
    include_endpoint: bool = False,
) -> tuple[dict[str, dict[str, Any]], Path, str]:
    with (root / "python" / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    wheel_filename = f"{PACKAGE}-{version}-py3-none-any.whl"
    wheel_path = root / "fabric" / "build" / "wheels" / wheel_filename
    if require_wheel:
        validate_wheel(wheel_path, root / "python" / "src" / PACKAGE, version)

    notebooks: dict[str, dict[str, Any]] = {}
    for spec in NOTEBOOKS:
        if spec.display_name == "native_endpoint_demo" and not include_endpoint:
            continue
        if spec.filename == "native_endpoint_demo.ipynb":
            path = root / "fabric" / "experiments" / "native_endpoint" / spec.filename
        else:
            path = root / "fabric" / "notebooks" / spec.filename
        notebooks[spec.display_name] = read_json_utf8_sig(path)
    return notebooks, wheel_path, wheel_filename


def deploy_only(
    targets: dict[str, Any],
    notebooks: dict[str, dict[str, Any]],
    wheel_filename: str,
    client: FabricClient,
    *,
    workers: int = 3,
    on_result: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if not 1 <= workers <= 10:
        raise ValueError("Notebook upload workers must be between 1 and 10")
    started_at = time.perf_counter()
    timings: dict[str, float] = {}
    try:
        phase_started = time.perf_counter()
        notebook_items: list[dict[str, Any]] = []
        remote_definitions: dict[str, dict[str, Any]] = {}
        try:
            target_summary = preflight(
                client,
                targets,
                notebooks,
                notebook_items_out=notebook_items,
                remote_definitions_out=remote_definitions,
                require_approved_model=False,
                require_config=False,
            )
        finally:
            _record_timing(timings, "preflight_seconds", phase_started)
        print("Verified target:", json.dumps(target_summary, sort_keys=True))

        workspace_id = target_summary["workspace_id"]
        lakehouse_id = target_summary["lakehouse_id"]
        lakehouse_name = target_summary["lakehouse"]
        deployed: dict[str, dict[str, Any]] = {}
        failures = []
        diagnostics: dict[str, dict[str, Any]] = {}

        def sync(spec: NotebookSpec) -> tuple[dict[str, Any], float]:
            phase_started = time.perf_counter()
            detail = diagnostics[spec.display_name]
            token = _NOTEBOOK_DIAGNOSTICS.set(detail)
            try:
                item = _upsert_notebook(
                    client, workspace_id, lakehouse_id, lakehouse_name, spec,
                    notebooks[spec.display_name], wheel_filename,
                    prepare_runtime=False, notebook_items=notebook_items,
                    remote_definitions=remote_definitions, verify_readback=True,
                    stage_timings=detail["stage_timings_seconds"],
                )
            finally:
                _NOTEBOOK_DIAGNOSTICS.reset(token)
            item["url"] = (
                f"https://app.fabric.microsoft.com/groups/{workspace_id}"
                f"/synapsenotebooks/{item['id']}"
            )
            return item, round(time.perf_counter() - phase_started, 1)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {}
            for spec in NOTEBOOKS:
                if spec.display_name in notebooks:
                    diagnostics[spec.display_name] = {"http_429_count": 0, "stage_timings_seconds": {}}
                    pending[pool.submit(sync, spec)] = spec
            for future in as_completed(pending):
                spec = pending[future]
                try:
                    item, elapsed = future.result()
                except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                    item = {"displayName": spec.display_name, "state": "failed", "error": str(error)}
                    failures.append(spec.display_name)
                else:
                    deployed[spec.display_name] = item
                    timings[f"sync_{spec.display_name}_seconds"] = elapsed
                item.update(diagnostics[spec.display_name])
                if on_result:
                    on_result(item)
        if failures:
            raise RuntimeError(
                "Notebook deployment partially failed: " + ", ".join(sorted(failures))
                + "; inspect recorded results before retrying"
            )
        return {
            "target": target_summary,
            "notebooks": [deployed[spec.display_name] for spec in NOTEBOOKS if spec.display_name in deployed],
            "execution_started": False,
            "timings_seconds": timings,
        }
    finally:
        _record_timing(timings, "total_seconds", started_at)
        print("Deployment timings:", json.dumps(timings, sort_keys=True))


def deploy_and_run(
    targets: dict[str, Any],
    notebooks: dict[str, dict[str, Any]],
    wheel: Path,
    wheel_filename: str,
    client: FabricClient,
    stage: str,
) -> dict[str, Any]:
    if stage not in RUN_STAGES:
        raise ValueError(f"Unknown notebook run stage {stage!r}; choose from {', '.join(RUN_STAGES)}")
    started_at = time.perf_counter()
    timings: dict[str, float] = {}
    try:
        stage_names = RUN_STAGES[stage]
        stage_notebooks = {
            name: notebooks[name] for name in stage_names if name in notebooks
        }
        specs = [
            spec for spec in NOTEBOOKS
            if spec.display_name in stage_notebooks
        ]

        phase_started = time.perf_counter()
        notebook_items: list[dict[str, Any]] = []
        remote_definitions: dict[str, dict[str, Any]] = {}
        try:
            target_summary = preflight(
                client,
                targets,
                stage_notebooks,
                notebook_items_out=notebook_items,
                remote_definitions_out=remote_definitions,
                require_approved_model=stage != "load",
            )
        finally:
            _record_timing(timings, "preflight_seconds", phase_started)
        print("Verified target:", json.dumps(target_summary, sort_keys=True))

        phase_started = time.perf_counter()
        try:
            wheel_result = upload_wheel(targets, wheel)
        finally:
            _record_timing(timings, "wheel_verification_seconds", phase_started)
        print("Verified runtime wheel:", json.dumps(wheel_result, sort_keys=True))

        workspace_id = target_summary["workspace_id"]
        lakehouse_id = target_summary["lakehouse_id"]
        lakehouse_name = target_summary["lakehouse"]
        deployed = {}
        for spec in specs:
            phase_started = time.perf_counter()
            try:
                deployed[spec.display_name] = _upsert_notebook(
                    client,
                    workspace_id,
                    lakehouse_id,
                    lakehouse_name,
                    spec,
                    stage_notebooks[spec.display_name],
                    wheel_filename,
                    notebook_items=notebook_items,
                    remote_definitions=remote_definitions,
                )
            finally:
                _record_timing(timings, f"sync_{spec.display_name}_seconds", phase_started)

        by_name = {item["displayName"]: item for item in deployed.values()}
        runs = []
        for name in stage_names:
            if name in by_name:
                phase_started = time.perf_counter()
                try:
                    runs.append(_run_notebook(client, workspace_id, lakehouse_id, by_name[name], lakehouse_name))
                finally:
                    _record_timing(timings, f"run_{name}_seconds", phase_started)
        return {
            "target": target_summary,
            "stage": stage,
            "notebooks": list(deployed.values()),
            "runs": runs,
            "endpoint_registration_enabled": False,
            "timings_seconds": timings,
        }
    finally:
        _record_timing(timings, "total_seconds", started_at)
        print("Deployment timings:", json.dumps(timings, sort_keys=True))


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true", help="Verify the saved target and prerequisites without writes.")
    mode.add_argument(
        "--deploy-only",
        action="store_true",
        help="Upload/reuse and bind the five standard notebooks without running them.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Upload/reuse and bind all notebooks, then execute the selected stage.",
    )
    parser.add_argument(
        "--stage",
        choices=tuple(RUN_STAGES),
        default="prepare",
        help="prepare runs 00 -> 02 before App uploads; operational runs 01 -> 03 -> endpoint validation after uploads.",
    )
    parser.add_argument(
        "--include-native-endpoint",
        action="store_true",
        help="Include the optional validation notebook; excluded from the standard five-notebook deployment.",
    )
    parser.add_argument(
        "--targets",
        type=Path,
        default=root / "fabric" / "config" / "targets.local.json",
    )
    args = parser.parse_args()
    try:
        if args.preflight or args.execute:
            targets = _load_targets(args.targets)
            notebooks, wheel, wheel_filename = _local_artifacts(
                root, require_wheel=True, include_endpoint=args.include_native_endpoint,
            )
        elif args.deploy_only:
            targets = _load_targets(args.targets)
            notebooks, wheel, wheel_filename = _local_artifacts(
                root, require_wheel=False, include_endpoint=args.include_native_endpoint,
            )
        else:
            notebooks, wheel, wheel_filename = _local_artifacts(
                root, require_wheel=False, include_endpoint=args.include_native_endpoint,
            )
        if args.preflight:
            result = preflight(FabricClient(), targets, notebooks)
        elif args.execute:
            result = deploy_and_run(
                targets, notebooks, wheel, wheel_filename, FabricClient(), args.stage,
            )
        elif args.deploy_only:
            result = deploy_only(
                targets, notebooks, wheel_filename, FabricClient(),
            )
        else:
            result = {
                "notebook_items": list(notebooks),
                "run_order": [name for name in RUN_ORDER if name in notebooks],
                "run_stages": {
                    name: [item for item in order if item in notebooks]
                    for name, order in RUN_STAGES.items()
                },
                "wheel": wheel_filename,
                "mode": "local-check-only",
            }
        print(json.dumps(result, indent=2))
        return 0
    except subprocess.CalledProcessError as error:
        print(
            f"ERROR: command failed; inspect remote state before retrying.\n{error.stderr}",
            file=sys.stderr,
        )
    except subprocess.TimeoutExpired:
        print("ERROR: command timed out; inspect remote state before retrying.", file=sys.stderr)
    except (OSError, ValueError, KeyError, json.JSONDecodeError, FabricApiError, RuntimeError, TimeoutError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

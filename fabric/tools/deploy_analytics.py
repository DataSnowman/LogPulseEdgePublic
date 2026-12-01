"""Deploy existing analytics definitions and the dashboard; never produce or refresh data."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import urlopen
from urllib.error import HTTPError

try:
    from . import deploy_notebooks as fabric
    from . import deploy_ml_artifacts as ml
    from .deployment_state import CheckpointStore
except ImportError:
    import deploy_notebooks as fabric
    import deploy_ml_artifacts as ml
    from deployment_state import CheckpointStore


MODEL = "DeviceMaintenancePredictions"
APP = "PredictiveMaintenanceDashboard"
ZERO = "00000000-0000-0000-0000-000000000000"
MODEL_PATH = Path("fabric/semantic-models") / MODEL
APP_PATH = Path("apps/predictive-maintenance-dashboard")


def replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"Expected exactly one binding {old!r}; review changed source separately")
    return text.replace(old, new, 1)


def local_definition(root: Path) -> tuple[dict[str, bytes], dict[str, Any]]:
    directory = root / MODEL_PATH
    binding = json.loads((directory / "binding.json").read_text(encoding="utf-8"))
    parts = {"definition.pbism": (directory / "definition.pbism").read_bytes()}
    for path in sorted((directory / "definition").rglob("*")):
        if path.is_file():
            if path.suffix != ".tmdl":
                raise ValueError(f"Unsupported model source part: {path.name}")
            parts[path.relative_to(directory).as_posix()] = path.read_bytes()
    required = {"definition.pbism", "definition/database.tmdl", "definition/model.tmdl",
                "definition/expressions.tmdl"}
    if not required <= parts.keys() or not binding.get("tables"):
        raise ValueError("The existing complete semantic-model definition is required")
    tables = {Path(path).stem for path in parts if path.startswith("definition/tables/")}
    if tables != set(binding["tables"]):
        raise ValueError("Model tables and explicit binding manifest disagree")
    json.loads(parts["definition.pbism"])
    for relative in ("package.json", "pnpm-lock.yaml", "rayfin/rayfin.yml",
                     "scripts/deployment-config.mjs"):
        if not (root / APP_PATH / relative).is_file():
            raise ValueError(f"Existing dashboard source is missing {relative}; no rebuild attempted")
    return parts, binding


def bind_definition(parts: dict[str, bytes], binding: dict[str, Any],
                    workspace_id: str, lakehouse_id: str) -> dict[str, bytes]:
    workspace_id = fabric._guid(workspace_id, "ML workspace")
    lakehouse_id = fabric._guid(lakehouse_id, "Lakehouse")
    result = dict(parts)
    expression = parts["definition/expressions.tmdl"].decode("utf-8-sig")
    if re.findall(r"(?m)^expression (.+?) =", expression) != [f"'{binding['expression']}'"]:
        raise ValueError("Expected the existing single Direct Lake expression")
    old = f'AzureStorage.DataLake("{binding["source_url"]}"'
    new = f'AzureStorage.DataLake("https://onelake.dfs.fabric.microsoft.com/{workspace_id}/{lakehouse_id}"'
    result["definition/expressions.tmdl"] = replace_once(expression, old, new).encode("utf-8")
    for table, mapping in binding["tables"].items():
        path = f"definition/tables/{table}.tmdl"
        text = parts[path].decode("utf-8-sig")
        if (len(re.findall(r"(?m)^\tpartition ", text)) != 1
                or "\t\tmode: directLake" not in text
                or f"\t\t\texpressionSource: '{binding['expression']}'" not in text
                or f"\t\t\tentityName: {mapping['entity']}" not in text):
            raise ValueError(f"Unexpected partition source in {table}")
        text = replace_once(text, f"\t\t\tschemaName: {mapping['source_schema']}",
                            f"\t\t\tschemaName: {mapping['schema']}")
        text = replace_once(text, f"\tsourceLineageTag: [{mapping['source_schema']}].[{mapping['entity']}]",
                            f"\tsourceLineageTag: [{mapping['schema']}].[{mapping['entity']}]")
        result[path] = text.encode("utf-8")
    return result


def fingerprint(parts: dict[str, bytes]) -> str:
    canonical = {}
    for path, content in sorted(parts.items()):
        if path == ".platform":
            continue
        text = content.decode("utf-8-sig")
        canonical[path] = (json.loads(text) if path.endswith(".pbism")
                           else "\n".join(line.rstrip() for line in text.splitlines() if line.strip()))
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()


def definition_payload(parts: dict[str, bytes]) -> dict[str, Any]:
    return {"format": "TMDL", "parts": [
        {"path": path, "payload": base64.b64encode(content).decode("ascii"),
         "payloadType": "InlineBase64"}
        for path, content in sorted(parts.items()) if path != ".platform"
    ]}


def get_definition(client: fabric.FabricClient, workspace: str, item: str) -> dict[str, bytes]:
    response = client.request("POST",
                              f"{fabric.API}/workspaces/{workspace}/semanticModels/{item}/getDefinition?format=TMDL",
                              {})
    if response.status == 202:
        location = response.headers.get("Location")
        if not location:
            raise RuntimeError("Definition export is missing its LRO location")
        client.wait_for_operation(location, fabric._retry_after(response.headers))
        response = client.get(location.rstrip("/") + "/result")
    parts = (response.body or {}).get("definition", {}).get("parts")
    if not isinstance(parts, list) or not parts:
        raise ValueError("Semantic model did not return a complete definition")
    result = {}
    for part in parts:
        path = part["path"]
        if path == ".platform":
            continue
        if path in result or part.get("payloadType") != "InlineBase64":
            raise ValueError("Duplicate or unsupported model definition part")
        result[path] = base64.b64decode(part["payload"], validate=True)
    return result


def select_item(inventory: list[dict[str, Any]], name: str, kind: str,
                saved: dict[str, Any] | None) -> dict[str, Any] | None:
    matches = [item for item in inventory if item["type"] == kind and item["displayName"] == name]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous duplicate {kind} named {name}; no deletion or blind retry")
    if saved and saved.get("id"):
        item_id = fabric._guid(saved["id"], kind)
        by_id = [item for item in inventory if item["id"] == item_id]
        if not by_id or not matches or by_id[0] != matches[0]:
            raise ValueError(f"Saved {kind} ID/name conflicts with actual inventory")
    return matches[0] if matches else None


def model_deploy(client: fabric.FabricClient, workspace: str, name: str,
                 parts: dict[str, bytes], item: dict[str, Any] | None,
                 saved: dict[str, Any], record) -> dict[str, Any]:
    wanted = fingerprint(parts)
    if item:
        current = fingerprint(get_definition(client, workspace, item["id"]))
        if current == wanted:
            record({**item, "definition_sha256": current})
            return {"state": "reused", "id": item["id"], "definition_sha256": current}
        if not saved.get("definition_sha256") or saved["definition_sha256"] != current:
            raise ValueError("Remote semantic model differs from saved deployment; preserve remote edits")
        response = client.request("POST",
                                  f"{fabric.API}/workspaces/{workspace}/semanticModels/{item['id']}/updateDefinition",
                                  {"definition": definition_payload(parts)})
        fabric._wait_for_definition_write(client, response)
        state = "updated"
    else:
        response = client.request("POST", f"{fabric.API}/workspaces/{workspace}/semanticModels",
                                  {"displayName": name, "definition": definition_payload(parts)})
        fabric._wait_for_definition_write(client, response)
        inventory = fabric._get_pages(client, f"{fabric.API}/workspaces/{workspace}/items?type=SemanticModel")
        item = select_item(inventory, name, "SemanticModel", None)
        if item is None:
            raise RuntimeError("Model creation completed but item is absent; inspect partial state")
        # Persist the returned identity before readback so a failed verification cannot cause blind recreation.
        record(item)
        state = "created"
    actual = fingerprint(get_definition(client, workspace, item["id"]))
    if actual != wanted:
        raise ValueError("Semantic-model definition readback differs; no retry or overwrite")
    record({**item, "definition_sha256": actual})
    return {"state": state, "id": item["id"], "definition_sha256": actual}


def required_columns(text: bytes) -> dict[str, str]:
    columns = {}
    for block in re.split(r"(?m)^\tcolumn ", text.decode("utf-8-sig"))[1:]:
        source = re.search(r"(?m)^\t\tsourceColumn: (\w+)\r?$", block)
        dtype = re.search(r"(?m)^\t\tdataType: (\w+)\r?$", block)
        if not source or not dtype:
            raise ValueError("Every existing model column needs an explicit source/type mapping")
        columns[source[1]] = dtype[1]
    if not columns:
        raise ValueError("No model source columns found")
    return columns


def verify_runtime_tables(workspace: str, model: str, expected: set[str]) -> None:
    response = ml.files.az(
        "rest", "--method", "post", "--resource", "https://analysis.windows.net/powerbi/api",
        "--url", f"https://api.powerbi.com/v1.0/myorg/groups/{workspace}/datasets/{model}/executeQueries",
        "--headers", "Content-Type=application/json",
        "--body", json.dumps({"queries": [{
            "query": 'EVALUATE SELECTCOLUMNS(INFO.VIEW.TABLES(), "TableName", [Name])',
        }]}),
    )
    results = response.get("results")
    if response.get("error") or not isinstance(results, list) or len(results) != 1:
        raise ValueError("Semantic-model runtime metadata query did not succeed")
    tables = results[0].get("tables")
    if results[0].get("error") or not isinstance(tables, list) or len(tables) != 1:
        raise ValueError("Semantic-model runtime metadata query did not return a table inventory")
    rows = tables[0].get("rows")
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("[TableName]"), str) for row in rows
    ):
        raise ValueError("Semantic-model runtime table inventory is invalid")
    actual = {row["[TableName]"] for row in rows}
    if missing := expected - actual:
        raise ml.PrerequisiteMissing(
            f"Semantic model metadata exists, but its query runtime lacks {sorted(missing)}. "
            "Initial Direct Lake framing is a manual prerequisite; no refresh was performed."
        )


def verify_sources(client: fabric.FabricClient, targets: dict[str, Any],
                   lakehouse: dict[str, Any], parts: dict[str, bytes], binding: dict[str, Any]) -> None:
    ws, lh = targets["ml_workspace"]["id"], targets["lakehouse"]["id"]
    storage = fabric._storage_options(ws, lakehouse)
    catalog = {}
    for schema in {mapping["schema"] for mapping in binding["tables"].values()}:
        try:
            catalog[schema] = ml.catalog_tables(ws, lh, lakehouse["displayName"], schema_name=schema)
        except subprocess.CalledProcessError as error:
            if (re.search(r'"code"\s*:\s*"PathNotFound"', error.stderr or "")
                    and not ml.files.az("storage", "fs", "directory", "exists", *storage,
                                        "--name", f"{lh}/Tables/{schema}")["exists"]):
                raise ml.PrerequisiteMissing(f"{schema} tables are absent; run the manual workflow first") from error
            raise
    types = {"string": {"STRING"}, "int64": {"BYTE", "SHORT", "INTEGER", "INT", "LONG", "BIGINT"},
             "double": {"DOUBLE", "FLOAT"}, "dateTime": {"TIMESTAMP", "TIMESTAMP_NTZ", "DATE"}}
    for table, mapping in binding["tables"].items():
        matches = [item for item in catalog[mapping["schema"]] if item["name"] == mapping["entity"]]
        label = f"{mapping['schema']}.{mapping['entity']}"
        if not matches:
            raise ml.PrerequisiteMissing(f"{label} is absent; analytics is pending manual ingestion/scoring")
        if len(matches) != 1 or matches[0].get("data_source_format", "").upper() != "DELTA":
            raise ValueError(f"{label} is not a unique DELTA table")
        table_info = matches[0]
        if table_info.get("columns") is None:
            full_name = f"{lakehouse['displayName']}.Lakehouse.{mapping['schema']}.{mapping['entity']}"
            table_info = ml.files.az(
                "rest", "--method", "get", "--resource", "https://storage.azure.com/",
                "--url", f"https://onelake.table.fabric.microsoft.com/delta/{ws}/{lh}"
                f"/api/2.1/unity-catalog/tables/{quote(full_name, safe='')}",
            )
            if table_info.get("name") != mapping["entity"]:
                raise ValueError(f"{label} schema readback identifies a different table")
        columns = table_info.get("columns")
        if not isinstance(columns, list) or not columns:
            raise ValueError(f"{label} did not return verifiable source columns")
        actual = {column["name"]: column["type_name"].upper() for column in columns}
        for column, dtype in required_columns(parts[f"definition/tables/{table}.tmdl"]).items():
            if column not in actual or actual[column] not in types.get(dtype, set()):
                raise ValueError(f"{label}.{column} is missing or has an incompatible source type")
    app_ws, database = ml.app_source(client, targets, {"app_source": {}})
    saved_sql = (targets.get("items") or {}).get("sql_database") or {}
    if database["id"] != saved_sql.get("id"):
        raise ValueError("Actual App SQL source does not match the saved managed SQL ID")
    shortcuts = fabric._get_pages(client, f"{fabric.API}/workspaces/{ws}/items/{lh}/shortcuts")
    for table in ("LogUploads", "LogRecords"):
        matches = [item for item in shortcuts if item["name"] == table
                   and item["path"].strip("/") == "Tables/appdata"]
        expected = {"workspaceId": app_ws["id"], "itemId": database["id"], "path": f"Tables/dbo/{table}"}
        if len(matches) != 1 or matches[0].get("target", {}).get("oneLake") != expected:
            raise ValueError(f"appdata.{table} is not the verified App SQL mirror shortcut")


def bundled_npm_script(node: Path, name: str) -> Path:
    directory = node.resolve().parent
    for candidate in (
        directory / "node_modules/npm/bin" / name,
        directory.parent / "lib/node_modules/npm/bin" / name,
    ):
        if candidate.is_file():
            return candidate
    raise ValueError(f"Node 24's bundled {name} is missing; do not substitute a global tool")


def node_command(app: Path, *, rayfin: bool = False) -> list[str]:
    node = shutil.which("node")
    if not node:
        raise ValueError("Select an existing Node 24 installation with bundled npm")
    result = subprocess.run([node, "--version"], check=True, capture_output=True, text=True)
    if not result.stdout.startswith("v24."):
        raise ValueError("Analytics publication requires Node 24 with its bundled npm")
    if not rayfin:
        return [node]
    if not (app / "node_modules/@microsoft/rayfin-cli/scripts/main").is_file():
        raise ValueError("Dashboard dependencies are missing; restore its pnpm lockfile separately")
    npx = bundled_npm_script(Path(node), "npx-cli.js")
    return [node, str(npx), "--no-install", "rayfin"]


def run_json(command: list[str], app: Path) -> dict[str, Any]:
    try:
        return _run_json_once(command, app)
    except ValueError as error:
        if "invalid JSON" not in str(error):
            raise
        time.sleep(10)
        return _run_json_once(command, app)


def _run_json_once(command: list[str], app: Path) -> dict[str, Any]:
    result = subprocess.run(command, cwd=app, capture_output=True, text=True, encoding="utf-8", timeout=600)
    stdout = re.sub(r"\A\U0001f440 Found Rayfin project root: [^\r\n]*\r?\n", "", result.stdout, count=1)
    if result.returncode:
        message = result.stderr or ""
        if not message:
            try:
                failure = json.loads(stdout)
            except json.JSONDecodeError:
                failure = {}
            if isinstance(failure, dict):
                error = failure.get("error") or failure.get("message")
                message = str(error.get("message") or error.get("code") or "") if isinstance(error, dict) else str(error or "")
        message = re.sub(r"(?i)(Bearer\s+\S+|pk-[\w-]+|eyJ[\w.-]+)", "[redacted]", message)
        raise RuntimeError(f"Rayfin command failed ({result.returncode}): {message[-2000:]}")
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as error:
        start = stdout.find("{")
        try:
            value = json.loads(stdout[start:]) if start >= 0 else None
        except json.JSONDecodeError:
            value = None
        if value is None:
            snippet = re.sub(r"(?i)(Bearer\s+\S+|pk-[\w-]+|eyJ[\w.-]+)", "[redacted]", stdout[:600])
            raise ValueError(f"Rayfin command returned invalid JSON: {snippet!r}") from error
    if not isinstance(value, dict):
        raise ValueError("Rayfin command did not return a JSON object")
    return value


def inspect_app(app: Path) -> dict[str, Any]:
    return run_json(node_command(app) + ["scripts/deployment-config.mjs"], app)


def verify_registry(app: Path, workspace: str, saved_item: dict[str, Any] | None) -> None:
    path = app / "rayfin/.deployments.json"
    if not path.exists():
        if saved_item:
            raise ValueError("Saved dashboard exists but its CLI registry is absent; explicit adoption is required")
        return
    registry = json.loads(path.read_text(encoding="utf-8"))
    active = (registry.get("deployments") or {}).get(registry.get("active"))
    if not active or active.get("fabricWorkspaceId") != workspace:
        raise ValueError("Dashboard registry belongs to another target; no silent adoption or switching")
    if not saved_item or active.get("fabricItemId") != saved_item["id"]:
        raise ValueError("Dashboard registry and actual saved App identity disagree")


def verify_fresh_connector(app: Path, baseline: Path, saved_item: dict[str, Any] | None) -> None:
    if saved_item or (app / "rayfin/.deployments.json").exists():
        raise ValueError("Fresh connector preparation requires an unpublished isolated dashboard")
    expected = json.loads(baseline.read_text(encoding="utf-8"))
    actual = hashlib.sha256((app / "rayfin/rayfin.yml").read_bytes()).hexdigest()
    if expected.get("rayfin_yml_sha256") != actual:
        raise ValueError("Dashboard connector configuration changed since the fresh run was prepared")


def publish_dashboard(app: Path, targets: dict[str, Any], name: str, model_id: str,
                      saved_item: dict[str, Any] | None, *, fresh_connector: bool = False) -> dict[str, Any]:
    workspace = targets["ml_workspace"]["id"]
    verify_registry(app, workspace, saved_item)
    config = inspect_app(app)
    expected = {"workspace_id": workspace, "item_id": model_id}
    cli = node_command(app, rayfin=True)
    if config["connector"] != expected:
        if config["connector"] != {"workspace_id": ZERO, "item_id": ZERO} and not fresh_connector:
            raise ValueError("Dashboard connector targets a different model; resolve the conflict explicitly")
        run_json(cli + ["connector", "remove", "maintenance", "--yes", "--json"], app)
        run_json(cli + ["connector", "add", "--json", "--type", "fabric-semanticmodel",
                        "--name", "maintenance", "--workspace-id", workspace, "--item-id", model_id,
                        "--operations", "executeQuery"], app)
    if inspect_app(app)["connector"] != expected:
        raise ValueError("Connector registration readback differs from the target model")
    command = cli + ["up", "--json", "--workspace-id", workspace, "--tenant", targets["tenant_id"],
                     "--item-name", name]
    dry = run_json(command + ["--dry-run"], app)
    if dry.get("blocked") or dry.get("plan", {}).get("workspaceId") != workspace:
        raise ValueError("Dashboard dry-run is blocked or targets a different workspace")
    readiness = dry.get("plan", {}).get("targeting", {}).get("fabricReadiness", {})
    # Conditional capacity/trial capabilities are not proposed actions; the existing
    # workspace's exact active capacity has already been verified before this call.
    if readiness.get("target") not in ("existing-workspace", "recorded-deployment") or readiness.get("createWorkspaceIfNeeded") is not False:
        raise ValueError("Dashboard dry-run does not confirm the existing workspace without creation")
    published = run_json(command, app)
    deployment = published.get("deployment") or {}
    if published.get("status") != "success" or deployment.get("fabricWorkspaceId") != workspace:
        raise RuntimeError("Dashboard publication did not confirm the configured workspace")
    item_id = fabric._guid(deployment.get("rayfinItemId"), "Dashboard App")
    if saved_item and item_id != saved_item["id"]:
        raise ValueError("Dashboard publication changed its existing item identity")
    return {"state": "published", "id": item_id, "hosting_url": deployment["hostingUrl"]}


def protected_hosting(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".webapp.fabricapps.net", ".webapp.msit.fabricapps.net")):
        raise ValueError("Unexpected dashboard hosting URL")
    try:
        with urlopen(url, timeout=60) as response:
            raise ValueError(f"Dashboard hosting is not protected: HTTP {response.status}")
    except HTTPError as error:
        if error.code != 401:
            raise RuntimeError(f"Unexpected dashboard hosting HTTP {error.code}") from error


def write_json(path: Path, content: dict[str, Any]) -> None:
    ml.files.write_json_atomic(path, content)


def dashboard_fingerprint(app: Path) -> str:
    sources = {}
    for directory, directories, filenames in os.walk(app):
        directories[:] = sorted(
            name for name in directories
            if name not in {"node_modules", "dist", ".temp", ".git", "__pycache__"}
            and not name.startswith(".env")
        )
        for name in sorted(filenames):
            if name.startswith(".env") or name == ".deployments.json" or name.endswith(".tsbuildinfo"):
                continue
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError(f"Dashboard sources must not be symlinks: {path.relative_to(app)}")
            sources[path.relative_to(app).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return ml.fingerprint(sources)


def verify_dashboard(app: Path, workspace: str, item: dict[str, Any]) -> None:
    status = run_json(node_command(app, rayfin=True) + ["up", "status", "--json"], app)
    if (status.get("item", {}).get("id") != item["id"]
            or status.get("workspace", {}).get("id") != workspace
            or status.get("endpointHealth", {}).get("httpStatus") != 200
            or not status.get("endpointHealth", {}).get("authenticated")):
        raise RuntimeError("Dashboard identity/health verification failed; no automatic republication")
    protected_hosting(item["hosting_url"])


def checkpointed_dashboard(app: Path, targets: dict[str, Any], name: str, model: dict[str, Any],
                           app_item: dict[str, Any] | None, checkpoint: CheckpointStore, *,
                           fresh_connector: bool = False, retry_publication: bool = False) -> dict[str, Any]:
    inputs = {"source_sha256": dashboard_fingerprint(app), "model_id": model["id"],
              "model_sha256": model["definition_sha256"], "name": name}
    previous = checkpoint.peek("dashboard")
    saved = checkpoint.get("dashboard", inputs)
    if previous and previous["status"] == "running" and not retry_publication:
        if not saved or not saved.get("result", {}).get("hosting_url"):
            raise RuntimeError(
                "Dashboard publication outcome is uncertain; inspect Rayfin up status, "
                "then explicitly resume with --retry-publication if republication is needed"
            )
    if saved and saved["status"] in {"complete", "running"} and saved.get("result", {}).get("hosting_url"):
        result = {**saved["result"], "state": "checkpoint-reused"}
        if not app_item or app_item["id"] != result["id"]:
            raise ValueError("Checkpointed dashboard no longer matches Fabric inventory")
    else:
        checkpoint.put("dashboard", inputs, "running")
        result = publish_dashboard(app, targets, name, model["id"], app_item,
                                   fresh_connector=fresh_connector)
        inputs["source_sha256"] = dashboard_fingerprint(app)
        checkpoint.put("dashboard", inputs, "running", result)
    verify_dashboard(app, targets["ml_workspace"]["id"], result)
    checkpoint.put("dashboard", inputs, "complete", result)
    return result


def deploy(root: Path, target_path: Path, output: Path, *, publish: bool,
           fresh_connector_baseline: Path | None = None, model_only: bool = False,
           checkpoint_path: Path | None = None, retry_publication: bool = False,
           early: bool = False) -> dict[str, Any]:
    if model_only and not publish:
        raise ValueError("Model-only deployment requires publication")
    if early and (model_only or not publish):
        raise ValueError("Early deployment publishes the model and dashboard before the data tables exist")
    if output.exists():
        raise ValueError("Choose a new evidence path; existing evidence is preserved")
    original = target_path.read_bytes()
    targets = json.loads(original)
    checkpoint = CheckpointStore(checkpoint_path, targets)
    ml.verify_env(root, targets)
    parts, binding = local_definition(root)
    client = fabric.FabricClient(skill_name="semantic-model-authoring")
    _, _, lakehouse, workspace, lakehouse_id = fabric._target_resources(client, targets)
    parts = bind_definition(parts, binding, workspace, lakehouse_id)
    names = targets.get("analytics") or {"semantic_model_name": MODEL, "dashboard_name": APP}
    for name in (names["semantic_model_name"], names["dashboard_name"]):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,254}", name):
            raise ValueError("Analytics item names must be simple configured names")
    result: dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).isoformat(), "workspace_id": workspace,
        "state": "checking", "model": {}, "dashboard": {},
        "data_refresh": "not requested", "notebook_execution": "not requested",
        "browser_testing": "manual; not verified",
    }
    started = time.perf_counter()
    pending_stage = "sources"

    def save_item(key: str, item: dict[str, Any]) -> None:
        nonlocal original
        result[key] = item
        write_json(output, result)
        if not publish:
            return
        if target_path.read_bytes() != original:
            raise ValueError("Target state changed during deployment; no state overwrite")
        targets.setdefault("analytics", names)
        targets.setdefault("items", {})[key] = item
        targets.setdefault("links", {})[key] = f"https://app.fabric.microsoft.com/groups/{workspace}/items/{item['id']}"
        write_json(target_path, targets)
        original = target_path.read_bytes()

    try:
        if not early:
            verify_sources(client, targets, lakehouse, parts, binding)
        inventory = fabric._get_pages(client, f"{fabric.API}/workspaces/{workspace}/items")
        saved_model = (targets.get("items") or {}).get("analytics_model") or {}
        model = select_item(inventory, names["semantic_model_name"], "SemanticModel", saved_model)
        fresh_connector = False
        if model_only and fresh_connector_baseline is not None and model and not saved_model.get("id"):
            raise ValueError("An unrecorded semantic model already exists; inspect before adopting it")
        saved_app = (targets.get("items") or {}).get("dashboard_app")
        app_item = select_item(inventory, names["dashboard_name"], "AppBackend", saved_app)
        app = root / APP_PATH
        verify_registry(app, workspace, app_item)
        if model_only:
            if fresh_connector_baseline is not None and not app_item:
                verify_fresh_connector(app, fresh_connector_baseline, app_item)
        else:
            config = inspect_app(app)
            node_command(app, rayfin=True)
            placeholder = {"workspace_id": ZERO, "item_id": ZERO}
            expected = {"workspace_id": workspace, "item_id": model["id"]} if model else placeholder
            if config["connector"] not in (placeholder, expected):
                if fresh_connector_baseline is None:
                    raise ValueError("Dashboard connector targets a different model; no remote writes attempted")
                verify_fresh_connector(app, fresh_connector_baseline, app_item)
                fresh_connector = True
        if not publish:
            if model:
                current = fingerprint(get_definition(client, workspace, model["id"]))
                if current != fingerprint(parts) and current != saved_model.get("definition_sha256"):
                    raise ValueError("Remote semantic model differs from saved deployment; preserve remote edits")
                verify_runtime_tables(workspace, model["id"], set(binding["tables"]))
            result.update(state="ready", model={"state": "existing" if model else "absent"},
                          dashboard={"state": "existing" if app_item else "absent"})
        else:
            stage = output.parent / (output.stem + "-definition")
            if stage.exists():
                raise ValueError("Staged definition already exists; no overwrite")
            for path, content in parts.items():
                destination = stage / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            result["model"] = model_deploy(client, workspace, names["semantic_model_name"], parts,
                                          model, saved_model, lambda item: save_item("analytics_model", item))
            checkpoint.put("semantic-model", {"definition_sha256": fingerprint(parts),
                                             "name": names["semantic_model_name"]},
                           "complete", result["model"])
            pending_stage = "framing"
            if not early:
                verify_runtime_tables(workspace, result["model"]["id"], set(binding["tables"]))
            if model_only:
                result["state"] = "model-ready"
            else:
                pending_stage = "dashboard"
                result["dashboard"] = checkpointed_dashboard(
                    app, targets, names["dashboard_name"], result["model"], app_item, checkpoint,
                    fresh_connector=fresh_connector, retry_publication=retry_publication,
                )
                save_item("dashboard_app", {"id": result["dashboard"]["id"],
                                          "displayName": names["dashboard_name"], "type": "AppBackend",
                                          "hosting_url": result["dashboard"]["hosting_url"]})
                result["state"] = "early-deployed" if early else "deployed"
    except ml.PrerequisiteMissing as error:
        result.update(state="pending", reason=str(error), pending_stage=pending_stage)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        result.update(state="failed", reason=str(error))
        write_json(output, result)
        raise
    finally:
        result["seconds"] = round(time.perf_counter() - started, 1)
        write_json(output, result)
    summary = root / "fabric/build/deployment-summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    with summary.open("a", encoding="utf-8") as file:
        file.write(f"\n## Analytics lane: {result['state']}\n\n")
        file.write(f"- Evidence: `{output.name}`; elapsed {result['seconds']}s.\n")
        if result.get("reason"):
            file.write(f"- {result['reason']}\n")
        if result["dashboard"].get("hosting_url"):
            file.write(f"- Protected dashboard: {result['dashboard']['hosting_url']}\n")
        file.write("- No data refresh or notebook execution. Browser/data testing remains manual.\n")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-local", action="store_true")
    mode.add_argument("--check-target", action="store_true")
    mode.add_argument("--deploy", action="store_true")
    mode.add_argument("--deploy-model", action="store_true",
                      help="deploy only the semantic model; never publish the dashboard")
    root = Path(__file__).resolve().parents[2]
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--checkpoint", type=Path, help="Durable semantic-model/dashboard evidence")
    parser.add_argument("--early", action="store_true",
                        help="with --deploy: publish model and dashboard before data tables exist; "
                             "a later --deploy run frames the model and verifies")
    parser.add_argument("--retry-publication", action="store_true",
                        help="Explicitly retry a dashboard publication whose outcome was uncertain")
    parser.add_argument("--fresh-connector-baseline", type=Path,
                        help="verified configuration fingerprint for an isolated fresh dashboard")
    args = parser.parse_args()
    try:
        if args.check_local:
            parts, binding = local_definition(root)
            bind_definition(parts, binding, ZERO, ZERO)
            print(json.dumps({"state": "local-source-ready", "definition_parts": len(parts),
                              "tables": list(binding["tables"]), "network_calls": False}))
            return 0
        output = args.output or root / "fabric/build" / (
            "analytics-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".json")
        result = deploy(root, args.targets, output, publish=args.deploy or args.deploy_model,
                        fresh_connector_baseline=args.fresh_connector_baseline,
                        model_only=args.deploy_model, checkpoint_path=args.checkpoint,
                        retry_publication=args.retry_publication, early=args.early)
        print(json.dumps(result, indent=2))
        return 2 if result["state"] == "pending" else 0
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ERROR: analytics: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

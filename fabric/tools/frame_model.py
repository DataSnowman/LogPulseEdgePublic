"""Run the one-time Direct Lake framing refresh on the deployed semantic model, then wait for it."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

try:
    from . import deploy_notebooks as nb
    from .deployment_state import CheckpointStore
except ImportError:
    import deploy_notebooks as nb
    from deployment_state import CheckpointStore

POWERBI = "https://api.powerbi.com/v1.0/myorg"
RESOURCE = "https://analysis.windows.net/powerbi/api"
MODEL = "DeviceMaintenancePredictions"


TABLES_NOT_READY_EXIT = 3


class TablesNotReady(RuntimeError):
    """The refresh failed only because Direct Lake source tables are not visible yet."""


def missing_tables(job: dict[str, Any]) -> list[str]:
    """Table names from a failed refresh whose source tables do not exist yet (empty for other failures)."""
    try:
        text = json.loads(job.get("serviceExceptionJson") or "{}").get("errorDescription") or ""
    except (ValueError, AttributeError):
        return []
    if "do not exist or access was denied" not in text:
        return []
    return re.findall(r"<oii>(.*?)</oii>", text)


def pbi(tokens, method: str, path: str, body: dict | None = None, *, include_headers: bool = False):
    request = Request(POWERBI + path, method=method, headers={
        "Authorization": f"Bearer {tokens.get(RESOURCE)}", "Content-Type": "application/json",
    }, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(request, timeout=60) as response:
            raw = response.read()
            result = (response.status, json.loads(raw) if raw else {})
            return (*result, dict(response.headers)) if include_headers else result
    except HTTPError as error:
        raise RuntimeError(f"Power BI {method} {path} failed with HTTP {error.code}") from error


def frame(
    targets: dict[str, Any], model_name: str, timeout: int = 600, *,
    checkpoint: Path | None = None,
) -> dict[str, Any]:
    store = CheckpointStore(checkpoint, targets)
    client = nb.FabricClient()
    workspace_id = nb._guid((targets.get("workspace") or targets["ml_workspace"])["id"], "Workspace")
    models = [item for item in nb._get_pages(client, f"{nb.API}/workspaces/{workspace_id}/items")
              if item["type"] == "SemanticModel" and item["displayName"] == model_name]
    if len(models) != 1:
        raise RuntimeError(f"Expected exactly one semantic model named {model_name!r}; found {len(models)}")
    model_id = nb._guid(models[0]["id"], "Semantic model")
    saved = (targets.get("items") or {}).get("analytics_model") or {}
    if str(saved.get("id", "")).lower() != model_id.lower() or not saved.get("definition_sha256"):
        raise ValueError("Framing requires the matching saved analytics_model ID and definition_sha256; deploy the model first")
    inputs = {"workspace_id": workspace_id, "model_id": model_id,
              "definition_sha256": saved["definition_sha256"]}
    name = "direct-lake-framing"

    def base_for(execution_inputs):
        return f"/groups/{execution_inputs['workspace_id']}/datasets/{execution_inputs['model_id']}/refreshes"

    def history(execution_inputs):
        _, page = pbi(client.tokens, "GET", base_for(execution_inputs))
        jobs = page.get("value")
        if not isinstance(jobs, list):
            raise RuntimeError("Framing refresh history is malformed; inspect refresh history before resuming")
        ids = [str(job.get("requestId", "")).lower() for job in jobs]
        if any(not identifier for identifier in ids) or len(ids) != len(set(ids)):
            raise RuntimeError("Framing refresh history lacks unique requestIds; inspect it before resuming")
        return jobs

    def save(execution_inputs, state, result=None, **details):
        return store.put(name, execution_inputs, state, result, execution_inputs=execution_inputs, **details)

    def accepted_id(record, execution_inputs):
        raw = record.get("location")
        identifier = record.get("request_id")
        if raw:
            try:
                parts = urlsplit(raw)
                prefix = "/v1.0/myorg" + base_for(execution_inputs) + "/"
                host = (parts.hostname or "").lower()
                if (parts.scheme != "https"
                        or not (host == "api.powerbi.com" or host.endswith(".analysis.windows.net"))
                        or parts.username or parts.password or parts.port
                        or parts.query or parts.fragment or not parts.path.startswith(prefix)):
                    raise ValueError("Invalid refresh Location")
                location_id = nb._guid(parts.path[len(prefix):], "Refresh request")
                if identifier and str(identifier).lower() != location_id:
                    raise ValueError("Refresh identity mismatch")
                identifier = location_id
            except (ValueError, TypeError):
                raise RuntimeError("Accepted framing Location is invalid; inspect the saved refresh before resuming") from None
        if identifier:
            try:
                return nb._guid(identifier, "Refresh request")
            except ValueError:
                raise RuntimeError("Accepted framing requestId is invalid; inspect the saved refresh before resuming") from None
        return None

    def inspect(record, execution_inputs):
        jobs = history(execution_inputs)
        identifier = accepted_id(record, execution_inputs)
        if identifier is None:
            baseline = record.get("baseline_request_ids")
            if not isinstance(baseline, list):
                raise RuntimeError("Framing checkpoint lacks a refresh baseline; inspect refresh history")
            candidates = [job for job in jobs if str(job["requestId"]).lower() not in baseline]
            if len(candidates) != 1:
                raise RuntimeError(
                    "Uncertain framing submission: inspect refresh history against the checkpoint baseline; "
                    f"found {len(candidates)} candidates. No refresh was resubmitted"
                )
            identifier = nb._guid(candidates[0]["requestId"], "Reconciled refresh")
            record = save(execution_inputs, "running", request_id=identifier,
                          baseline_request_ids=baseline, submitted_http=record.get("submitted_http"))
        matches = [job for job in jobs if str(job["requestId"]).lower() == identifier]
        if len(matches) != 1:
            raise RuntimeError("Checkpoint framing refresh is missing or deleted; inspect refresh history before any new run")
        job = matches[0]
        state = job.get("status")
        if state == "Completed":
            result = {"state": "framed", "model_id": execution_inputs["model_id"], "request_id": identifier,
                      "refresh_type": job.get("refreshType"), "submitted_http": record.get("submitted_http")}
            save(execution_inputs, "complete", result, request_id=identifier,
                 submitted_http=record.get("submitted_http"))
            return result
        if state in {"Failed", "Disabled", "Cancelled", "Canceled"}:
            save(execution_inputs, "failed", request_id=identifier, remote_status=state)
            missing = missing_tables(job)
            if missing:
                raise TablesNotReady(
                    f"Framing refresh {identifier} {state}: Lakehouse tables are not visible to the model yet "
                    f"({', '.join(missing)}); this is expected shortly after the notebooks finish"
                )
            raise RuntimeError(
                f"Framing refresh {identifier} {state}; inspect the failed refresh, then explicitly choose a "
                "NEW FRAMING CHECKPOINT (--checkpoint <new-path>) for frame_model.py only; "
                "do not restart the full deployment"
            )
        if record["status"] in {"complete", "failed"}:
            raise RuntimeError("Checkpoint framing terminal status no longer matches the exact refresh; inspect it")
        return save(execution_inputs, "running", request_id=identifier,
                    submitted_http=record.get("submitted_http"))

    previous = store.peek(name)
    if previous and store.get(name, inputs) is None:
        previous_inputs = previous.get("execution_inputs")
        if (not isinstance(previous_inputs, dict) or set(previous_inputs) != set(inputs)
                or previous_inputs.get("workspace_id") != workspace_id):
            raise RuntimeError("Previous model framing identity is incomplete; inspect it before changing model inputs")
        nb._guid(previous_inputs["model_id"], "Previous semantic model")
        store.get(name, previous_inputs, strict=True)
        previous_result = inspect(previous, previous_inputs)
        if previous_result.get("state") != "framed":
            raise RuntimeError("Previous model framing is still in flight; finish it before framing a changed model")
    record = store.get(name, inputs)
    if record is None:
        jobs = history(inputs)
        active = [job for job in jobs if job.get("status") not in
                  {"Completed", "Failed", "Disabled", "Cancelled", "Canceled"}]
        if active:
            raise RuntimeError("A framing refresh is already active without this checkpoint; inspect it before submitting")
        baseline = [str(job["requestId"]).lower() for job in jobs]
        record = save(inputs, "submitting", baseline_request_ids=baseline)
        status, body, headers = pbi(client.tokens, "POST", base_for(inputs), {"type": "full"}, include_headers=True)
        headers = {key.lower(): value for key, value in headers.items()}
        location = headers.get("location")
        if location:
            try:
                parts = urlsplit(location)
                if parts.username or parts.password or parts.query or parts.fragment:
                    location = "<redacted unsafe refresh Location>"
            except ValueError:
                location = "<redacted malformed refresh Location>"
        record = save(inputs, "running", baseline_request_ids=baseline, submitted_http=status,
                      location=location,
                      request_id=(body or {}).get("requestId") or headers.get("x-ms-request-id"))
        if status not in {200, 202}:
            raise RuntimeError(f"Unexpected framing submission response: HTTP {status}; inspect checkpoint before retry")
        accepted_id(record, inputs)
        time.sleep(3)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = inspect(record, inputs)
        if record.get("state") == "framed":
            return record
        print("Framing refresh: in flight", flush=True)
        time.sleep(3)
    raise TimeoutError("Timed out waiting for the framing refresh")


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    parser.add_argument("--model-name", default=MODEL)
    parser.add_argument("--output", type=Path, help="New evidence path")
    parser.add_argument("--checkpoint", type=Path, help="Durable exact-refresh state for this run")
    args = parser.parse_args()
    try:
        if args.output and args.output.exists():
            raise ValueError("The evidence file already exists; choose a new --output path")
        result = frame(json.loads(args.targets.read_text(encoding="utf-8")), args.model_name, checkpoint=args.checkpoint)
    except TablesNotReady as error:
        print(f"WAITING: {error}", file=sys.stderr)
        return TABLES_NOT_READY_EXIT
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

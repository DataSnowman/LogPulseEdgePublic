"""Atomic, input-fingerprinted deployment checkpoints, separate from targets."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

try:
    from .upload_wheel import write_json_atomic
except ImportError:
    from upload_wheel import write_json_atomic


def fingerprint(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _identity(targets: dict) -> list[str | None]:
    def normalize(value):
        if value is None:
            return None
        text = str(value).strip().lower()
        if not text:
            return None
        try:
            return str(UUID(text))
        except ValueError:
            return text

    workspace_id = normalize((targets.get("workspace") or {}).get("id"))
    ml_workspace_id = normalize((targets.get("ml_workspace") or {}).get("id"))
    if workspace_id and ml_workspace_id and workspace_id != ml_workspace_id:
        raise ValueError("Inconsistent target identity: workspace.id and ml_workspace.id must identify the same workspace")
    return [normalize(targets.get("tenant_id")), normalize((targets.get("capacity") or {}).get("id")),
            workspace_id or ml_workspace_id, normalize((targets.get("app_workspace") or {}).get("id")),
            normalize((targets.get("lakehouse") or {}).get("id"))]


class CheckpointStore:
    VERSION = 1

    def __init__(self, path: Path | None, targets: dict):
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        identity = _identity(targets)
        self._state = {"version": self.VERSION, "target_identity": identity, "records": {}}
        if self.path is not None and self.path.exists():
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != self.VERSION:
                    raise ValueError("unsupported schema version")
                if (not isinstance(state.get("target_identity"), list) or len(state["target_identity"]) != 5
                        or any(value is not None and not isinstance(value, str) for value in state["target_identity"])):
                    raise ValueError("invalid target identity")
                records = state.get("records")
                if not isinstance(records, dict):
                    raise ValueError("invalid records")
                for name, record in records.items():
                    if (not isinstance(name, str) or not isinstance(record, dict)
                            or not isinstance(record.get("inputs_sha256"), str)
                            or len(record["inputs_sha256"]) != 64
                            or any(c not in "0123456789abcdef" for c in record["inputs_sha256"])
                            or not isinstance(record.get("status"), str) or not record["status"]
                            or not isinstance(record.get("created_at"), str)
                            or not isinstance(record.get("updated_at"), str)
                            or "result" not in record
                            or (record["result"] is not None and not isinstance(record["result"], dict))):
                        raise ValueError("invalid checkpoint record")
                    datetime.fromisoformat(record["created_at"])
                    datetime.fromisoformat(record["updated_at"])
                    if record["result"] is None:
                        record["result"] = {}
                fingerprint(state)
            except (ValueError, TypeError) as error:
                raise ValueError("Malformed checkpoint or unsupported schema; inspect the checkpoint before resuming") from error
            if state["target_identity"] != identity:
                raise ValueError("Checkpoint target identity changed; use the original targets or a new checkpoint path")
            self._state = state

    def get(self, name: str, inputs: Any, *, strict: bool = False) -> dict | None:
        digest = fingerprint(inputs)
        with self._lock:
            record = self._state["records"].get(name)
            if record is not None and record["inputs_sha256"] != digest:
                if strict:
                    raise ValueError(
                        f"Checkpoint inputs changed for {name}; inspect the recorded job and restore its inputs, "
                        "or explicitly start a new run with a new checkpoint after verifying no job is in flight"
                    )
                return None
            return copy.deepcopy(record)

    def peek(self, name: str) -> dict | None:
        """Inspect prior state before deciding whether changed inputs are safe."""
        with self._lock:
            return copy.deepcopy(self._state["records"].get(name))

    def put(self, name: str, inputs: Any, status: str, result: dict | None = None, **details) -> dict:
        digest = fingerprint(inputs)
        if not isinstance(status, str) or not status or (result is not None and not isinstance(result, dict)):
            raise ValueError("Checkpoint status must be nonempty and result must be a dict or None")
        with self._lock:
            previous = self._state["records"].get(name) or {}
            now = datetime.now(timezone.utc).isoformat()
            record = {**copy.deepcopy(details), "inputs_sha256": digest, "status": status,
                      "result": copy.deepcopy(result) if result is not None else {},
                      "created_at": previous.get("created_at", now),
                      "updated_at": now}
            if status == "complete":
                record["completed_at"] = now
            fingerprint(record)
            updated = copy.deepcopy(self._state)
            updated["records"][name] = record
            if self.path is not None:
                write_json_atomic(self.path, updated)
            self._state = updated
            return copy.deepcopy(record)

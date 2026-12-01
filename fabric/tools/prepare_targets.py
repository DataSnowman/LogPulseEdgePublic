"""Prepare ignored Fabric target state from literal key/value configuration."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import UUID


_ALLOWED_KEYS = {
    "FABRIC_TENANT_ID",
    "FABRIC_CAPACITY_NAME",
    "FABRIC_CAPACITY_ID",
    "FABRIC_WORKSPACE_NAME",
    "FABRIC_WORKSPACE_ID",
    "APP_WORKSPACE_NAME",
    "APP_WORKSPACE_ID",
    "ML_WORKSPACE_NAME",
    "ML_WORKSPACE_ID",
    "ML_LAKEHOUSE_NAME",
    "ML_LAKEHOUSE_ID",
}
_NAME_KEYS = {
    "FABRIC_CAPACITY_NAME",
    "FABRIC_WORKSPACE_NAME",
    "APP_WORKSPACE_NAME",
    "ML_WORKSPACE_NAME",
    "ML_LAKEHOUSE_NAME",
}
_ID_KEYS = {
    "FABRIC_TENANT_ID",
    "FABRIC_CAPACITY_ID",
    "FABRIC_WORKSPACE_ID",
    "APP_WORKSPACE_ID",
    "ML_WORKSPACE_ID",
    "ML_LAKEHOUSE_ID",
}
_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,254}\Z")


def parse_variables_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=(.*)", line)
        if match is None:
            raise ValueError(f"{path}:{line_number}: expected a literal KEY=VALUE line")
        key, value = match.groups()
        if key not in _ALLOWED_KEYS:
            raise ValueError(f"{path}:{line_number}: unsupported key {key}")
        if key in values:
            raise ValueError(f"{path}:{line_number}: duplicate key {key}")
        value = value.strip()
        if value.startswith(("'", '"')) or value.endswith(("'", '"')):
            raise ValueError(f"{path}:{line_number}: values must be unquoted literals")
        if key in _NAME_KEYS and value and not _NAME_PATTERN.fullmatch(value):
            raise ValueError(f"{path}:{line_number}: invalid target name for {key}")
        if key in _ID_KEYS and value:
            try:
                value = str(UUID(value))
            except ValueError as error:
                raise ValueError(f"{path}:{line_number}: invalid GUID for {key}") from error
        values[key] = value
    return values


def load_variables(root: Path, config: Path | None = None) -> dict[str, str]:
    paths = (config,) if config is not None else (
        root / ".env", root / "variables.env", root / "fabric/config/variables.env",
    )
    values: dict[str, str] = {}
    origins: dict[str, Path] = {}
    for path in paths:
        if not path.exists() and config is None:
            continue
        for key, value in parse_variables_env(path).items():
            if value and values.get(key) and values[key] != value:
                raise ValueError(f"Conflicting {key} selectors in {origins[key]} and {path}; no files changed")
            if value or key not in values:
                values[key] = value
                origins[key] = path
    return values


def collect_interactive_values(
    initial_values: dict[str, str] | None = None,
    input_fn: Callable[[str], str] | None = None,
) -> dict[str, str]:
    if input_fn is None:
        input_fn = input
    values = dict(initial_values or {})
    if not values.get("FABRIC_WORKSPACE_NAME"):
        app_name = values.get("APP_WORKSPACE_NAME")
        ml_name = values.get("ML_WORKSPACE_NAME")
        if app_name and ml_name and app_name == ml_name:
            values["FABRIC_WORKSPACE_NAME"] = app_name
        elif app_name and ml_name:
            raise ValueError("APP_WORKSPACE_NAME and ML_WORKSPACE_NAME conflict; use FABRIC_WORKSPACE_NAME")
    prompts = (
        ("FABRIC_TENANT_ID", "Fabric tenant ID", None),
        ("FABRIC_CAPACITY_NAME", "Existing active Fabric capacity name", "FABRIC_CAPACITY_ID"),
        ("FABRIC_WORKSPACE_NAME", "Fabric workspace name", "FABRIC_WORKSPACE_ID"),
        ("ML_LAKEHOUSE_NAME", "ML Lakehouse name", "ML_LAKEHOUSE_ID"),
    )
    missing = [(key, prompt) for key, prompt, id_key in prompts
               if not values.get(key) and (id_key is None or not values.get(id_key))]
    if missing and input_fn is input and not sys.stdin.isatty():
        raise ValueError("Missing target values: " + ", ".join(key for key, _ in missing)
                         + ". Complete the root .env or run --interactive in a terminal.")
    if missing:
        print("Enter approved target names only; do not enter credentials.")
    try:
        for key, prompt in missing:
            value = input_fn(f"{prompt}: ").strip()
            if value:
                values[key] = value
    except (EOFError, KeyboardInterrupt) as error:
        raise ValueError("Target entry ended; complete the root .env and run the command again.") from error
    return values


def validate_target_values(values: dict[str, str]) -> dict[str, str]:
    validated: dict[str, str] = {}
    for key, raw_value in values.items():
        if key not in _ALLOWED_KEYS:
            raise ValueError(f"unsupported target key {key}")
        value = raw_value.strip()
        if key in _NAME_KEYS and value and not _NAME_PATTERN.fullmatch(value):
            raise ValueError(f"invalid target name for {key}")
        if key in _ID_KEYS and value:
            try:
                value = str(UUID(value))
            except ValueError as error:
                raise ValueError(f"invalid GUID for {key}") from error
        validated[key] = value
    return validated


def build_target_inventory(values: dict[str, str]) -> dict[str, object]:
    values = validate_target_values(values)
    workspace_name = values.get("FABRIC_WORKSPACE_NAME")
    workspace_id = values.get("FABRIC_WORKSPACE_ID")
    if not workspace_name:
        app_name = values.get("APP_WORKSPACE_NAME")
        ml_name = values.get("ML_WORKSPACE_NAME")
        if app_name and ml_name and app_name == ml_name:
            workspace_name = app_name
        elif app_name and ml_name:
            raise ValueError("APP_WORKSPACE_NAME and ML_WORKSPACE_NAME must match for one-workspace deployment")
    if not workspace_id:
        app_id = values.get("APP_WORKSPACE_ID")
        ml_id = values.get("ML_WORKSPACE_ID")
        if app_id and ml_id and app_id == ml_id:
            workspace_id = app_id
        elif app_id and ml_id:
            raise ValueError("APP_WORKSPACE_ID and ML_WORKSPACE_ID must match for one-workspace deployment")
    missing = ["FABRIC_TENANT_ID"] if not values.get("FABRIC_TENANT_ID") else []
    if not (values.get("FABRIC_CAPACITY_NAME") or values.get("FABRIC_CAPACITY_ID")):
        missing.append("FABRIC_CAPACITY_NAME or FABRIC_CAPACITY_ID")
    if not (workspace_name or workspace_id):
        missing.append("FABRIC_WORKSPACE_NAME or FABRIC_WORKSPACE_ID")
    if not (values.get("ML_LAKEHOUSE_NAME") or values.get("ML_LAKEHOUSE_ID")):
        missing.append("ML_LAKEHOUSE_NAME or ML_LAKEHOUSE_ID")
    if missing:
        raise ValueError(f"missing required target values: {', '.join(missing)}")

    workspace_name = values.get("FABRIC_WORKSPACE_NAME") or None
    workspace_id = values.get("FABRIC_WORKSPACE_ID") or None
    return {
        "mode": "deploy_or_reuse",
        "tenant_id": values["FABRIC_TENANT_ID"],
        "capacity": {
            "name": values.get("FABRIC_CAPACITY_NAME") or None,
            "id": values.get("FABRIC_CAPACITY_ID") or None,
        },
        "workspace": {
            "name": workspace_name,
            "id": workspace_id,
        },
        # Compatibility surfaces for helpers not yet migrated to the one-workspace model.
        "app_workspace": {
            "name": workspace_name,
            "id": workspace_id,
        },
        "ml_workspace": {
            "name": workspace_name,
            "id": workspace_id,
        },
        "lakehouse": {
            "name": values.get("ML_LAKEHOUSE_NAME") or None,
            "id": values.get("ML_LAKEHOUSE_ID") or None,
            "enable_schemas": True,
        },
        "items": {},
        "links": {},
        "live_verified_during_v2_setup": False,
    }


def write_target_inventory(path: Path, inventory: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(json.dumps(inventory, indent=2) + "\n")


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        description="Collect or validate Fabric targets and prepare ignored local state."
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="optional literal KEY=VALUE config file",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="prompt for values missing from the optional literal config",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=root / "fabric" / "config" / "targets.local.json",
        help="ignored target inventory path",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="create the output file without overwriting existing state",
    )
    args = parser.parse_args()

    try:
        values = load_variables(root, args.config)
        if args.interactive:
            values = collect_interactive_values(values)
        inventory = build_target_inventory(values)
        if not args.write:
            print(json.dumps(inventory, indent=2))
            return 0
        write_target_inventory(args.output, inventory)
        print(f"Prepared local target inventory: {args.output}")
        return 0
    except (OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

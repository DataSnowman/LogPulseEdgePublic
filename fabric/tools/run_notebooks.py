"""Run the deployed notebooks 00-03 in order through the Fabric Jobs API; stop at the first failure."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

try:
    from . import deploy_notebooks as nb
    from .deployment_state import CheckpointStore, fingerprint
except ImportError:
    import deploy_notebooks as nb
    from deployment_state import CheckpointStore, fingerprint

SEQUENCE = nb.RUN_ORDER[:4]


def run_all(
    targets: dict[str, Any], names: tuple[str, ...], *,
    checkpoint: Path | None = None, retry_failed: bool = False,
    inputs_fingerprint: str | None = None,
) -> dict[str, Any]:
    store = CheckpointStore(checkpoint, targets)
    client = nb.FabricClient()
    _, _, lakehouse, workspace_id, lakehouse_id = nb._target_resources(client, targets)
    items = {}
    for item in nb._list_notebooks(client, workspace_id):
        name = item["displayName"]
        if name not in names:
            continue
        if name in items:
            raise RuntimeError(f"Multiple deployed notebooks match {name!r}; inspect them before running jobs")
        items[name] = item
    missing = [name for name in names if name not in items]
    if missing:
        raise RuntimeError(f"Notebooks are not deployed: {missing}; run the ML lane first")
    runs, timings = [], {}
    for name in names:
        started = time.perf_counter()
        config = nb._read_remote_config(workspace_id, lakehouse_id, lakehouse, require_approved_model=False)
        inputs = {"config_sha256": fingerprint(config), "deployment_inputs": inputs_fingerprint}
        runs.append(nb._run_notebook(
            client, workspace_id, lakehouse_id, items[name], lakehouse["displayName"],
            checkpoint=store, inputs=inputs, retry_failed=retry_failed,
        ))
        timings[name] = round(time.perf_counter() - started, 1)
        print(f"Timing {name}: {timings[name]}s", flush=True)
    return {"state": "executed", "workspace_id": workspace_id, "runs": runs, "timings_seconds": timings}


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    parser.add_argument("--only", nargs="+", choices=SEQUENCE, help="Run a subset, still in order")
    parser.add_argument("--output", type=Path, help="New evidence path")
    parser.add_argument("--checkpoint", type=Path, help="Durable per-notebook execution state for this run")
    parser.add_argument("--retry-failed", action="store_true", help="Explicitly retry failed notebook jobs")
    parser.add_argument("--inputs-fingerprint", help="Wheel/data/config fingerprint supplied by the deployment")
    args = parser.parse_args()
    try:
        if args.output and args.output.exists():
            raise ValueError("The evidence file already exists; choose a new --output path")
        names = tuple(name for name in SEQUENCE if not args.only or name in args.only)
        result = run_all(nb._load_targets(args.targets), names, checkpoint=args.checkpoint,
                         retry_failed=args.retry_failed, inputs_fingerprint=args.inputs_fingerprint)
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

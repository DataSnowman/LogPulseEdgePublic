"""Read-only validation of the existing approved staged pilot."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

SPLITS = ("train", "validation", "test_future_known_assets", "test_unseen_assets")
DATASET_FILES = tuple(f"{name}.csv" for name in SPLITS) + (
    "manifests/split_manifest.json", "manifests/generation_config.json",
    "manifests/validation_summary.json",
)


def file_hash(path: Path) -> str:
    """Hash text files using canonical CRLF line endings across platforms."""
    content = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return hashlib.sha256(content).hexdigest()


def validate_dataset(directory: Path, *, check_hashes: bool = True) -> dict[str, Any]:
    """Validate the exact pilot package, split isolation, chronology, and file hashes."""
    files = {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()}
    if files != set(DATASET_FILES) | {"staging-manifest.json"}:
        raise ValueError("Staged directory must contain only the exact approved pilot allowlist")
    staged = json.loads((directory / "staging-manifest.json").read_text(encoding="utf-8"))
    import re
    if not re.fullmatch(r"pilot-[a-f0-9]{16}", str(staged.get("dataset_version", ""))):
        raise ValueError("Invalid immutable pilot dataset version")
    if set(staged["sha256"]) != set(DATASET_FILES):
        raise ValueError("Dataset hash manifest does not match the approved allowlist")
    if check_hashes:
        for name, expected in staged["sha256"].items():
            if file_hash(directory / name) != expected:
                raise ValueError(f"Dataset checksum mismatch: {name}")
    manifest = json.loads((directory / "manifests/split_manifest.json").read_text(encoding="utf-8"))
    generation = json.loads((directory / "manifests/generation_config.json").read_text(encoding="utf-8"))["generation_config"]
    summary = json.loads((directory / "manifests/validation_summary.json").read_text(encoding="utf-8"))
    if summary.get("status") != "passed":
        raise ValueError("Pilot validation must pass before staging or upload")
    members = [set(manifest[key]) for key in ("train_machine_ids", "validation_machine_ids", "unseen_test_machine_ids")]
    if any(members[a] & members[b] for a, b in ((0, 1), (0, 2), (1, 2))):
        raise ValueError("Pilot machine memberships overlap")
    if len(set.union(*members)) != 8 or generation.get("machine_count") != 8:
        raise ValueError("This deployment workflow accepts only the eight-device pilot")
    cutoff = date.fromisoformat(manifest["train_cutoff"])
    future = date.fromisoformat(manifest["future_test_start"])
    if (future - cutoff).days < manifest["prediction_horizon_days"]:
        raise ValueError("Temporal gap is shorter than the prediction horizon")
    splits = {}
    for name in SPLITS:
        with (directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != manifest["output_schemas"][f"{name}.csv"]:
                raise ValueError(f"{name} schema differs from split manifest")
            rows = list(reader)
        expected_members = members[0] if name in ("train", "test_future_known_assets") else members[1 if name == "validation" else 2]
        seen = set()
        prior_by_machine: dict[str, datetime] = {}
        for row in rows:
            machine = row["machine_id"]
            timestamp = datetime.fromisoformat(row["prediction_timestamp"])
            if machine not in expected_members or (machine, timestamp) in seen:
                raise ValueError(f"{name} contains an unexpected device or duplicate snapshot")
            seen.add((machine, timestamp))
            if machine in prior_by_machine and timestamp < prior_by_machine[machine]:
                raise ValueError(f"{name} is not chronological per machine")
            prior_by_machine[machine] = timestamp
            if name == "train" and timestamp.date() > cutoff:
                raise ValueError("Training rows extend past the training cutoff")
            if name.startswith("test_") and timestamp.date() < future:
                raise ValueError("Test rows precede the future test boundary")
        if len(rows) != staged["row_counts"][f"{name}.csv"]:
            raise ValueError(f"{name} row count differs from dataset manifest")
        splits[name] = rows
    return {"manifest": manifest, "generation": generation, "staged": staged, "splits": splits}

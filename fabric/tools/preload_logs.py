"""Preload bundled raw logs into the App-managed Fabric SQL database, matching the App's upload keys."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import deploy_notebooks as notebooks
    from .deployment_state import CheckpointStore
except ImportError:
    import deploy_notebooks as notebooks
    from deployment_state import CheckpointStore

SQL_RESOURCE = "https://database.windows.net/"
FILE_PATTERN = re.compile(r"^device-(\d{4})-(0[1-9]|1[0-2])\.log$")
MAX_LINE_LENGTH = 4000
BATCH_ROWS = 100


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def stable_key(*parts: str) -> str:
    # Mirrors stableKey() in apps/lp-rayfin-app/src/services/uploadLogs.ts.
    return sha256_text("\u0000".join(parts))


def read_lines(data: bytes) -> list[str]:
    # Mirrors readLogLines(): split on LF, drop one trailing CR per line and no final empty line.
    text = data.decode("utf-8")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    result = [line[:-1] if line.endswith("\r") else line for line in lines]
    if any(len(line) > MAX_LINE_LENGTH for line in result):
        raise ValueError("A log line exceeds the 4,000-character storage limit")
    return result


def collect_files(root: Path, sites: list[str]) -> list[dict[str, Any]]:
    files = []
    for site in sites:
        for path in sorted((root / site).glob("*/device-*.log")):
            match = FILE_PATTERN.fullmatch(path.name)
            if not match:
                raise ValueError(f"Unexpected log file name: {path}")
            data = path.read_bytes()
            files.append({
                "site_id": site, "machine_id": path.parent.name, "file_name": path.name,
                "month": f"{match[1]}-{match[2]}", "sha256": hashlib.sha256(data).hexdigest(),
                "lines": read_lines(data),
            })
    if not files:
        raise ValueError(f"No log files found for {', '.join(sites)} under {root}")
    return files


def find_sql_database(client: notebooks.FabricClient, workspace_id: str) -> dict[str, Any]:
    items = notebooks._get_pages(client, f"{notebooks.API}/workspaces/{workspace_id}/items")
    app_names = {item["displayName"] for item in items if item["type"] == "AppBackend"}
    databases = [item for item in items
                 if item["type"] == "SQLDatabase" and item["displayName"] in app_names]
    if not databases:
        raise RuntimeError("The App-managed SQL database does not exist yet; publish the Rayfin App first")
    if len(databases) != 1:
        raise ValueError("App-managed SQL database is ambiguous")
    database = client.get(
        f"{notebooks.API}/workspaces/{workspace_id}/sqlDatabases/{databases[0]['id']}").body or {}
    props = database.get("properties") or {}
    if not props.get("serverFqdn") or not props.get("databaseName"):
        raise RuntimeError("Fabric has not returned SQL connection details yet")
    return {"id": databases[0]["id"], "displayName": databases[0]["displayName"],
            "host": props["serverFqdn"].split(",")[0], "database": props["databaseName"]}


def connect(client: notebooks.FabricClient, database: dict[str, Any]):
    import certifi
    import pytds

    deadline = time.monotonic() + 300
    while True:
        try:
            return pytds.connect(
                dsn=database["host"], port=1433, database=database["database"],
                access_token_callable=lambda: client.tokens.get(SQL_RESOURCE),
                cafile=certifi.where(), validate_host=True, autocommit=False, timeout=60,
            )
        except Exception as error:  # a fresh database can refuse logins briefly
            if time.monotonic() > deadline:
                raise RuntimeError(f"Could not connect to the App SQL database: {error}") from error
            print(f"SQL database not ready ({type(error).__name__}); retrying", flush=True)
            time.sleep(15)


def missing_tables(cursor) -> list[str]:
    cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'dbo' "
                   "AND table_name IN ('LogRecords', 'LogUploads')")
    present = {row[0] for row in cursor.fetchall()}
    return sorted({"LogRecords", "LogUploads"} - present)


def wait_for_tables(cursor, timeout: int = 600) -> None:
    deadline = time.monotonic() + timeout
    while missing := missing_tables(cursor):
        if time.monotonic() > deadline:
            raise RuntimeError(f"App SQL tables are absent: {missing}; verify the Rayfin App publication")
        print(f"Waiting for App tables: {missing}", flush=True)
        time.sleep(15)


def load_file(connection, cursor, item: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    lines = item["lines"]
    idempotency = stable_key(item["site_id"], item["machine_id"], item["file_name"], item["sha256"])
    cursor.execute("SELECT id, file_sha256, site_id, machine_id, file_name, month, line_count, state "
                   "FROM dbo.LogUploads WHERE idempotency_key = %s", (idempotency,))
    row = cursor.fetchone()
    summary = {"file": f"{item['site_id']}/{item['machine_id']}/{item['file_name']}", "lines": len(lines)}
    if row:
        expected = (item["sha256"], item["site_id"], item["machine_id"], item["file_name"], item["month"], len(lines))
        if tuple(row[1:7]) != expected:
            raise RuntimeError(f"Existing upload for {summary['file']} has different metadata; stopping")
        upload_id, state = str(row[0]).lower(), row[7]
        cursor.execute("SELECT record_key FROM dbo.LogRecords WHERE upload_id = %s", (upload_id,))
        records = [r[0] for r in cursor.fetchall()]
        existing = set(records)
        if len(records) != len(existing):
            raise RuntimeError(f"Existing upload for {summary['file']} has duplicate record keys")
    else:
        upload_id, state, existing = str(uuid.uuid4()), None, set()
        if not dry_run:
            cursor.execute(
                "INSERT INTO dbo.LogUploads (id, idempotency_key, file_sha256, source_system, site_id, "
                "machine_id, file_name, month, line_count, state, uploaded_at) "
                "VALUES (%s, %s, %s, 'LogPulseApp', %s, %s, %s, %s, %s, 'UPLOADING', %s)",
                (upload_id, idempotency, item["sha256"], item["site_id"], item["machine_id"],
                 item["file_name"], item["month"], len(lines), datetime.now(timezone.utc).replace(tzinfo=None)))
    pending = []
    expected_keys = set()
    for number, raw in enumerate(lines, start=1):
        key = stable_key(upload_id, str(number), raw)
        expected_keys.add(key)
        if key not in existing:
            pending.append((key, number, raw))
    if existing - expected_keys:
        raise RuntimeError(f"Existing upload for {summary['file']} has unexpected records; stopping")
    summary.update(state="exists" if row else "new", missing_records=len(pending), upload_id=upload_id)
    if row and state == "COMPLETE" and not pending:
        summary["state"] = "verified"
        return summary
    if dry_run:
        return summary
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for start in range(0, len(pending), BATCH_ROWS):
        batch = pending[start:start + BATCH_ROWS]
        values = ", ".join(["(%s, %s, %s, %s, %s, %s, %s, %s, %s)"] * len(batch))
        params: list[Any] = []
        for key, number, raw in batch:
            params += [str(uuid.uuid4()), key, upload_id, item["machine_id"], item["site_id"],
                       item["file_name"], number, raw, now]
        cursor.execute("INSERT INTO dbo.LogRecords (id, record_key, upload_id, machine_id, site_id, "
                       "source_file, line_number, raw_line, uploaded_at) VALUES " + values, tuple(params))
    cursor.execute("SELECT COUNT(*) FROM dbo.LogRecords WHERE upload_id = %s", (upload_id,))
    stored = cursor.fetchone()[0]
    if stored != len(lines):
        raise RuntimeError(f"{summary['file']} stored {stored} of {len(lines)} lines; not marking COMPLETE")
    if state != "COMPLETE":
        cursor.execute("UPDATE dbo.LogUploads SET state = 'COMPLETE' WHERE id = %s", (upload_id,))
    connection.commit()
    summary["state"] = "complete"
    return summary


def preload(root: Path, targets: dict[str, Any], sites: list[str], *, dry_run: bool,
            checkpoint_path: Path | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    workspace_id = notebooks._guid((targets.get("app_workspace") or targets["workspace"])["id"], "App workspace")
    client = notebooks.FabricClient()
    files = collect_files(root / "data" / "rawlogs", sites)
    database = find_sql_database(client, workspace_id)
    checkpoint = CheckpointStore(checkpoint_path, targets)
    connection = connect(client, database)
    try:
        cursor = connection.cursor()
        wait_for_tables(cursor)
        results = []
        for item in files:
            name = f"sql-preload:{item['site_id']}/{item['machine_id']}/{item['file_name']}"
            inputs = {"sql_database_id": database["id"], "sha256": item["sha256"],
                      "site_id": item["site_id"], "machine_id": item["machine_id"],
                      "file_name": item["file_name"]}
            saved = checkpoint.get(name, inputs)
            outcome = load_file(connection, cursor, item, dry_run=dry_run)
            if saved and saved["status"] == "complete" and outcome["state"] == "verified":
                outcome["checkpoint_verified"] = True
            print(f"{outcome['file']}: {outcome['state']} ({outcome['missing_records']} rows to add of {outcome['lines']})",
                  flush=True)
            results.append(outcome)
            if not dry_run:
                checkpoint.put(name, inputs, "complete", outcome)
        cursor.execute("SELECT COUNT(*) FROM dbo.LogUploads WHERE state = 'COMPLETE'")
        complete = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM dbo.LogRecords")
        records = cursor.fetchone()[0]
    finally:
        connection.close()
    return {
        "state": "dry-run" if dry_run else "loaded", "workspace_id": workspace_id, "sql_database": database["id"],
        "sites": sites, "files": results, "complete_uploads": complete, "log_records": records,
        "seconds": round(time.perf_counter() - started, 1),
    }


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=root / "fabric/config/targets.local.json")
    parser.add_argument("--sites", nargs="+", default=["SITE-01"])
    parser.add_argument("--dry-run", action="store_true", help="Report what would be inserted; write nothing")
    parser.add_argument("--output", type=Path, help="New evidence path")
    parser.add_argument("--checkpoint", type=Path, help="Durable per-upload completion evidence")
    args = parser.parse_args()
    try:
        if args.output and args.output.exists():
            raise ValueError("The evidence file already exists; choose a new --output path")
        result = preload(root, json.loads(args.targets.read_text(encoding="utf-8")), args.sites, dry_run=args.dry_run,
                         checkpoint_path=args.checkpoint)
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "files"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

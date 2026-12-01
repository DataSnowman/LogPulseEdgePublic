"""Canonical daily features for bounded, label-free operational device histories."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import math
from typing import Any

from .features import build_features, daily_statistics
from .parser import LINE_RE, LogParseError, parse_log_line


def parse_operational_line(raw_line: str, machine_id: str, site_id: str) -> dict[str, Any]:
    """Require synthetic codes and exact upload provenance before feature use."""
    parsed = parse_log_line(raw_line)
    header = LINE_RE.match(raw_line.rstrip("\r\n"))
    if any(parsed[field] != header[field] for field in ("timestamp", "severity", "source", "operation")):
        raise LogParseError("Key/value fields must not override the native event header")
    if parsed.get("machine_id") != machine_id or parsed.get("site_id") != site_id:
        raise LogParseError("Parsed identity differs from upload provenance")
    if parsed["severity"] not in {"DEBUG", "INFORMATION", "NOTICE", "WARNING", "ALERT", "CRITICAL"}:
        raise LogParseError("Unsupported severity")
    if not str(parsed.get("event_code") or "").startswith("SIM-"):
        raise LogParseError("Only synthetic SIM- event codes are supported")
    for field in (
        "kvp_requested", "kvp_measured", "mas", "exposure_time_ms", "bad_pixel_count",
        "baseline_bad_pixel_count", "panel_temperature_c", "transfer_latency_ms", "disk_latency_ms", "failed_columns",
    ):
        value = parsed.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            raise LogParseError(f"Invalid numeric metric: {field}")
    for field in ("bad_pixel_count", "baseline_bad_pixel_count", "failed_columns", "pid"):
        value = parsed.get(field)
        if value is not None:
            if value != int(value) or not 0 <= value <= 2_147_483_647:
                raise LogParseError(f"Invalid integer metric: {field}")
            parsed[field] = int(value)
    return parsed


def build_operational_snapshots(
    events: list[dict[str, Any]], history_start: date, as_of: date,
) -> list[dict[str, Any]]:
    """Build canonical snapshots without constructing or reading labels."""
    if as_of < history_start:
        raise ValueError("As-of date precedes the declared history start")
    cutoff = datetime.combine(as_of, time(23, 59, 59))
    eligible = sorted(
        (row for row in events if datetime.fromisoformat(str(row["timestamp"])) <= cutoff),
        key=lambda row: (str(row["timestamp"]), str(row.get("event_id") or ""), int(row.get("line_number") or 0)),
    )
    if not eligible:
        raise ValueError("No eligible events at the requested as-of time")
    identities = {(row["machine_id"], row["site_id"]) for row in eligible}
    if len(identities) != 1:
        raise ValueError("Feature history must have one consistent device/site identity")
    if datetime.fromisoformat(str(eligible[0]["timestamp"])).date() != history_start:
        raise ValueError("History must begin on its declared start; cumulative features would be understated")
    if datetime.fromisoformat(str(eligible[-1]["timestamp"])).date() != as_of:
        raise ValueError("No observed history on the as-of date; refusing healthy zero-activity extrapolation")
    machine_id, site_id = next(iter(identities))
    dates = [history_start + timedelta(days=index) for index in range((as_of - history_start).days + 1)]
    exams = {}
    maintenance = []
    for row in eligible:
        if row["operation"] in {"ExposureCompleted", "ExposureAborted"} and row.get("exam_id"):
            exams.setdefault(row["exam_id"], {"exam_timestamp": row["timestamp"]})
        if row["operation"] == "PreventiveMaintenanceCompleted":
            maintenance.append({"maintenance_type": "PLANNED_PREVENTIVE", "maintenance_timestamp": row["timestamp"]})
    daily = daily_statistics(machine_id, site_id, dates, eligible, list(exams.values()), maintenance)
    return build_features(machine_id, site_id, dates, daily)

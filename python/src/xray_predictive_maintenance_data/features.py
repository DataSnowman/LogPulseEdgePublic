"""Canonical label-free daily features extracted from the original pilot."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

IDENTIFIER_COLUMNS = ["machine_id", "site_id", "prediction_timestamp"]
FEATURE_COLUMNS = [
    "exposures_1d", "exposures_7d", "exposures_30d",
    "cumulative_exposure_count", "cumulative_tube_load_mas",
    "detector_warnings_7d", "detector_warning_trend_7d",
    "generator_warnings_7d", "tube_warnings_7d", "storage_warnings_7d",
    "dicom_failures_7d", "dicom_transfer_latency_mean_7d", "aborted_exposures_7d",
    "calibration_passes_30d", "calibration_failures_30d",
    "latest_bad_pixel_count", "bad_pixel_growth_7d", "bad_pixel_growth_30d",
    "detector_temperature_mean_7d", "kvp_absolute_error_mean_7d",
    "disk_latency_mean_7d", "repeat_rate_30d", "reject_rate_30d",
    "days_since_detector_calibration", "days_since_preventive_maintenance",
]
PARSED_COLUMNS = [
    "pid", "timestamp", "severity", "source", "operation", "event_id", "machine_id",
    "site_id", "component", "event_code", "message", "exam_id", "status",
    "kvp_requested", "kvp_measured", "mas", "exposure_time_ms", "bad_pixel_count",
    "baseline_bad_pixel_count", "panel_temperature_c", "transfer_latency_ms",
    "disk_latency_ms", "calibration_status", "failed_columns", "aborted",
    "source_file", "line_number", "raw_line",
]


def _base_stats() -> dict[str, Any]:
    return {
        "event_count": 0, "exposure_count": 0, "tube_load_mas": 0.0,
        "detector_warning_count": 0, "generator_warning_count": 0,
        "tube_warning_count": 0, "storage_warning_count": 0, "dicom_failure_count": 0,
        "transfer_latency_sum": 0.0, "transfer_latency_count": 0,
        "aborted_exposure_count": 0, "calibration_pass_count": 0,
        "calibration_failure_count": 0, "latest_bad_pixel_count": None,
        "detector_temperature_sum": 0.0, "detector_temperature_count": 0,
        "kvp_absolute_error_sum": 0.0, "kvp_absolute_error_count": 0,
        "disk_latency_sum": 0.0, "disk_latency_count": 0,
        "exam_count": 0, "repeat_count": 0, "reject_count": 0,
        "preventive_maintenance_count": 0,
    }


def _mean(total: float, count: int) -> float | None:
    return round(total / count, 4) if count else None


def _sum_window(days: list[dict[str, Any]], index: int, width: int, key: str) -> float:
    return sum(float(days[i][key] or 0) for i in range(max(0, index - width + 1), index + 1))


def _mean_window(days: list[dict[str, Any]], index: int, width: int, total_key: str, count_key: str) -> float | None:
    start = max(0, index - width + 1)
    total = sum(float(days[i][total_key] or 0) for i in range(start, index + 1))
    count = sum(int(days[i][count_key] or 0) for i in range(start, index + 1))
    return _mean(total, count)


def build_features(
    machine_id: str, site_id: str, dates: list[date], daily: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cumulative_exposures = 0
    cumulative_tube_load = 0.0
    last_bad_pixels: float | None = None
    last_calibration: date | None = None
    last_preventive: date | None = None
    for index, current in enumerate(dates):
        metric = daily[index]
        cumulative_exposures += int(metric["exposure_count"])
        cumulative_tube_load += float(metric["tube_load_mas"])
        if metric["latest_bad_pixel_count"] is not None:
            last_bad_pixels = float(metric["latest_bad_pixel_count"])
        if metric["calibration_pass_count"] or metric["calibration_failure_count"]:
            last_calibration = current
        if metric["preventive_maintenance_count"]:
            last_preventive = current

        def metric_at_or_before(target: date) -> float | None:
            for prior_index in range(index, -1, -1):
                if dates[prior_index] <= target and daily[prior_index]["latest_bad_pixel_count"] is not None:
                    return float(daily[prior_index]["latest_bad_pixel_count"])
            return None

        growth7_base = metric_at_or_before(current - timedelta(days=7))
        growth30_base = metric_at_or_before(current - timedelta(days=30))
        detector7 = _sum_window(daily, index, 7, "detector_warning_count")
        detector_prior7 = sum(
            float(daily[prior]["detector_warning_count"] or 0)
            for prior in range(max(0, index - 13), max(0, index - 6))
        )
        rows.append({
            "machine_id": machine_id, "site_id": site_id,
            "prediction_timestamp": datetime.combine(current, time.max).isoformat(sep=" ", timespec="seconds"),
            "exposures_1d": int(_sum_window(daily, index, 1, "exposure_count")),
            "exposures_7d": int(_sum_window(daily, index, 7, "exposure_count")),
            "exposures_30d": int(_sum_window(daily, index, 30, "exposure_count")),
            "cumulative_exposure_count": cumulative_exposures,
            "cumulative_tube_load_mas": round(cumulative_tube_load, 3),
            "detector_warnings_7d": int(detector7),
            "detector_warning_trend_7d": round(detector7 - detector_prior7, 3),
            "generator_warnings_7d": int(_sum_window(daily, index, 7, "generator_warning_count")),
            "tube_warnings_7d": int(_sum_window(daily, index, 7, "tube_warning_count")),
            "storage_warnings_7d": int(_sum_window(daily, index, 7, "storage_warning_count")),
            "dicom_failures_7d": int(_sum_window(daily, index, 7, "dicom_failure_count")),
            "dicom_transfer_latency_mean_7d": _mean_window(daily, index, 7, "transfer_latency_sum", "transfer_latency_count"),
            "aborted_exposures_7d": int(_sum_window(daily, index, 7, "aborted_exposure_count")),
            "calibration_passes_30d": int(_sum_window(daily, index, 30, "calibration_pass_count")),
            "calibration_failures_30d": int(_sum_window(daily, index, 30, "calibration_failure_count")),
            "latest_bad_pixel_count": last_bad_pixels,
            "bad_pixel_growth_7d": None if last_bad_pixels is None or growth7_base is None else last_bad_pixels - growth7_base,
            "bad_pixel_growth_30d": None if last_bad_pixels is None or growth30_base is None else last_bad_pixels - growth30_base,
            "detector_temperature_mean_7d": _mean_window(daily, index, 7, "detector_temperature_sum", "detector_temperature_count"),
            "kvp_absolute_error_mean_7d": _mean_window(daily, index, 7, "kvp_absolute_error_sum", "kvp_absolute_error_count"),
            "disk_latency_mean_7d": _mean_window(daily, index, 7, "disk_latency_sum", "disk_latency_count"),
            "repeat_rate_30d": round(_sum_window(daily, index, 30, "repeat_count") / max(1, _sum_window(daily, index, 30, "exam_count")), 5),
            "reject_rate_30d": round(_sum_window(daily, index, 30, "reject_count") / max(1, _sum_window(daily, index, 30, "exam_count")), 5),
            "days_since_detector_calibration": None if last_calibration is None else (current - last_calibration).days,
            "days_since_preventive_maintenance": None if last_preventive is None else (current - last_preventive).days,
        })
    return rows


def daily_statistics(
    machine_id: str, site_id: str, dates: list[date],
    parsed_events: list[dict[str, Any]], exams: list[dict[str, Any]],
    maintenance: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_day = {day: _base_stats() for day in dates}
    for row in parsed_events:
        current = datetime.fromisoformat(str(row["timestamp"])).date()
        if current not in by_day:
            continue
        stats = by_day[current]
        stats["event_count"] += 1
        severity = str(row.get("severity", ""))
        component = str(row.get("component", ""))
        operation = str(row.get("operation", ""))
        if severity in {"WARNING", "ALERT", "CRITICAL"}:
            target = {
                "FLAT_PANEL_DETECTOR": "detector_warning_count",
                "GENERATOR": "generator_warning_count",
                "X_RAY_TUBE": "tube_warning_count",
                "WORKSTATION_STORAGE": "storage_warning_count",
            }.get(component)
            if target:
                stats[target] += 1
        if operation == "ExposureCompleted":
            stats["exposure_count"] += 1
            stats["tube_load_mas"] += float(row.get("mas") or 0)
            stats["kvp_absolute_error_sum"] += abs(float(row.get("kvp_requested") or 0) - float(row.get("kvp_measured") or 0))
            stats["kvp_absolute_error_count"] += 1
        if operation == "ExposureAborted":
            stats["aborted_exposure_count"] += 1
        if operation in {"StoreCompleted", "StoreRetry"}:
            stats["transfer_latency_sum"] += float(row.get("transfer_latency_ms") or 0)
            stats["transfer_latency_count"] += 1
        if operation == "StoreRetry":
            stats["dicom_failure_count"] += 1
        if operation == "CorrectionMapVariance" and row.get("bad_pixel_count") is not None:
            stats["latest_bad_pixel_count"] = float(row["bad_pixel_count"])
            if row.get("panel_temperature_c") is not None:
                stats["detector_temperature_sum"] += float(row["panel_temperature_c"])
                stats["detector_temperature_count"] += 1
        if operation == "DiskLatencySample":
            stats["disk_latency_sum"] += float(row.get("disk_latency_ms") or 0)
            stats["disk_latency_count"] += 1
        if operation == "CalibrationPassed":
            stats["calibration_pass_count"] += 1
        elif operation == "PixelCalibrationFailed":
            stats["calibration_failure_count"] += 1
        if operation == "ExamRepeated":
            stats["repeat_count"] += 1
        if operation == "ExamRejected":
            stats["reject_count"] += 1
    for exam in exams:
        by_day[datetime.fromisoformat(exam["exam_timestamp"]).date()]["exam_count"] += 1
    for item in maintenance:
        if item["maintenance_type"] == "PLANNED_PREVENTIVE":
            current = datetime.fromisoformat(item["maintenance_timestamp"]).date()
            if current in by_day:
                by_day[current]["preventive_maintenance_count"] += 1
    result: list[dict[str, Any]] = []
    for current in dates:
        stats = by_day[current]
        result.append({
            "machine_id": machine_id, "site_id": site_id, "date": current.isoformat(),
            "event_count": stats["event_count"], "exposure_count": stats["exposure_count"],
            "tube_load_mas": round(stats["tube_load_mas"], 3),
            "detector_warning_count": stats["detector_warning_count"],
            "generator_warning_count": stats["generator_warning_count"],
            "tube_warning_count": stats["tube_warning_count"],
            "storage_warning_count": stats["storage_warning_count"],
            "dicom_failure_count": stats["dicom_failure_count"],
            "transfer_latency_mean_ms": _mean(stats["transfer_latency_sum"], stats["transfer_latency_count"]),
            "aborted_exposure_count": stats["aborted_exposure_count"],
            "calibration_pass_count": stats["calibration_pass_count"],
            "calibration_failure_count": stats["calibration_failure_count"],
            "latest_bad_pixel_count": stats["latest_bad_pixel_count"],
            "detector_temperature_mean_c": _mean(stats["detector_temperature_sum"], stats["detector_temperature_count"]),
            "kvp_absolute_error_mean": _mean(stats["kvp_absolute_error_sum"], stats["kvp_absolute_error_count"]),
            "disk_latency_mean_ms": _mean(stats["disk_latency_sum"], stats["disk_latency_count"]),
            "exam_count": stats["exam_count"], "repeat_count": stats["repeat_count"],
            "reject_count": stats["reject_count"],
            "preventive_maintenance_count": stats["preventive_maintenance_count"],
            "transfer_latency_sum": stats["transfer_latency_sum"],
            "transfer_latency_count": stats["transfer_latency_count"],
            "detector_temperature_sum": stats["detector_temperature_sum"],
            "detector_temperature_count": stats["detector_temperature_count"],
            "kvp_absolute_error_sum": stats["kvp_absolute_error_sum"],
            "kvp_absolute_error_count": stats["kvp_absolute_error_count"],
            "disk_latency_sum": stats["disk_latency_sum"],
            "disk_latency_count": stats["disk_latency_count"],
        })
    return result

"""Parser for the synthetic tab-delimited equipment event logs."""

from __future__ import annotations

import re
import shlex
from datetime import datetime
from typing import Any

LINE_RE = re.compile(
    r"^\s*(?P<pid>\d+)\s+(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})"
    r"\s+\[(?P<severity>[A-Z]+)\]\s+(?P<source>[^:\s]+)::(?P<operation>\S+)"
    r"(?:\s+(?P<fields>.*?))?\s*$"
)
NUMBER_RE = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)$")


class LogParseError(ValueError):
    """Raised when a raw event line does not match the supported grammar."""


def _typed_value(value: str) -> Any:
    if value.upper() in {"TRUE", "FALSE"}:
        return value.upper() == "TRUE"
    if NUMBER_RE.fullmatch(value):
        return float(value) if "." in value else int(value)
    return value


def parse_log_line(raw_line: str) -> dict[str, Any]:
    """Parse one native-looking log line while preserving unknown key/value fields."""
    match = LINE_RE.match(raw_line.rstrip("\r\n"))
    if not match:
        raise LogParseError("line does not match PID/timestamp/severity/source grammar")
    try:
        timestamp = datetime.strptime(match["timestamp"], "%Y-%m-%d %H:%M:%S.%f")
    except ValueError as exc:
        raise LogParseError(f"invalid timestamp: {match['timestamp']}") from exc

    parsed: dict[str, Any] = {
        "pid": int(match["pid"]),
        "timestamp": timestamp.isoformat(sep=" ", timespec="milliseconds"),
        "severity": match["severity"],
        "source": match["source"],
        "operation": match["operation"],
        "raw_line": raw_line.rstrip("\r\n"),
    }
    try:
        tokens = shlex.split(match["fields"] or "", posix=True)
    except ValueError as exc:
        raise LogParseError(f"invalid quoted field: {exc}") from exc
    for token in tokens:
        if "=" not in token:
            raise LogParseError(f"field is not key=value: {token}")
        key, value = token.split("=", 1)
        if not key:
            raise LogParseError("field name is empty")
        parsed[key] = _typed_value(value)
    return parsed

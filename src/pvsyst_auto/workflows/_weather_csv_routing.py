"""Conservative routing for staged weather CSV sources."""
from __future__ import annotations

import csv
import io
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._design_fact_lines import weather_header


_MAX_LINE = 65536
_PROBE_ROWS = 3
_IRRADIANCE_FIELDS = frozenset({"ghi", "ghi_wm2", "dhi", "dhi_wm2", "dni", "dni_wm2", "gpi", "globhor", "diffhor"})
_WEATHER_FIELDS = _IRRADIANCE_FIELDS | frozenset({"tamb", "t_amb", "tair", "tair_c", "windvel", "wind_ms", "rh", "pw", "linke", "aod"})
_NONWEATHER_FIELDS = frozenset({"amount", "energy", "energy_kwh", "invoice", "load", "load_kw", "load_kwh", "meter", "price", "schedule", "total"})


def _label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_")


def _delimiter(header: str) -> str | None:
    quoted = False
    separators = set()
    for char in header:
        if char == '"':
            quoted = not quoted
        elif not quoted and char in ",;":
            separators.add(char)
    return separators.pop() if not quoted and len(separators) == 1 else None


def _probe_rows(raw: bytes, header_line: int, header: str) -> tuple[tuple[str, ...], list[list[str]]] | None:
    delimiter = _delimiter(header)
    if delimiter is None:
        return None
    try:
        headers = next(csv.reader([header], delimiter=delimiter, strict=True))
    except csv.Error:
        return None
    labels = tuple(_label(cell) for cell in headers)
    rows = []
    stream = io.BytesIO(raw)
    for number in range(1, header_line + 65):
        line = stream.readline(_MAX_LINE + 1)
        if not line or len(line) > _MAX_LINE:
            break
        try:
            text = line.decode("utf-8-sig" if number == 1 else "utf-8").strip()
        except UnicodeError:
            return None
        if number <= header_line or not text or text.startswith("#"):
            continue
        try:
            cells = next(csv.reader([text], delimiter=delimiter, strict=True))
        except csv.Error:
            return None
        if len(cells) != len(headers):
            return None
        rows.append([cell.strip() for cell in cells])
        if len(rows) == _PROBE_ROWS:
            break
    return labels, rows


def _timestamp(row: list[str], labels: tuple[str, ...], hour_offset: int = 0) -> datetime | None:
    values = dict(zip(labels, row))
    for name in ("stamp_start", "timestamp", "datetime"):
        if value := values.get(name):
            text = value.strip().replace("/", "-").replace("Z", "+00:00")
            if not re.search(r"(?:T|\s)\d{1,2}:\d{2}", text):
                return None
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                return None
    if values.get("date") and values.get("time"):
        text = f"{values['date'].strip()} {values['time'].strip()}".replace("/", "-")
        if not re.search(r"\d{1,2}:\d{2}", text):
            return None
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    if not {"month", "day", "hour"} <= values.keys():
        return None
    try:
        year = int(values.get("year", "2000"))
        month = int(values["month"])
        day = int(values["day"])
        hour = int(values["hour"]) - hour_offset
        return datetime(year, month, day, hour)
    except (TypeError, ValueError):
        return None


def _is_hourly_weather(raw: bytes, header_line: int, header: str) -> bool:
    probed = _probe_rows(raw, header_line, header)
    if probed is None:
        return False
    labels, rows = probed
    label_set = set(labels)
    weather_fields = label_set & _WEATHER_FIELDS
    if label_set & _NONWEATHER_FIELDS or not weather_fields:
        return False
    if not label_set & _IRRADIANCE_FIELDS and len(weather_fields) < 2:
        return False
    weather_indexes = [index for index, label in enumerate(labels) if label in weather_fields]
    for row in rows:
        try:
            if any(not math.isfinite(float(row[index])) for index in weather_indexes):
                return False
        except (TypeError, ValueError):
            return False
    for hour_offset in (0, 1):
        timestamps = [_timestamp(row, labels, hour_offset) for row in rows]
        if len(timestamps) == _PROBE_ROWS and all(value is not None for value in timestamps):
            if len({stamp.tzinfo is None for stamp in timestamps}) != 1:
                return False
            if all(second - first == timedelta(hours=1) for first, second in zip(timestamps, timestamps[1:])):
                return True
    return False


def _safe_path(path: Path | None, workspace: Path) -> Path | None:
    if path is None:
        return None
    try:
        root = Path(workspace).resolve()
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        if candidate == root or root not in candidate.parents:
            return None
        return candidate
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def classify_csv_entry(entry: dict[str, Any], path: Path | None, raw: bytes, workspace: Path) -> dict[str, Any]:
    """Return an effective source entry without mutating the caller's entry."""
    effective_kind = entry.get("kind") or "design"
    classified = dict(entry)
    classified["kind"] = effective_kind
    if effective_kind != "design":
        return classified
    safe_path = _safe_path(path, workspace)
    if safe_path is None:
        return classified
    try:
        header_line, header = weather_header(raw)
    except (TypeError, UnicodeError, ValueError, csv.Error):
        return classified
    if _is_hourly_weather(raw, header_line, header):
        classified["kind"] = "weather"
    return classified

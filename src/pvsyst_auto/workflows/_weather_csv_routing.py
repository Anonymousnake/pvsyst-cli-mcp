"""Conservative routing for staged weather CSV sources."""
from __future__ import annotations

import csv
import io
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._design_fact_lines import STATION_MEASURES, weather_columns, weather_header, weather_label


_MAX_LINE = 65536
_PROBE_ROWS = 3
_IRRADIANCE_FIELDS = frozenset({"ghi", "ghi_wm2", "dhi", "dhi_wm2", "dni", "dni_wm2", "gpi", "globhor", "diffhor"})
_WEATHER_FIELDS = _IRRADIANCE_FIELDS | frozenset({"tamb", "t_amb", "tair", "tamb_c", "windvel", "wind_ms", "rh", "pw", "linke", "aod"})
_NONWEATHER_FIELDS = frozenset({"amount", "energy", "energy_kwh", "invoice", "load", "load_kw", "load_kwh", "meter", "price", "schedule", "total"})
_MEASURES = {"horizontal global w/m2": "GHI", "horizontal diffuse w/m2": "DHI",
             "ambient degc": "Tamb", "wind m/s": "WindVel"}


def needs_station_key(entry):
    """Read Meteo CSVs after their declared, digest-checked station documents."""
    return entry.get("kind", "design") in {"design", "weather"} and bool(
        re.fullmatch(r"Meteo[/\\][^/\\]+\.csv", entry.get("path") or "", re.I))


def _station_roles(labels, legend):
    if len(labels) != 6 or labels[0] != "interval_start" or labels[-1] != "station":
        return None
    legend = " ".join(legend.casefold().split()).replace("deg.c", "degc")
    if prefix := re.match(r"in order\s*:\s*", legend):
        fields = [part.strip() for part in legend[prefix.end():].partition(".")[0].split(",")]
    else:
        pairs = [part.partition("=") for part in legend.removesuffix(".").split(";")]
        if tuple(weather_label(name) for name, _, _ in pairs) != labels:
            return None
        fields = [value.strip() for _, _, value in pairs]
    if (len(fields) != 6 or fields[0] not in {"start of hour yyyy-mm-dd hh:mm", "interval start yyyy-mm-dd hh:mm"}
            or fields[-1] != "station id" or set(fields[1:-1]) != _MEASURES.keys()):
        return None
    roles = tuple(_MEASURES[field] for field in fields[1:-1])
    channels = labels[1:-1]
    if (not all(re.fullmatch(r"ch[0-9]+", name) for name in channels)
            and tuple(STATION_MEASURES.get(name) for name in channels) != roles):
        return None
    return roles


def _station_key(filename, documents):
    key = {}
    signature = None
    for source, block in documents:
        if source.format not in {"txt", "text"} or source.entry.get("kind") not in {"design", "weather", None}:
            continue
        lines = block.text.splitlines()
        for number, line in enumerate(lines, 1):
            path, _, header = line.partition("|")
            if path.strip().replace("\\", "/").casefold() != f"meteo/{filename}".casefold() or not header.strip():
                continue
            first = re.split("[,;]", header, maxsplit=1)[0].strip().strip('"')
            if weather_label(first) != "interval_start" and not re.search(r"\bch\s*[0-9]+\b", header, re.I):
                continue
            delimiter, _, labels = weather_columns(header.strip())
            roles = _station_roles(labels, lines[number] if number < len(lines) else "")
            if not roles:
                raise ValueError(f"Invalid ordered weather roles or units in {source.entry['id']}, line {number + 1}")
            if signature and signature != (delimiter, labels, roles):
                raise ValueError("Conflicting recorder channel mappings")
            signature = delimiter, labels, roles
            key = {"header": header.strip(), "roles": roles,
                   "station_key": {"source_id": source.entry["id"], "line": number}}
    return key


def _probe_rows(raw: bytes, header_line: int, delimiter: str, width: int) -> list[list[str]] | None:
    rows = []
    stream = io.BytesIO(raw)
    for _ in range(header_line):
        stream.readline(_MAX_LINE + 1)
    for _ in range(64):
        line = stream.readline(_MAX_LINE + 1)
        if not line or len(line) > _MAX_LINE:
            break
        try:
            text = line.decode("utf-8").strip()
        except UnicodeError:
            return None
        if not text or text.startswith("#"):
            continue
        try:
            cells = next(csv.reader([text], delimiter=delimiter, strict=True))
        except csv.Error:
            return None
        if len(cells) != width:
            return None
        rows.append([cell.strip() for cell in cells])
        if len(rows) == _PROBE_ROWS:
            return rows
    return None


def _timestamp(row: list[str], labels: tuple[str, ...], hour_offset: int = 0) -> datetime | None:
    values = dict(zip(labels, row))
    value = values.get("interval_start") or values.get("timestamp") or values.get("datetime")
    try:
        if value:
            text = value.replace("/", "-").replace("Z", "+00:00")
            if not re.search(r"(?:T|\s)\d{1,2}:\d{2}", text):
                return None
            return datetime.fromisoformat(text)
        if values.get("date") and values.get("time"):
            text = f"{values['date']} {values['time']}".replace("/", "-")
            return datetime.fromisoformat(text) if re.search(r"\d{1,2}:\d{2}", text) else None
        if not {"month", "day", "hour"} <= values.keys():
            return None
        year = int(values.get("year", "2000"))
        month = int(values["month"])
        day = int(values["day"])
        hour = int(values["hour"]) - hour_offset
        return datetime(year, month, day, hour)
    except ValueError:
        return None


def _is_hourly_weather(labels, rows, *, station) -> bool:
    if not rows:
        return False
    label_set = set(labels)
    weather_fields = set(labels[1:-1]) if station else label_set & _WEATHER_FIELDS
    normalized = {re.sub(r"[^a-z0-9]+", "_", name).strip("_") for name in labels}
    if len(normalized) != len(labels) or normalized & _NONWEATHER_FIELDS:
        return False
    if not label_set & _IRRADIANCE_FIELDS and len(weather_fields) < 2:
        return False
    weather_indexes = [index for index, label in enumerate(labels) if label in weather_fields]
    for row in rows:
        try:
            if any(not math.isfinite(float(row[index])) for index in weather_indexes):
                return False
        except ValueError:
            return False
    for hour_offset in (0, 1):
        timestamps = [_timestamp(row, labels, hour_offset) for row in rows]
        if all(value is not None for value in timestamps):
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
        return candidate if root in candidate.parents else None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def weather_csv_info(path, raw, documents, *, probe=False):
    return _csv_info(raw, _station_key(path.name, documents), probe=probe)


def _csv_info(raw, key, *, probe):
    number, header = weather_header(raw, recorder_header=key.get("header"))
    info = {"header": header[:1000], "header_line": number}
    if probe or key:
        delimiter, cells, labels = weather_columns(header)
        rows = _probe_rows(raw, number, delimiter, len(labels))
        if not _is_hourly_weather(labels, rows, station=bool(key)):
            raise ValueError("Expected hourly timestamps and finite weather measurements")
    if key:
        info.update(channel_mapping=dict(zip(key["roles"], cells[1:-1])), station_key=key["station_key"])
    return info


def classify_csv_entry(entry: dict[str, Any], path: Path | None, raw: bytes, workspace: Path, *, documents=()) -> dict[str, Any]:
    """Return an effective source entry without mutating the caller's entry."""
    classified = {**entry, "kind": entry.get("kind") or "design"}
    if classified["kind"] != "design" or (candidate := _safe_path(path, workspace)) is None:
        return classified
    key = _station_key(candidate.name, documents) if candidate.parent == Path(workspace).resolve() / "Meteo" else {}
    try:
        _csv_info(raw, key, probe=True)
    except (TypeError, ValueError, csv.Error):
        if key:
            raise
        return classified
    classified["kind"] = "weather"
    return classified

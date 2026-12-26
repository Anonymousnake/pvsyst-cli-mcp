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
_MEASURES = {"horizontal global w/m2": "GHI", "horizontal diffuse w/m2": "DHI",
             "ambient degc": "Tamb", "wind m/s": "WindVel"}


def needs_station_key(entry):
    """Read Meteo CSVs after their declared, digest-checked station documents."""
    return entry.get("kind", "design") in {"design", "weather"} and bool(
        re.fullmatch(r"Meteo[/\\][^/\\]+\.csv", entry.get("path") or "", re.I))


def _station_key(filename, documents):
    key = {}
    for source, block in documents:
        if source.format not in {"txt", "text"} or source.entry.get("kind") not in {"design", "weather", None}:
            continue
        lines = block.text.splitlines()
        for number, line in enumerate(lines, 1):
            path, _, header = line.partition("|")
            if path.strip().casefold() != f"meteo/{filename}".casefold() or not header.strip().startswith("interval_start,"):
                continue
            header = header.strip()
            if not re.fullmatch(r"interval_start,(?:CH[0-9]+,){4}station", header, re.I):
                continue
            legend = lines[number].strip().casefold() if number < len(lines) else ""
            fields = [part.strip() for part in legend.partition(".")[0].split(",")]
            if (fields[0] != "in order: start of hour yyyy-mm-dd hh:mm" or fields[-1] != "station id"
                    or len(fields) != 6 or set(fields[1:-1]) != _MEASURES.keys()):
                raise ValueError(f"Invalid ordered weather roles or units in {source.entry['id']}, line {number + 1}")
            mapping = {_MEASURES[role]: channel for role, channel in zip(fields[1:-1], header.split(",")[1:-1])}
            if key and key["channel_mapping"] != mapping:
                raise ValueError("Conflicting recorder channel mappings")
            key = {"header": header, "channel_mapping": mapping, "station_key": {"source_id": source.entry["id"], "line": number}}
    return key


def _label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_")


def _delimiter(header: str) -> str | None:
    parts = header.split('"')
    separators = set(''.join(parts[::2])) & {',', ';'}
    return separators.pop() if len(parts) % 2 and len(separators) == 1 else None


def _probe_rows(raw: bytes, header_line: int, header: str) -> tuple[tuple[str, ...], list[list[str]]] | None:
    delimiter = _delimiter(header)
    if delimiter is None:
        return None
    headers = next(csv.reader([header], delimiter=delimiter, strict=True))
    labels = tuple(_label(cell) for cell in headers)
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
        if len(cells) != len(headers):
            return None
        rows.append([cell.strip() for cell in cells])
        if len(rows) == _PROBE_ROWS:
            return labels, rows
    return None


def _timestamp(row: list[str], labels: tuple[str, ...], hour_offset: int = 0) -> datetime | None:
    values = dict(zip(labels, row))
    value = values.get("interval_start") or values.get("stamp_start") or values.get("timestamp") or values.get("datetime")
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


def _is_hourly_weather(raw: bytes, header_line: int, header: str, channels) -> bool:
    probed = _probe_rows(raw, header_line, header)
    if probed is None:
        return False
    labels, rows = probed
    label_set = set(labels)
    weather_fields = {channel.casefold() for channel in channels} if channels else label_set & _WEATHER_FIELDS
    if len(labels) != len(label_set) or label_set & _NONWEATHER_FIELDS:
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
    key = _station_key(path.name, documents)
    number, header = weather_header(raw, recorder_header=key.get("header"))
    if key and key["header"] != header:
        raise ValueError("Recorder header differs from the station key")
    channels = key.get("channel_mapping", {}).values()
    if (probe or key) and not _is_hourly_weather(raw, number, header, channels):
        raise ValueError("Expected hourly timestamps and finite weather measurements")
    return {**key, "header": header[:1000], "header_line": number}


def classify_csv_entry(entry: dict[str, Any], path: Path | None, raw: bytes, workspace: Path, *, documents=()) -> dict[str, Any]:
    """Return an effective source entry without mutating the caller's entry."""
    classified = {**entry, "kind": entry.get("kind") or "design"}
    if classified["kind"] != "design" or _safe_path(path, workspace) is None:
        return classified
    try:
        weather_csv_info(Path(path), raw, documents, probe=True)
    except (TypeError, ValueError, csv.Error):
        return classified
    classified["kind"] = "weather"
    return classified

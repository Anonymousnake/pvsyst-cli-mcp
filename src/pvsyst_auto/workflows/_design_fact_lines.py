"""Bounded line-level checks for document and weather intake."""
from __future__ import annotations

import csv
import io
import re


_ASSIGNMENT = re.compile(
    r"(?P<primary>[^()（）]{1,128}?)\s*(?:(?P<ascii>\()|（)\s*(?P<label>[^()（）:=：]{1,110})\s*[:=：]\s*"
    r"(?P<repeat>[^()（）]{1,128})(?(ascii)\)|）)"
)
_CONDITION = re.compile(r"\b(?:NOCT|NMOT|STC|PTC)\b", re.I)


def repeated_assignment(value: str):
    return _ASSIGNMENT.fullmatch(value)


def pipe_letterhead(lines, known_labels):
    """Only skip a leading run of unframed, prose-like, ragged document metadata."""
    widths = set()
    metadata = False
    end = 0
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line and not end:
            continue
        if line.count("|") < (1 if end else 2) or line.startswith("|") or line.endswith("|"):
            break
        cells = [part.strip().casefold() for part in line.split("|")]
        prose = metadata and len(cells[-1].split()) >= 5 and cells[-1].endswith(".")
        if any(not part or re.fullmatch(r":?-{2,}:?", part) or part in known_labels for part in cells):
            return 0
        if any(re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", part) and not (prose and re.fullmatch(r"(?:19|20)\d\d", part))
               for part in cells):
            return 0
        if set(cells) & {"model", "parameter", "field", "型号", "参数", "item", "equipment", "group", "condition",
                         "section", "string", "inverter", "mppt", "manufacturer", "value", "unit", "type", "grade"}:
            return 0
        caption = end and metadata and cells[0] in {"order", "survey", "notes", "issue", "revision"}
        if not caption and not any(re.search(r"[a-z]\w*\s+[a-z0-9]", part) for part in cells):
            return 0
        if not end and re.fullmatch(r"[a-z][a-z0-9-]*\d[a-z0-9-]*", cells[0]):
            metadata = all(re.search(r"[a-z]", part) for part in cells[1:])
        metadata |= bool(re.search(r"\b(?:project controls|purchase order|survey notes|issue|revision|release \d+|"
                                   r"latitude|longitude|estimate|elevation|\d{1,2} [a-z]{3,9} \d{4})\b", line, re.I))
        widths.add(len(cells))
        end = number
    return end if metadata and len(widths) > 1 else 0


def labelled_parts(line, known_label):
    """Split only at a sentence boundary followed by another explicit field."""
    start = 0
    for boundary in re.finditer(r"[.;,]\s+(?=([^:=：;,]{1,110})[:=：]\s*\S)", line):
        if known_label(boundary[1]):
            yield line[start:boundary.start()]
            start = boundary.end()
    yield line[start:].removesuffix(".")


def inverter_readings(label, field, value):
    """Keep rating qualifiers local to their field and require the entire clause to match."""
    if field == "inverter.nominal_ac_kw" and value.casefold().endswith(" per inverter"):
        return [(field, value[:-len(" per inverter")])]
    if field == "inverter.max_ac_kw":
        match = re.fullmatch(r"(.+?) continuous(?:, no overload)?(?:\. Unity power factor)?", value, re.I)
        if match:
            return [(field, match[1])]
    if label == "mppt voltage range":
        match = re.fullmatch(r"(\d+(?:\.\d+)?) to (\d+(?:\.\d+)?) (k?V)", value, re.I)
        if match:
            return [("inverter.mppt_min_v", match[1] + match[3]), ("inverter.mppt_max_v", match[2] + match[3])]
    if label == "output":
        match = re.fullmatch(r"(\d+(?:\.\d+)? V) line-line, three phase, (\d+(?:\.\d+)? Hz)"
                             r"(?:\. Transformerless)?(?:\. Grid matched at LV bus)?", value, re.I)
        if match:
            return [("inverter.ac_voltage_v", match[1]), ("inverter.frequency_hz", match[2])]
    if field == "inverter.mppt_count":
        match = re.fullmatch(r"(\d+)\. (one|two|three|four|\d+) direct string inputs? per MPPT in parallel, "
                             r"one string per terminal", value, re.I)
        if match:
            count = {"one": "1", "two": "2", "three": "3", "four": "4"}.get(match[2].casefold(), match[2])
            return [(field, match[1]), ("inverter.ports_per_mppt", count)]


def check_pdf_matrix(header, rows):
    models = header[1:]
    if any(_CONDITION.search(model) or not any(char.isalnum() for char in model)
           or model.casefold() in {"unit", "units", "value", "单位"} for model in models):
        raise ValueError("No unique equipment model columns")
    for number, cells in rows[1:]:
        if any(_CONDITION.search(cell) for cell in cells[1:]):
            raise ValueError(f"Ambiguous model/STC alignment at line {number}")


STATION_MEASURES = {"ghi_wm2": "GHI", "dhi_wm2": "DHI", "tamb_c": "Tamb", "wind_ms": "WindVel"}
_WEATHER_ALIASES = {"record_time": "interval_start", "stamp_start": "interval_start",
                    "station_id": "station", "tair_c": "tamb_c"}
_WEATHER_ROLES = {**STATION_MEASURES, "ghi": "GHI", "globhor": "GHI", "dhi": "DHI", "diffhor": "DHI",
                  "tamb": "Tamb", "tair": "Tamb", "t_amb": "Tamb", "windvel": "WindVel"}


def weather_label(value: str) -> str:
    label = value.strip().casefold()
    if channel := re.fullmatch(r"ch\s+([0-9]+)", label):
        return "ch" + channel[1]
    label = re.sub(r"\s+", "_", label)
    return _WEATHER_ALIASES.get(label, label)


def weather_columns(text: str):
    parts = text.split('"')
    separators = set(''.join(parts[::2])) & {',', ';'}
    if len(parts) % 2 == 0 or len(separators) != 1 or "\x00" in text:
        raise ValueError("Expected an unambiguous comma- or semicolon-separated weather CSV header")
    delimiter = separators.pop()
    cell = r'(?:"(?:[^"]|"")*"|[^",;]*)'
    if not re.fullmatch(rf'{cell}(?:{delimiter}{cell})+', text):
        raise ValueError("Weather CSV header contains malformed quoting or mixed separators")
    cells = next(csv.reader([text], delimiter=delimiter, strict=True))
    labels = tuple(map(weather_label, cells))
    if not 2 <= len(cells) <= 128 or "" in labels or len(set(labels)) != len(cells):
        raise ValueError("Weather CSV needs 2–128 distinct nonblank headers")
    roles = [_WEATHER_ROLES[name] for name in labels if name in _WEATHER_ROLES]
    if len(roles) != len(set(roles)):
        raise ValueError("Weather CSV has duplicate measurement roles")
    return delimiter, cells, labels


def weather_header(raw: bytes, *, recorder_header=None) -> tuple[int, str]:
    stream = io.BytesIO(raw)
    for number in range(1, 201):
        line = stream.readline(65537)
        if not line or stream.tell() > 65536:
            break
        text = line.decode("utf-8-sig" if number == 1 else "utf-8").strip()
        if not text or text.startswith("#"):
            continue
        delimiter, _, ordered = weather_columns(text)
        labels = set(ordered)
        if recorder_header is not None:
            separator, _, declared = weather_columns(recorder_header)
            if (delimiter, ordered) != (separator, declared):
                raise ValueError("Recorder header differs from the station key")
        if "interval_start" in labels and any(re.fullmatch(r"ch[0-9]+", name) for name in labels):
            if recorder_header is None:
                raise ValueError("Recorder channels need a matching station key with ordered columns and units")
            return number, text
        if "interval_start" in labels and STATION_MEASURES.keys() <= labels:
            return number, text
        if not ({"month", "day", "hour"} <= labels or labels & {"timestamp", "interval_start", "date", "datetime", "time"}):
            raise ValueError("Weather CSV header needs Month, Day and Hour or a timestamp column")
        if not labels & {"ghi", "dhi", "dni", "gpi", "tamb", "globhor", "diffhor"}:
            raise ValueError("Weather CSV header needs a weather column such as GHI or Tamb")
        return number, text
    raise ValueError("No weather CSV header within 200 lines and 64 KiB after BOM, blanks and # comments")

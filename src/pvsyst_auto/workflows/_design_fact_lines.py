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
        if any(not part or re.fullmatch(r":?-{2,}:?", part) or part in known_labels for part in cells):
            return 0
        if set(cells) & {"model", "parameter", "field", "型号", "参数", "item", "equipment", "group", "condition",
                         "section", "string", "inverter", "mppt", "manufacturer", "value", "unit", "type", "grade"}:
            return 0
        if not any(re.search(r"[a-z]\w*\s+[a-z0-9]", part) for part in cells):
            return 0
        metadata |= bool(re.search(r"\b(?:project controls|issue|revision|release \d+|latitude|longitude|estimate|elevation|"
                                   r"\d{1,2} [a-z]{3,9} \d{4})\b", line, re.I))
        widths.add(len(cells))
        end = number
    return end if metadata and len(widths) > 1 else 0


def check_pdf_matrix(header, rows):
    models = header[1:]
    if any(_CONDITION.search(model) or not any(char.isalnum() for char in model)
           or model.casefold() in {"unit", "units", "value", "单位"} for model in models):
        raise ValueError("No unique equipment model columns")
    for number, cells in rows[1:]:
        if any(_CONDITION.search(cell) for cell in cells[1:]):
            raise ValueError(f"Ambiguous model/STC alignment at line {number}")


def weather_header(raw: bytes) -> tuple[int, str]:
    stream = io.BytesIO(raw)
    for number in range(1, 201):
        line = stream.readline(65537)
        if not line or stream.tell() > 65536:
            break
        text = line.decode("utf-8-sig" if number == 1 else "utf-8").strip()
        if not text or text.startswith("#"):
            continue
        quoted = False
        separators = set()
        for char in text:
            if char == '"':
                quoted = not quoted
            elif not quoted and char in ",;":
                separators.add(char)
        if quoted or len(separators) != 1 or "\x00" in text:
            raise ValueError("Expected an unambiguous comma- or semicolon-separated weather CSV header")
        delimiter = separators.pop()
        cell = r'(?:"(?:[^"]|"")*"|[^",;]*)'
        if not re.fullmatch(rf'{cell}(?:{delimiter}{cell})+', text):
            raise ValueError("Weather CSV header contains malformed quoting or mixed separators")
        cells = next(csv.reader([text], delimiter=delimiter, strict=True))
        labels = {cell.strip().casefold() for cell in cells}
        if not 2 <= len(cells) <= 128 or "" in labels or len(labels) != len(cells):
            raise ValueError("Weather CSV needs 2–128 distinct nonblank headers")
        if {"stamp_start", "ghi_wm2", "dhi_wm2", "tair_c", "wind_ms"} <= labels:
            return number, text
        if not ({"month", "day", "hour"} <= labels or labels & {"timestamp", "date", "datetime", "time"}):
            raise ValueError("Weather CSV header needs Month, Day and Hour or a timestamp column")
        if not labels & {"ghi", "dhi", "dni", "gpi", "tamb", "globhor", "diffhor"}:
            raise ValueError("Weather CSV header needs a weather column such as GHI or Tamb")
        return number, text
    raise ValueError("No weather CSV header within 200 lines and 64 KiB after BOM, blanks and # comments")

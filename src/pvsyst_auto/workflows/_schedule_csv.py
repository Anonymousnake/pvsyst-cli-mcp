"""Strict delimiter detection and row-positioned CSV parsing for design schedules."""
from __future__ import annotations

import csv
import io


def detect_delimiter(text: str) -> str:
    """Choose comma or semicolon from the first nonblank CSV record."""
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    candidates: list[tuple[int, str]] = []
    for delimiter in (",", ";"):
        try:
            cells = next(csv.reader([first_line], delimiter=delimiter, strict=True))
        except csv.Error:
            continue
        if len(cells) > 1:
            candidates.append((len(cells), delimiter))
    if not candidates:
        raise ValueError("Expected a comma- or semicolon-separated CSV header")
    return max(candidates, key=lambda candidate: (candidate[0], candidate[1] == ","))[1]


def read_csv_rows(text: str, *, delimiter: str | None = None, label: str = "CSV") -> tuple[str, list[tuple[int, list[str]]]]:
    """Parse a CSV strictly and require every nonblank row to match its header width."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{label} is empty")
    separator = delimiter or detect_delimiter(text)
    if separator not in {",", ";"}:
        raise ValueError(f"{label} delimiter must be comma or semicolon")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True)
    rows: list[tuple[int, list[str]]] = []
    for row in reader:
        if any(cell.strip() for cell in row):
            rows.append((reader.line_num, [cell.strip() for cell in row]))
    if not rows:
        raise ValueError(f"{label} is empty")
    width = len(rows[0][1])
    if width < 2:
        raise ValueError(f"{label} must have at least 2 columns")
    for line_number, row in rows[1:]:
        if len(row) != width:
            raise ValueError(f"{label} width mismatch: row {line_number} has {len(row)} fields; expected {width}")
    return separator, rows


def read_schedule_csv(text: str) -> tuple[str, list[tuple[int, list[str]]]]:
    """Read a design schedule while retaining source line positions."""
    return read_csv_rows(text, label="Schedule CSV")

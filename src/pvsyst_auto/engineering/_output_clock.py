"""Read native EOutInv cells without discarding their printed representation."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import hashlib
import math
import os
from pathlib import Path
import re

from pvsyst_auto.native.csv_reader import _result_timestamp
from pvsyst_auto.results import SUPPORTED_ANNUAL_STEPS


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_SHORT_DATE = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}")
_LONG_DATE = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{4} [0-9]{2}:[0-9]{2}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
MAX_CELL_CHARS = 500


class OutputIssue(ValueError):
    """An audit diagnostic that contains no paths or untrusted file content."""


def _timestamp(text):
    text = text.strip()
    try:
        if _SHORT_DATE.fullmatch(text):
            return _result_timestamp(text)
        if _LONG_DATE.fullmatch(text):
            return datetime(int(text[6:10]), int(text[3:5]), int(text[:2]), int(text[11:13]), int(text[14:]))
    except ValueError:
        pass
    raise OutputIssue("Invalid native interval timestamp or simulation date.")


def _period(line, year):
    match = re.match(r'^\s*(?:"simulation:"|simulation:)\s*([;,])', line, re.I)
    if not match:
        raise OutputIssue("Malformed native simulation interval declaration.")
    fields = [part.strip().lower() for part in next(csv.reader([line.lstrip()], delimiter=match[1], strict=True))]
    while fields and not fields[-1]:
        fields.pop()
    if len(fields) not in (2, 4):
        raise OutputIssue("Provide a complete native simulation interval declaration.")
    if len(fields) == 4:
        if (not fields[2].startswith("from ") or not fields[3].startswith("to ")
                or _timestamp(fields[2][5:] + " 00:00") != datetime(year, 1, 1)
                or _timestamp(fields[3][3:] + " 00:00") != datetime(year, 12, 31)):
            raise OutputIssue("The simulation date range must match the entire requested year.")
    if fields[1] == "hourly values":
        return 60
    minutes = re.fullmatch(r"([0-9]{1,2})\s*min(?:ute)?s?\.?\s+values", fields[1])
    if not minutes or int(minutes[1]) not in SUPPORTED_ANNUAL_STEPS:
        raise OutputIssue("Use hourly or supported sub-hourly values, not period totals.")
    return int(minutes[1])


def _header(lines, year):
    declared = None
    for _, line in lines:
        if re.match(r'^\s*"?simulation\s*:', line, re.I):
            if declared is not None:
                raise OutputIssue("Conflicting or duplicate native simulation declarations.")
            declared = _period(line, year)
        match = re.match(r'^\s*"?date"?\s*([;,])', line, re.I)
        if not match:
            continue
        delimiter = match[1]
        _, unit_line = next(lines, (None, ""))
        names, units = ([cell.strip() for cell in row] for row in
                        csv.reader((line, unit_line), delimiter=delimiter, strict=True))
        if (not names or not all(names) or any('"' in cell for cell in names + units)
                or names[0].casefold() != "date" or len(set(map(str.casefold, names))) != len(names)
                or len(names) != len(units) or units[0]):
            raise OutputIssue("Require unique native column names and one aligned units row.")
        if "EOutInv" not in names:
            raise OutputIssue("Export plant EOutInv; array power and grid export are not inverter output.")
        index = names.index("EOutInv")
        return delimiter, len(names), index, units[index], declared
    raise OutputIssue("Missing native date and EOutInv header.")


def _lines(stream, checksum):
    for number, raw in enumerate(stream, 1):
        checksum.update(raw)
        if number == 1:
            raw = raw.removeprefix(b"\xef\xbb\xbf")
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            line = raw.decode("cp1252")
        line = line.removesuffix("\n").removesuffix("\r")
        if _CONTROL.search(line):
            raise OutputIssue(f"Unexpected control character on line {number}.")
        yield number, line


def _output_value(row, width, index):
    """A bad numeric row has no trustworthy output but need not end a sound clock."""
    if len(row) != width:
        return None
    for position in range(1, width):
        token = row[position].strip()
        if not token and position != index:
            continue
        if len(token) > MAX_CELL_CHARS or not _NUMBER.fullmatch(token):
            return None
        if position != index and not math.isfinite(float(token)):
            return None
    return row[index]


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def output_cells(csv_path, year, provenance):
    """Yield line number and original fields after establishing a supported interval."""
    if type(year) is not int or not 1 <= year < 9999:
        raise OutputIssue("Bind the native output to an explicit calendar year.")
    first = datetime(year, 1, 1)
    end = datetime(year + 1, 1, 1)
    expected = first
    interval = None
    pending = None
    checksum = hashlib.sha256()
    path = Path(csv_path)
    with path.open("rb") as stream:
        before = _identity(os.fstat(stream.fileno()))
        lines = _lines(stream, checksum)
        delimiter, width, index, unit, declared = _header(lines, year)
        provenance.update(unit=unit, column_number=index + 1, declared_step_minutes=declared)
        for number, line in lines:
            if not line.strip():
                continue
            row = next(csv.reader([line], delimiter=delimiter, strict=True)) if '"' in line else line.split(delimiter)
            stamp = _timestamp(row[0])
            if pending is not None:
                minutes = (stamp - first) // timedelta(minutes=1)
                if minutes not in SUPPORTED_ANNUAL_STEPS or (declared is not None and declared != minutes):
                    raise OutputIssue("The observed time step is unsupported or contradicts the simulation interval.")
                interval = timedelta(minutes=minutes)
                provenance["step_minutes"] = minutes
                expected += interval
                yield pending
                pending = None
            if stamp != expected or stamp >= end:
                raise OutputIssue(f"Expected a continuous calendar year from Jan 1 midnight; clock mismatch on line {number}.")
            cell = (number, row[0], _output_value(row, width, index))
            if interval is None:
                provenance["first"] = row[0]
                pending = cell
            else:
                yield cell
                expected += interval
        if before != _identity(os.fstat(stream.fileno())) or before != _identity(path.stat()):
            raise OutputIssue("The native CSV changed during the audit; rerun against a stable export.")
        provenance["source_sha256"] = checksum.hexdigest()
    if interval is None or expected != end:
        raise OutputIssue("Require every interval through the end of the bound calendar year.")
    provenance.update(last=row[0], clock_complete=True)

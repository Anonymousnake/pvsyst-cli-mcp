"""Streaming native SFI rows, timestamps, units and cached columns."""
from __future__ import annotations
import csv
import os
import re
from pathlib import Path
from typing import Iterator

def _csv_encoding(path: str | os.PathLike) -> str:
    """Detect UTF-8 BOM, strict UTF-8, or legacy PVsyst CP1252 CSV encoding."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1252"

def result_units(path: str | os.PathLike, *, strict: bool = False) -> dict[str, str]:
    """Read variable units from the row following a date header."""
    with open(path, "r", encoding=_csv_encoding(path), errors="replace", newline="") as stream:
        for line in stream:
            if re.match(r"^\s*date[;,]", line, re.IGNORECASE):
                separator = line.lstrip()[4]
                headers = [h.strip() for h in next(csv.reader([line], delimiter=separator))]
                units = [u.strip() for u in next(csv.reader([next(stream, "")], delimiter=separator), [])]
                if strict and (len(units) != len(headers) or (units and units[0])):
                    raise ValueError("Comparison requires a complete units row after the SFI header")
                return dict(zip(headers[1:], units[1:]))
    raise ValueError("Missing SFI result header")


from ._csv_cache import (
    ColumnarResultTable,
    _SFI_TIMESTAMP,
    _iter_result_cells_stream,
    _result_number,
    _result_timestamp,
    _rows_from_cells,
    cached_iter_result_csv,
    get_cached_result_table,
)


def _iter_result_cells(path, *, strict=False):
    """Validate every timestamp and row shape before projecting numeric cells."""
    with open(path, "r", encoding=_csv_encoding(path), errors="replace", newline="") as stream:
        yield from _iter_result_cells_stream(stream, strict=strict)


def iter_result_csv(
    path: str | os.PathLike, *, strict: bool = False, strict_numeric: bool | None = None,
) -> Iterator[tuple[list[str], list]]:
    """Yield complete numeric SFI rows without loading the full file."""
    eff_strict_num = strict if strict_numeric is None else strict_numeric
    return cached_iter_result_csv(
        path,
        strict=strict,
        strict_numeric=eff_strict_num,
        stream_from_text=lambda s: _rows_from_cells(_iter_result_cells_stream(s, strict=strict), strict=eff_strict_num),
        stream_from_path=lambda: _rows_from_cells(_iter_result_cells(path, strict=strict), strict=eff_strict_num),
    )


def _validate_result_columns(headers: list[str], columns) -> None:
    if len(set(headers)) != len(headers):
        raise ValueError("Duplicate column names in SFI result header")
    if not columns or any(name not in headers[1:] for name in columns):
        raise ValueError(f"Choose columns from {headers[1:]}")

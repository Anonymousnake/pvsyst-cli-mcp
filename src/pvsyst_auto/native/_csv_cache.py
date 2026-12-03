"""Content-addressed bounded cache and row parsers for PVsyst SFI result CSVs."""
from __future__ import annotations

from collections import OrderedDict
import csv
from datetime import datetime
import hashlib
import io
import math
import os
import re
import threading
from typing import Callable, Iterator

_SFI_TIMESTAMP = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}")
_MAX_CACHE_BYTES = 8 * 1024 * 1024
_MAX_CACHE_ENTRIES = 24
_MAX_ENTRY_CELLS = 500_000
_MAX_CACHE_CELLS = 1_500_000
_LOCK = threading.Lock()
# value = (headers_tuple, rows_tuple, cell_count)
_CACHE: OrderedDict[tuple[bytes, bool, bool], tuple[tuple[str, ...], tuple[tuple, ...], int]] = OrderedDict()
_TOTAL_CELLS = 0


def decode_csv_bytes(raw: bytes) -> str:
    """Decode bounded CSV bytes using UTF-8 BOM, strict UTF-8, or legacy CP1252."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _result_timestamp(value, _match=_SFI_TIMESTAMP.fullmatch):
    if _match(value):
        yy = int(value[6:8])
        return datetime(
            (1900 if yy >= 69 else 2000) + yy,
            int(value[3:5]),
            int(value[:2]),
            int(value[9:11]),
            int(value[12:14]),
        )
    return datetime.strptime(value, "%d/%m/%y %H:%M")


def _iter_result_cells_stream(stream, *, strict=False):
    for line in stream:
        if re.match(r"^\s*date[;,]", line, re.IGNORECASE):
            separator = line.lstrip()[4]
            headers = [h.strip() for h in next(csv.reader([line], delimiter=separator))]
            next(stream, None)
            break
    else:
        raise ValueError("Missing SFI result header (date; or date,)")
    n_headers = len(headers)
    if n_headers < 2:
        raise ValueError("SFI result has no numeric columns")
    seen = False
    for parts in csv.reader(stream, delimiter=separator):
        if not parts:
            continue
        first = parts[0].strip()
        if not first and not any(part.strip() for part in parts):
            continue
        try:
            stamp = _result_timestamp(first)
        except ValueError:
            if strict:
                raise ValueError("Invalid timestamp or unexpected row after SFI header") from None
            continue
        if strict and len(parts) > n_headers:
            raise ValueError("Result row contains more values than its header")
        if len(parts) < n_headers:
            parts.extend([""] * (n_headers - len(parts)))
        seen = True
        yield headers, stamp, parts[1:n_headers]
    if not seen:
        raise ValueError("Result CSV contains no simulation rows")


def _result_number(value):
    try:
        return float(value.strip()) if value else math.nan
    except ValueError:
        return math.nan


def _rows_from_cells(cell_iter, *, strict: bool = False):
    _float, _nan = float, math.nan
    for headers, stamp, values in cell_iter:
        try:
            yield headers, [stamp] + [_float(v) if v else _nan for v in values]
        except ValueError:
            if not strict:
                yield headers, [stamp] + [_result_number(v) for v in values]
                continue
            parsed: list[float] = []
            for idx, raw in enumerate(values):
                text = raw.strip()
                if not text:
                    parsed.append(_nan)
                    continue
                try:
                    parsed.append(_float(text))
                except ValueError:
                    col_name = headers[idx + 1] if (idx + 1) < len(headers) else f"col_{idx + 1}"
                    raise ValueError(
                        f"Non-numeric value {raw!r} in column '{col_name}' at timestamp {stamp}"
                    ) from None
            yield headers, [stamp] + parsed


def clear_csv_cache() -> None:
    """Clear the bounded in-memory CSV cache (primarily for deterministic tests)."""
    global _TOTAL_CELLS
    with _LOCK:
        _CACHE.clear()
        _TOTAL_CELLS = 0


def _store_entry(key: tuple[bytes, bool, bool], headers_t: tuple[str, ...], rows_t: tuple[tuple, ...], cells: int) -> None:
    global _TOTAL_CELLS
    if cells > _MAX_ENTRY_CELLS or cells > _MAX_CACHE_CELLS:
        return
    with _LOCK:
        prev = _CACHE.pop(key, None)
        if prev is not None:
            _TOTAL_CELLS -= prev[2]
        while _CACHE and (len(_CACHE) >= _MAX_CACHE_ENTRIES or _TOTAL_CELLS + cells > _MAX_CACHE_CELLS):
            _, evicted = _CACHE.popitem(last=False)
            _TOTAL_CELLS -= evicted[2]
        _CACHE[key] = (headers_t, rows_t, cells)
        _TOTAL_CELLS += cells


def cached_iter_result_csv(
    path: str | os.PathLike,
    *,
    strict: bool,
    strict_numeric: bool | None = None,
    stream_from_text: Callable[[io.StringIO], Iterator[tuple[list[str], list]]],
    stream_from_path: Callable[[], Iterator[tuple[list[str], list]]],
) -> Iterator[tuple[list[str], list]]:
    """Yield ``(headers, row)`` from a content-hashed LRU cache for files <= 8 MiB.

    Reads the bounded byte buffer once so digest computation and cache-miss parsing
    always operate on the exact same bytes (eliminating TOCTOU cache poisoning).
    Cache misses stream lazily and only populate the cache after reaching EOF
    within the cell memory budget.
    """
    raw: bytes | None = None
    try:
        with open(path, "rb") as fh:
            buf_bytes = fh.read(_MAX_CACHE_BYTES + 1)
        if len(buf_bytes) <= _MAX_CACHE_BYTES:
            raw = buf_bytes
    except OSError:
        raw = None

    if raw is None:
        yield from stream_from_path()
        return

    eff_strict_num = bool(strict) if strict_numeric is None else bool(strict_numeric)
    key = (hashlib.blake2b(raw, digest_size=16).digest(), bool(strict), eff_strict_num)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
    if hit is not None:
        headers_t, rows_t, _ = hit
        headers_list = list(headers_t)
        for row_t in rows_t:
            yield headers_list, list(row_t)
        return

    text_stream = io.StringIO(decode_csv_bytes(raw), newline="")
    headers_t: tuple[str, ...] | None = None
    buf: list[tuple] = []
    cells = 0
    oversized = False
    for headers, row in stream_from_text(text_stream):
        if headers_t is None:
            headers_t = tuple(headers)
        if not oversized:
            cells += len(row)
            if cells > _MAX_ENTRY_CELLS:
                oversized = True
                buf.clear()
            else:
                buf.append(tuple(row))
        yield headers, row
    if headers_t is not None and not oversized:
        _store_entry(key, headers_t, tuple(buf), cells)

"""Content-addressed bounded columnar cache and row parsers for PVsyst SFI result CSVs."""
from __future__ import annotations

from array import array
from collections import OrderedDict
import csv
from datetime import datetime, timedelta
import hashlib
import io
import itertools
import math
import os
import re
import threading
from types import MappingProxyType
from typing import Callable, Iterator

from pvsyst_auto._accel import get_rust_core

_SFI_TIMESTAMP = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}")
_HEADER_RE = re.compile(r"^\s*date[;,]", re.IGNORECASE)
_EPOCH_ORDINAL = 719163  # datetime(1970, 1, 1).toordinal()
_EPOCH_DT = datetime(1970, 1, 1)

# Columnar array('d') uses 8 bytes per numeric cell (~7-10x less RAM than boxed float tuples),
# safely accommodating full-year 5-minute SFI CSVs (105,120 rows x 25+ cols ~= 20-32 MB).
_MAX_CACHE_BYTES = 32 * 1024 * 1024
_MAX_CACHE_ENTRIES = 24
_MAX_ENTRY_CELLS = 4_000_000
_MAX_CACHE_CELLS = 10_000_000
_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[bytes, bool, bool, bool], "ColumnarResultTable"] = OrderedDict()
_TOTAL_CELLS = 0


def _dt_to_epoch_sec(dt: datetime) -> int:
    return (dt.toordinal() - _EPOCH_ORDINAL) * 86400 + dt.hour * 3600 + dt.minute * 60 + dt.second


def _epoch_sec_to_dt(sec: int) -> datetime:
    return _EPOCH_DT + timedelta(seconds=sec)


class ColumnarResultTable:
    """Compact columnar cache representation of a parsed PVsyst SFI result CSV.

    Numeric columns are stored as contiguous C double ``array('d')`` buffers (8 bytes/cell),
    while timestamps use O(1) arithmetic encoding ``(start_sec, regular_step_sec)`` whenever
    cadence is regular, falling back to ``array('q')`` epoch-seconds only for irregular files.
    """

    __slots__ = (
        "headers",
        "col_index",
        "n_rows",
        "_col_bytes",
        "start_sec",
        "regular_step_sec",
        "_ts_bytes",
        "cells",
    )

    def __init__(
        self,
        headers: tuple[str, ...],
        columns: tuple[array | bytes, ...],
        n_rows: int,
        start_sec: int,
        regular_step_sec: int | None,
        timestamps_sec: array | bytes | None,
        cells: int,
    ) -> None:
        self.headers = headers
        self.col_index = MappingProxyType({name: idx for idx, name in enumerate(headers[1:])})
        self.n_rows = n_rows
        self._col_bytes = tuple(c if isinstance(c, bytes) else c.tobytes() for c in columns)
        self.start_sec = start_sec
        self.regular_step_sec = regular_step_sec
        self._ts_bytes = (
            timestamps_sec
            if (timestamps_sec is None or isinstance(timestamps_sec, bytes))
            else timestamps_sec.tobytes()
        )
        self.cells = cells

    @property
    def columns(self) -> tuple[memoryview, ...]:
        """Return fresh read-only float64 memoryviews backed by immutable bytes."""
        return tuple(memoryview(b).cast("d") for b in self._col_bytes)

    @property
    def timestamps_sec(self) -> memoryview | None:
        """Return a fresh read-only int64 memoryview of timestamps when cadence is irregular."""
        return memoryview(self._ts_bytes).cast("q") if self._ts_bytes is not None else None

    def column(self, name: str) -> memoryview | None:
        idx = self.col_index.get(name)
        return memoryview(self._col_bytes[idx]).cast("d") if idx is not None else None

    def timestamp_at(self, index: int) -> datetime:
        if self._ts_bytes is not None:
            return _epoch_sec_to_dt(memoryview(self._ts_bytes).cast("q")[index])
        if self.regular_step_sec is not None:
            return _epoch_sec_to_dt(self.start_sec + index * self.regular_step_sec)
        return _epoch_sec_to_dt(self.start_sec)

    def iter_timestamps(self) -> Iterator[datetime]:
        n = self.n_rows
        if n == 0:
            return
        if self._ts_bytes is not None:
            ts_view = memoryview(self._ts_bytes).cast("q")
            base = _EPOCH_DT
            td = timedelta
            for sec in ts_view:
                yield base + td(seconds=sec)
            return
        cur = _epoch_sec_to_dt(self.start_sec)
        if n == 1 or self.regular_step_sec is None:
            yield cur
            return
        step = timedelta(seconds=self.regular_step_sec)
        for _ in range(n):
            yield cur
            cur += step

    def iter_rows(self) -> Iterator[tuple[list[str], list]]:
        headers_list = list(self.headers)
        n = self.n_rows
        if n == 0:
            return
        cols = self.columns
        if len(cols) == 1:
            c0 = cols[0]
            for stamp, v0 in zip(self.iter_timestamps(), c0):
                yield headers_list, [stamp, v0]
            return
        for row_t in zip(self.iter_timestamps(), *cols):
            yield headers_list, list(row_t)


def decode_csv_bytes(raw: bytes) -> str:
    """Decode bounded CSV bytes using UTF-8 BOM, strict UTF-8, or legacy CP1252."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


_DEFAULT_DECODE_CSV_BYTES = decode_csv_bytes


def _bytes_to_d_array(buf: bytes) -> array:
    arr = array("d")
    arr.frombytes(buf)
    return arr


def _bytes_to_q_array(buf: bytes) -> array:
    arr = array("q")
    arr.frombytes(buf)
    return arr


def _parse_raw_via_rust(
    raw: bytes, *, strict: bool, strict_numeric: bool, max_cells: int,
) -> ColumnarResultTable | None:
    if decode_csv_bytes is not _DEFAULT_DECODE_CSV_BYTES or max_cells <= 0:
        return None
    rs = get_rust_core()
    if rs is None:
        return None
    parsed = rs.parse_sfi_csv_columnar(raw, bool(strict), bool(strict_numeric), int(max_cells))
    if parsed is None:
        return None
    headers, col_bytes, n_rows, start_sec, step_sec, ts_bytes = parsed
    headers_t = tuple(headers)
    return ColumnarResultTable(
        headers=headers_t,
        columns=tuple(col_bytes),
        n_rows=n_rows,
        start_sec=start_sec,
        regular_step_sec=step_sec if ts_bytes is None else None,
        timestamps_sec=ts_bytes,
        cells=n_rows * len(headers_t),
    )


def _result_timestamp(value: str) -> datetime:
    if (
        len(value) == 14
        and value[2] == "/"
        and value[5] == "/"
        and value[8] == " "
        and value[11] == ":"
    ):
        try:
            yy = int(value[6:8])
            return datetime(
                (1900 if yy >= 69 else 2000) + yy,
                int(value[3:5]),
                int(value[:2]),
                int(value[9:11]),
                int(value[12:14]),
            )
        except ValueError:
            pass
    return datetime.strptime(value, "%d/%m/%y %H:%M")


def _iter_result_cells_stream(stream, *, strict: bool = False):
    for line in stream:
        if _HEADER_RE.match(line):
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
    parse_ts = _result_timestamp

    def _yield_parts(parts):
        nonlocal seen
        if not parts:
            return None
        first = parts[0].strip()
        if not first and not any(part.strip() for part in parts):
            return None
        try:
            stamp = parse_ts(first)
        except ValueError:
            if strict:
                raise ValueError("Invalid timestamp or unexpected row after SFI header") from None
            return None
        n_parts = len(parts)
        if strict and n_parts > n_headers:
            raise ValueError("Result row contains more values than its header")
        if n_parts < n_headers:
            parts.extend([""] * (n_headers - n_parts))
        seen = True
        return headers, stamp, parts[1:n_headers]

    for raw_line in stream:
        cr_idx = raw_line.find("\r")
        if '"' in raw_line or (cr_idx != -1 and not (cr_idx == len(raw_line) - 2 and raw_line[-1] == "\n")):
            # Hand off remaining stream to csv.reader so multiline quoted fields parse cleanly.
            for parts in csv.reader(itertools.chain((raw_line,), stream), delimiter=separator):
                item = _yield_parts(parts)
                if item is not None:
                    yield item
            break
        stripped_eol = raw_line[:cr_idx] if cr_idx != -1 else (raw_line[:-1] if raw_line.endswith("\n") else raw_line)
        if not stripped_eol:
            continue
        item = _yield_parts(stripped_eol.split(separator))
        if item is not None:
            yield item
    if not seen:
        raise ValueError("Result CSV contains no simulation rows")


def _result_number(value: str) -> float:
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


def _store_table(key: tuple[bytes, bool, bool, bool], table: ColumnarResultTable) -> None:
    global _TOTAL_CELLS
    cells = table.cells
    if cells > _MAX_ENTRY_CELLS or cells > _MAX_CACHE_CELLS:
        return
    with _LOCK:
        prev = _CACHE.pop(key, None)
        if prev is not None:
            _TOTAL_CELLS -= prev.cells
        while _CACHE and (len(_CACHE) >= _MAX_CACHE_ENTRIES or _TOTAL_CELLS + cells > _MAX_CACHE_CELLS):
            _, evicted = _CACHE.popitem(last=False)
            _TOTAL_CELLS -= evicted.cells
        _CACHE[key] = table
        _TOTAL_CELLS += cells


class _ColumnarBuilder:
    """Incremental columnar accumulator converting streamed rows into a ColumnarResultTable."""

    __slots__ = (
        "headers",
        "n_cols",
        "columns",
        "appends",
        "n_rows",
        "cells",
        "start_sec",
        "prev_sec",
        "step_sec",
        "ts_arr",
        "oversized",
        "max_cells",
    )

    def __init__(self, headers: list[str], max_cells: int) -> None:
        self.headers = tuple(headers)
        n_val_cols = len(headers) - 1
        self.n_cols = len(headers)
        self.columns = tuple(array("d") for _ in range(n_val_cols))
        self.appends = tuple(col.append for col in self.columns)
        self.n_rows = 0
        self.cells = 0
        self.start_sec = 0
        self.prev_sec = 0
        self.step_sec: int | None = None
        self.ts_arr: array | None = None
        self.oversized = False
        self.max_cells = max_cells

    def add_row(self, row: list) -> None:
        if self.oversized:
            return
        self.cells += len(row)
        if self.cells > self.max_cells:
            self.oversized = True
            for col in self.columns:
                del col[:]
            self.ts_arr = None
            return
        sec = _dt_to_epoch_sec(row[0])
        n = self.n_rows
        if n == 0:
            self.start_sec = sec
            self.prev_sec = sec
        elif self.ts_arr is not None:
            self.ts_arr.append(sec)
        else:
            delta = sec - self.prev_sec
            if n == 1:
                if delta > 0:
                    self.step_sec = delta
                else:
                    self.ts_arr = array("q", (self.start_sec, sec))
                    self.step_sec = None
            elif delta != self.step_sec:
                # Materialize previously implicit regular timestamps up to n-1, then append sec.
                step = self.step_sec
                assert step is not None
                base = self.start_sec
                arr = array("q", (base + i * step for i in range(n)))
                arr.append(sec)
                self.ts_arr = arr
                self.step_sec = None
            self.prev_sec = sec
        for idx, append_fn in enumerate(self.appends, start=1):
            append_fn(row[idx])
        self.n_rows = n + 1

    def build(self) -> ColumnarResultTable:
        return ColumnarResultTable(
            headers=self.headers,
            columns=self.columns,
            n_rows=self.n_rows,
            start_sec=self.start_sec,
            regular_step_sec=self.step_sec if self.ts_arr is None else None,
            timestamps_sec=self.ts_arr,
            cells=self.cells,
        )


def _parse_text_to_columnar(
    text: str, *, strict: bool, strict_numeric: bool, max_cells: int,
) -> ColumnarResultTable | None:
    """Fast direct parser from decoded SFI CSV text into a ColumnarResultTable, bounded by ``max_cells``."""
    if max_cells <= 0:
        return None
    # Fast line-split path when there are no CSV quotes and no bare CR line breaks.
    use_fast_split = '"' not in text and ("\r" not in text or text.count("\r") == text.count("\r\n"))
    if use_fast_split:
        lines = text.split("\n")
        # Strip trailing CR only (never split on \x1c/\x1f control chars).
        header_idx = -1
        separator = ";"
        headers: list[str] = []
        for idx, raw_line in enumerate(lines):
            line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            if _HEADER_RE.match(line):
                separator = line.lstrip()[4]
                headers = [h.strip() for h in line.split(separator)]
                header_idx = idx
                break
        if header_idx < 0:
            raise ValueError("Missing SFI result header (date; or date,)")
        n_headers = len(headers)
        if n_headers < 2:
            raise ValueError("SFI result has no numeric columns")
        max_rows = max_cells // n_headers
        if max_rows <= 0:
            return None
        data_lines = lines[header_idx + 2 :]
        n_val_cols = n_headers - 1
        columns = tuple(array("d") for _ in range(n_val_cols))
        appends = tuple(col.append for col in columns)
        _float, _nan = float, math.nan
        parse_ts = _result_timestamp
        dt_to_sec = _dt_to_epoch_sec
        n_rows = 0
        start_sec = 0
        prev_sec = 0
        step_sec: int | None = None
        ts_arr: array | None = None
        for raw_line in data_lines:
            if not raw_line:
                continue
            line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            if not line:
                continue
            parts = line.split(separator)
            first = parts[0].strip()
            if not first and not any(p.strip() for p in parts):
                continue
            try:
                stamp = parse_ts(first)
            except ValueError:
                if strict:
                    raise ValueError("Invalid timestamp or unexpected row after SFI header") from None
                continue
            if n_rows >= max_rows:
                return None
            n_parts = len(parts)
            if strict and n_parts > n_headers:
                raise ValueError("Result row contains more values than its header")
            if n_parts < n_headers:
                parts.extend([""] * (n_headers - n_parts))
            # Parse numeric values before mutating columns so any strict error stays clean.
            vals: list[float] | None = None
            try:
                vals = [_float(parts[i]) if parts[i] else _nan for i in range(1, n_headers)]
            except ValueError:
                if not strict_numeric:
                    vals = [_result_number(parts[i]) for i in range(1, n_headers)]
                else:
                    vals = []
                    for i in range(1, n_headers):
                        raw_v = parts[i]
                        cleaned = raw_v.strip()
                        if not cleaned:
                            vals.append(_nan)
                            continue
                        try:
                            vals.append(_float(cleaned))
                        except ValueError:
                            raise ValueError(
                                f"Non-numeric value {raw_v!r} in column '{headers[i]}' at timestamp {stamp}"
                            ) from None
            sec = dt_to_sec(stamp)
            if n_rows == 0:
                start_sec = sec
                prev_sec = sec
            elif ts_arr is not None:
                ts_arr.append(sec)
            else:
                delta = sec - prev_sec
                if n_rows == 1:
                    if delta > 0:
                        step_sec = delta
                    else:
                        ts_arr = array("q", (start_sec, sec))
                        step_sec = None
                elif delta != step_sec:
                    assert step_sec is not None
                    arr = array("q", (start_sec + k * step_sec for k in range(n_rows)))
                    arr.append(sec)
                    ts_arr = arr
                    step_sec = None
                prev_sec = sec
            for append_fn, v in zip(appends, vals):
                append_fn(v)
            n_rows += 1
        if n_rows == 0:
            raise ValueError("Result CSV contains no simulation rows")
        return ColumnarResultTable(
            headers=tuple(headers),
            columns=columns,
            n_rows=n_rows,
            start_sec=start_sec,
            regular_step_sec=step_sec if ts_arr is None else None,
            timestamps_sec=ts_arr,
            cells=n_rows * n_headers,
        )

    # Fallback through standard csv.reader for quoted fields / unusual line endings.
    builder: _ColumnarBuilder | None = None
    for headers, row in _rows_from_cells(
        _iter_result_cells_stream(io.StringIO(text, newline=""), strict=strict),
        strict=strict_numeric,
    ):
        if builder is None:
            builder = _ColumnarBuilder(headers, max_cells=max_cells)
        builder.add_row(row)
        if builder.oversized:
            return None
    if builder is None:
        raise ValueError("Result CSV contains no simulation rows")
    return builder.build()


def _read_bounded_bytes(path: str | os.PathLike, limit: int) -> bytes | None:
    """Read up to ``limit`` bytes without pre-allocating a ``limit``-sized buffer for small files."""
    try:
        with open(path, "rb") as fh:
            try:
                size = os.fstat(fh.fileno()).st_size
            except OSError:
                size = 0
            if size > limit:
                return None
            if size > 0:
                first = fh.read(size)
                probe = fh.read(1)
                if not probe:
                    return first if len(first) <= limit else None
                chunks = [first, probe]
                total = len(first) + len(probe)
                while total <= limit:
                    chunk = fh.read(min(262_144, limit - total + 1))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return b"".join(chunks) if total <= limit else None
            chunks: list[bytes] = []
            total = 0
            while total <= limit:
                chunk = fh.read(min(262_144, limit - total + 1))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return b"".join(chunks) if total <= limit else None
    except OSError:
        return None


def get_cached_result_table(
    path: str | os.PathLike,
    *,
    strict: bool = True,
    strict_numeric: bool | None = None,
) -> ColumnarResultTable | None:
    """Return a cached ``ColumnarResultTable`` for files <= ``_MAX_CACHE_BYTES``, or ``None`` if oversized/unreadable."""
    raw = _read_bounded_bytes(path, _MAX_CACHE_BYTES)
    if raw is None:
        return None

    eff_strict_num = bool(strict) if strict_numeric is None else bool(strict_numeric)
    default_decoder = decode_csv_bytes is _DEFAULT_DECODE_CSV_BYTES
    max_cells = min(_MAX_ENTRY_CELLS, _MAX_CACHE_CELLS)
    if not default_decoder:
        return _parse_text_to_columnar(
            decode_csv_bytes(raw), strict=bool(strict), strict_numeric=eff_strict_num, max_cells=max_cells,
        )

    rs_active = get_rust_core() is not None
    key = (hashlib.blake2b(raw, digest_size=16).digest(), bool(strict), eff_strict_num, rs_active)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit

    try:
        table = _parse_raw_via_rust(raw, strict=bool(strict), strict_numeric=eff_strict_num, max_cells=max_cells)
    except ValueError:
        table = None
    if table is None:
        table = _parse_text_to_columnar(
            decode_csv_bytes(raw), strict=bool(strict), strict_numeric=eff_strict_num, max_cells=max_cells,
        )
    if table is None:
        return None
    _store_table(key, table)
    return table


def cached_iter_result_csv(
    path: str | os.PathLike,
    *,
    strict: bool,
    strict_numeric: bool | None = None,
    stream_from_text: Callable[[io.StringIO], Iterator[tuple[list[str], list]]],
    stream_from_path: Callable[[], Iterator[tuple[list[str], list]]],
) -> Iterator[tuple[list[str], list]]:
    """Yield ``(headers, row)`` from a content-hashed columnar LRU cache for files <= ``_MAX_CACHE_BYTES``.

    Reads the bounded byte buffer once so digest computation and cache-miss parsing
    always operate on the exact same bytes (eliminating TOCTOU cache poisoning).
    Cache misses stream lazily and only populate the cache after reaching EOF
    within the cell memory budget.
    """
    raw = _read_bounded_bytes(path, _MAX_CACHE_BYTES)
    if raw is None:
        yield from stream_from_path()
        return

    eff_strict_num = bool(strict) if strict_numeric is None else bool(strict_numeric)
    if decode_csv_bytes is not _DEFAULT_DECODE_CSV_BYTES:
        text_stream = io.StringIO(decode_csv_bytes(raw), newline="")
        yield from stream_from_text(text_stream)
        return

    rs_active = get_rust_core() is not None
    key = (hashlib.blake2b(raw, digest_size=16).digest(), bool(strict), eff_strict_num, rs_active)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
    if hit is not None:
        yield from hit.iter_rows()
        return

    max_cells = min(_MAX_ENTRY_CELLS, _MAX_CACHE_CELLS)
    try:
        rs_table = _parse_raw_via_rust(raw, strict=bool(strict), strict_numeric=eff_strict_num, max_cells=max_cells)
    except ValueError:
        # Defer row-level strict validation errors to the streaming path to preserve lazy yield-before-raise timing.
        rs_table = None
    if rs_table is not None:
        _store_table(key, rs_table)
        yield from rs_table.iter_rows()
        return

    text_stream = io.StringIO(decode_csv_bytes(raw), newline="")
    builder: _ColumnarBuilder | None = None
    for headers, row in stream_from_text(text_stream):
        if builder is None:
            builder = _ColumnarBuilder(headers, max_cells=max_cells)
        builder.add_row(row)
        yield headers, row
    if builder is not None and not builder.oversized:
        _store_table(key, builder.build())

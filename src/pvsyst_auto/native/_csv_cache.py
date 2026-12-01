"""Content-addressed bounded cache for parsed PVsyst SFI result CSVs."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import os
import threading
from typing import Callable, Iterator

_MAX_CACHE_BYTES = 8 * 1024 * 1024
_MAX_CACHE_ENTRIES = 24
_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[bytes, bool], tuple[tuple[str, ...], tuple[tuple, ...]]] = OrderedDict()


def cached_iter_result_csv(
    path: str | os.PathLike,
    *,
    strict: bool,
    stream_factory: Callable[[], Iterator[tuple[list[str], list]]],
) -> Iterator[tuple[list[str], list]]:
    """Yield ``(headers, row)`` from a content-hashed LRU cache for files <= 8 MiB.

    Cache misses stream lazily and only populate the cache after reaching EOF
    without error or early generator close.
    """
    key: tuple[bytes, bool] | None = None
    try:
        st = os.stat(path)
        if st.st_size <= _MAX_CACHE_BYTES:
            with open(path, "rb") as fh:
                raw = fh.read(_MAX_CACHE_BYTES + 1)
            if len(raw) <= _MAX_CACHE_BYTES:
                key = (hashlib.blake2b(raw, digest_size=16).digest(), bool(strict))
    except OSError:
        key = None

    if key is not None:
        with _LOCK:
            hit = _CACHE.get(key)
            if hit is not None:
                _CACHE.move_to_end(key)
        if hit is not None:
            headers_t, rows_t = hit
            headers_list = list(headers_t)
            for row_t in rows_t:
                yield headers_list, list(row_t)
            return

    if key is None:
        yield from stream_factory()
        return

    headers_t: tuple[str, ...] | None = None
    buf: list[tuple] = []
    for headers, row in stream_factory():
        if headers_t is None:
            headers_t = tuple(headers)
        buf.append(tuple(row))
        yield headers, row
    if headers_t is not None:
        with _LOCK:
            _CACHE[key] = (headers_t, tuple(buf))
            _CACHE.move_to_end(key)
            while len(_CACHE) > _MAX_CACHE_ENTRIES:
                _CACHE.popitem(last=False)

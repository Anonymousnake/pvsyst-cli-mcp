"""Narrow, byte-preserving NomFSource projection for native weather records."""
from __future__ import annotations

from codecs import BOM_UTF8
import hashlib
import re

from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.weather._met_calendar import MET_HEADER_LIMIT


_SOURCE = re.compile(rb"([ \t]*NomFSource[ \t]*=[ \t]*)(.*?)([ \t]*)", re.I)
_OBJECT = re.compile(rb"PVObject_\w*\s*=\s*(\w+)", re.I)
_END = re.compile(rb"End of PVObject\s+(\w+)", re.I)
_UNSAFE = "Unsafe native weather NomFSource; use a plain safe source filename"


def _basename(raw):
    path = raw.replace(b"\\", b"/")
    if not path:
        return raw
    if path.startswith(b"//"):
        parts = path[2:].split(b"/")
        if len(parts) < 3 or parts[0] in (b"?", b"."):
            raise ValueError(_UNSAFE)
    elif raw.startswith(b"/"):
        parts = path[1:].split(b"/")
    elif re.match(rb"^[A-Za-z]:/", path):
        parts = path[3:].split(b"/")
    elif b":" in path or raw.startswith((b"\\", b'"', b"'")) or b".." in path.split(b"/"):
        raise ValueError(_UNSAFE)
    else:
        return raw
    if any(not part or part in (b".", b"..") or re.search(rb'[:*?"<>|\x00-\x1f]', part) for part in parts):
        raise ValueError(_UNSAFE)
    name = parts[-1]
    try:
        try:
            decoded = name.decode("utf-8")
        except UnicodeDecodeError:
            decoded = name.decode("cp1252")
        if decoded != decoded.strip() or not decoded.isprintable():
            raise ValueError(_UNSAFE)
        safe_filename(decoded, "")
    except ValueError:
        raise ValueError(_UNSAFE) from None
    return name


def normalize_weather(data: bytes, *, met: bool) -> bytes:
    """Operate on complete header lines only. Never decode or rewrite the MET payload."""
    start = len(BOM_UTF8) if data.startswith(BOM_UTF8) else 0
    stack = []
    edits = []
    limit = MET_HEADER_LIMIT if met else len(data)
    for match in re.compile(rb"[^\r\n]+").finditer(data, start, limit):
        line = match[0]
        marker = line.strip()
        if met and marker.lower().startswith((b"varmeteo, list of", b"endtags")):
            break
        if met and re.search(rb"[\x00-\x08\x0b-\x1f\x7f]", line):
            if _SOURCE.fullmatch(line):
                raise ValueError(_UNSAFE)
            break
        if opening := _OBJECT.fullmatch(marker):
            stack.append(opening[1].lower())
        elif closing := _END.fullmatch(marker):
            if met and closing[1].lower() == b"pvmeteo":
                break
            if stack:
                stack.pop()
        elif met and marker and b"=" not in marker and not re.fullmatch(rb"[A-Za-z][A-Za-z0-9_]*", marker):
            break
        elif (stack and stack[-1] == b"pvmeteo") or (met and not stack):
            if record := _SOURCE.fullmatch(line):
                replacement = _basename(record[2])
                if replacement != record[2]:
                    edits.append((match.start() + record.start(2), match.start() + record.end(2), replacement))
    else:
        if met and len(data) > limit:
            raise ValueError("Cannot bound the native MET header for delivery")
    if not edits:
        return data
    pieces, offset = [], 0
    for first, last, replacement in edits:
        pieces.extend((data[offset:first], replacement))
        offset = last
    return b"".join([*pieces, data[offset:]])


class ProjectedStream:
    """Replace a captured prefix while Workspace.scan verifies the complete original."""

    def __init__(self, prefix_size, replacement, sink=None):
        self.remaining = prefix_size
        self.sink = sink
        self.checksum = hashlib.sha256()
        self.size = 0
        self._emit(replacement)

    def _emit(self, data):
        self.checksum.update(data)
        self.size += len(data)
        if self.sink is not None:
            self.sink.write(data)

    def write(self, block):
        skipped = min(len(block), self.remaining)
        self.remaining -= skipped
        self._emit(block[skipped:])

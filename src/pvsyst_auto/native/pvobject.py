"""Immutable, source-located views of native PVObject text."""

from dataclasses import dataclass
from operator import attrgetter


@dataclass(frozen=True, slots=True)
class PVField:
    """One direct assignment, with its one-based source line."""

    line: int
    key: str
    raw: str


@dataclass(frozen=True, slots=True)
class PVObject:
    """A block in opening order; paths are kernel-relative, spans one-based and inclusive."""

    path: str
    line: int
    object_type: str
    end_line: int
    fields: tuple[PVField, ...]


def _ordered_fields(grouped: dict[str, list[tuple[int, str]]], line: int) -> tuple[PVField, ...]:
    if any(key.startswith("PVObject_") for key in grouped):
        raise ValueError(f"invalid_pvobject: check object tags in block at line {line}")
    fields = [PVField(index + 1, key, raw)
              for key, occurrences in grouped.items() for index, raw in occurrences]
    fields.sort(key=attrgetter("line"))
    return tuple(fields)


def parse_pvobjects(data: bytes) -> tuple[PVObject, ...]:
    """Retain distinct blocks even when their relative paths or field names repeat."""
    if type(data) is not bytes or not data or b"\x00" in data:
        raise ValueError("pvobject_bytes_required: supply nonempty native text without NULs")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("pvobject_encoding: supply UTF-8 native text") from None
    if "\ufeff" in text or "\ufffd" in text:
        raise ValueError("pvobject_encoding: remove embedded BOMs or replacement characters")

    from .kernel import parse_pvobjects_rs

    blocks = parse_pvobjects_rs(text, True)
    if not blocks:
        raise ValueError("pvobject_missing: supply a complete PVObject block")
    lines = text.splitlines()
    previous_end = 0
    objects = []
    for path, line, object_type, end_line, problems, grouped in blocks:
        if not path:
            if any(row.strip() for row in lines[previous_end:line - 1]):
                raise ValueError(f"pvobject_envelope: unexpected content before line {line}")
            previous_end = end_line
        if problems:
            raise ValueError(f"unsupported_pvobject at line {line}: {problems[0]}")
        objects.append(PVObject(path, line, object_type, end_line, _ordered_fields(grouped, line)))
    if any(row.strip() for row in lines[previous_end:]):
        raise ValueError(f"pvobject_envelope: unexpected content after line {previous_end}")
    return tuple(objects)

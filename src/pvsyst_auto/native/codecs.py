"""Byte-only native component snapshots and strict numeric SFI result columns."""

from codecs import BOM_UTF8
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from math import isfinite
from operator import itemgetter
import re
from struct import unpack
from typing import TypeVar

from ..domain import NativeComponentSnapshot, NativeField


_ROOTS = {
    "PAN": "pvModule",
    "OND": "pvGInverter",
    "BTR": "pvBattery",
    "PRJ": "pvProject",
    "VC0": "pvVCalcul",
    "SHD": "pvShading",
    "SFI": "pvSimulFile",
}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_Fields = dict[str, list[tuple[int, str]]]
_Block = tuple[str, int, str, int, list[str], _Fields]
_Scalar = TypeVar("_Scalar")


def _component_blocks(data: bytes, kind: str) -> list[_Block]:
    if type(kind) is not str or kind not in _ROOTS:
        raise ValueError("unsupported_component: use PAN, OND, BTR, PRJ, VC0, SHD or SFI")
    if type(data) is not bytes or not data or b"\x00" in data:
        raise ValueError("component_bytes_required: supply nonempty native text without NULs")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("component_encoding: supply UTF-8 native text") from None
    if "\ufeff" in text or "\ufffd" in text:
        raise ValueError("component_encoding: remove embedded BOMs or replacement characters")

    from .kernel import parse_pvobjects_rs

    blocks = parse_pvobjects_rs(text, True)
    roots = [block for block in blocks if not block[0]]
    if len(roots) != 1 or roots[0][2] != _ROOTS[kind]:
        raise ValueError(f"component_root: expected exactly one {_ROOTS[kind]} object")
    _, first, _, last, _, _ = roots[0]
    lines = text.splitlines()
    if any(line.strip() for line in lines[:first - 1] + lines[last:]):
        raise ValueError("component_envelope: remove content outside the root object")
    return blocks


def _component_fields(blocks: list[_Block]) -> tuple[NativeField, ...]:
    """Anchor paths at the root type; qualify repeated sibling names by opening line."""
    paths = {"": (blocks[0][2],)}
    seen = set()
    ordered = []
    for path, line, _, _, problems, grouped in blocks:
        if problems:
            raise ValueError(f"unsupported_pvobject at line {line}: {problems[0]}")
        if path:
            parent, _, name = path.rpartition("/")
            owner = (*paths[parent], name)
            if owner in seen:
                owner = (*paths[parent], f"{name}@{line}")
            seen.add(owner)
            paths[path] = owner
        for key, occurrences in grouped.items():
            for index, raw in occurrences:
                if key.startswith("PVObject_"):
                    raise ValueError(f"invalid_pvobject: check the object tag at line {index + 1}")
                ordered.append((index, NativeField(paths[path], key, raw)))
    ordered.sort(key=itemgetter(0))
    return tuple(field for _, field in ordered)


def _direct_fields(blocks: list[_Block], name: str, expected: str) -> _Fields:
    owners = [block for block in blocks if block[0] == name]
    if name in blocks[0][5]:
        raise ValueError(f"invalid_component_owner: expected {name}={expected}")
    if not owners:
        return {}
    if len(owners) != 1 or owners[0][2] != expected:
        raise ValueError(f"ambiguous_component_owner: expected one {name}={expected}")
    return owners[0][5]


def _unique(values: set[_Scalar], key: str) -> _Scalar | None:
    if len(values) > 1:
        raise ValueError(f"conflicting_component_values: resolve {key} declarations")
    return next(iter(values), None)


def _count(root: _Fields, key: str) -> int | None:
    counts = set()
    for _, raw in root.get(key, ()):
        if not re.fullmatch(r"\+?[0-9]+(?:\.0+)?", raw):
            raise ValueError(f"invalid_count: {key} must be a positive integer")
        count = int(raw.partition(".")[0])
        if count <= 0:
            raise ValueError(f"invalid_count: {key} must be a positive integer")
        counts.add(count)
    return _unique(counts, key)


def _inverter_inputs(root: _Fields, trackers: int | None):
    """Retain physical port order only for a declared main/secondary pair."""
    total = _count(root, "NbInputs")
    main = _count(root, "NbInputsMain")
    secondary = _count(root, "NbInputsSec")
    if trackers == 2 and main and secondary and total in (None, main + secondary):
        return (main if main == secondary else None), (main, secondary)
    if total is None or trackers is None or total % trackers:
        return None, ()
    terminals = total // trackers
    if main not in (None, terminals) or secondary not in (None, main):
        return None, ()
    return terminals, (terminals, terminals) if trackers == 2 else ()


def _amps(raw: str, key: str) -> Decimal:
    if not _NUMBER.fullmatch(raw):
        raise ValueError(f"invalid_current: expected numeric {key} in amperes")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"invalid_current: check {key} exponent") from None
    current = float(number)
    if number < 0 or not isfinite(current) or (number and not current):
        raise ValueError(f"invalid_current: expected finite nonnegative {key} in amperes")
    return number


def _current(owners: tuple[_Fields, ...], *keys: str) -> float | None:
    values = {_amps(raw, key) for owner in owners for key in keys for _, raw in owner.get(key, ())}
    value = _unique(values, "/".join(keys))
    if value is None or (keys == ("IDCMax",) and not value):
        return None
    return float(value)


def _inverter_currents(root: _Fields, converter: _Fields, inputs: tuple[int, ...]):
    """Keep explicit port limits separate from converter ratings; never apportion by count."""
    owners = (root, converter)
    declared = root.keys() | converter.keys()
    for base in ("IMax", "IMaxDC", "IDCMax", "IscMax"):
        if base + "Sec" in declared and base + "Main" not in declared:
            raise ValueError(f"unpaired_current: supply {base}Main alongside {base}Sec")
    rating = _current(owners, "IMaxDC", "I_mp")
    clipping = _current(owners, "IDCMax")
    main = ("IMaxMain", "IMaxDCMain", "IDCMaxMain")
    secondary = ("IMaxSec", "IMaxDCSec", "IDCMaxSec")
    paired_current = declared.intersection((*secondary, "IscMaxSec"))
    if inputs and (paired_current or ("NbInputs" in root and inputs[0] != inputs[1])):
        operating = _current(owners, *main)
        short = _current(owners, "IscMax", "IscMaxMain", "I_sc")
        sec_op = _current(owners, *secondary)
        sec_sc = _current(owners, "IscMaxSec")
        sec_op = operating if sec_op is None else sec_op
        sec_sc = short if sec_sc is None else sec_sc
        pair = ((inputs[0], operating, short), (inputs[1], sec_op, sec_sc))
        if pair[0] != pair[1]:
            if operating is None or short is None:
                # Some ONDs declare only converter current and unequal short-circuit ratings.
                device = rating if rating is not None else clipping
                return device, short if short == sec_sc else None, ()
            return min(operating, sec_op), min(short, sec_sc), pair
    port = _current(owners, *main, *secondary)
    operating = next((value for value in (port, rating, clipping) if value is not None), None)
    short = _current(owners, "IscMax", "IscMaxMain", "IscMaxSec", "I_sc")
    return operating, short, ()


def decode_component(data: bytes, *, kind: str) -> NativeComponentSnapshot:
    """Decode declared values only. The digest covers original bytes, including any BOM."""
    blocks = _component_blocks(data, kind)
    fields = _component_fields(blocks)
    digest = sha256(data).hexdigest()
    if kind not in ("PAN", "OND", "BTR"):
        return NativeComponentSnapshot(kind, digest, fields)

    root = blocks[0][5]
    commercial = _direct_fields(blocks, "PVObject_Commercial", "pvCommercial")
    models = commercial.get("Model", root.get("Model", ()))
    model = _unique({raw for _, raw in models}, "Model")
    if kind == "BTR":
        return NativeComponentSnapshot(kind, digest, fields, model=model)
    if kind == "PAN":
        return NativeComponentSnapshot(
            kind, digest, fields, model=model,
            operating_current_a=_current((root,), "Imp"),
            short_circuit_current_a=_current((root,), "ISC", "Isc"),
        )

    converter = _direct_fields(blocks, "Converter", "TConverter")
    mppt_count = _count(root, "NbMPPT")
    terminals, inputs = _inverter_inputs(root, mppt_count)
    operating, short, limits = _inverter_currents(root, converter, inputs)
    return NativeComponentSnapshot(
        kind, digest, fields, model=model, mppt_count=mppt_count,
        terminals_per_mppt=terminals, mppt_limits=limits,
        operating_current_a=operating, short_circuit_current_a=short,
    )


def _sfi_metadata(prefix: bytes) -> str:
    """Reject mixed encodings instead of misreading part of a UTF-8 unit as Windows-1252."""
    text = prefix.decode("utf-8-sig", errors="surrogateescape")
    if re.search(r"[\udc80-\udcff]", text):
        if prefix.startswith(BOM_UTF8) or re.search(r"[^\x00-\x7f\udc80-\udcff]", text):
            raise ValueError("sfi_encoding: use a single encoding for metadata and units")
        try:
            text = prefix.decode("cp1252")
        except UnicodeDecodeError:
            raise ValueError("sfi_encoding: supply UTF-8 or Windows-1252 metadata") from None
    if "\ufeff" in text or "\ufffd" in text:
        raise ValueError("sfi_encoding: remove embedded BOMs or replacement characters")
    return text


def _sfi_header(stream: BytesIO, headers: list[str]) -> str:
    """Locate the exact date header recognized by W1 and verify its ordered labels."""
    if stream.getvalue().startswith(BOM_UTF8):
        stream.seek(len(BOM_UTF8))
    for line in stream:
        header = line.lstrip(b" \t\v\f\x1c\x1d\x1e\x1f")
        if header[:5].lower() in (b"date;", b"date,"):
            break
    else:
        raise ValueError("sfi_header_missing: expected date; or date,")
    separator = chr(header[4])
    declared = [cell.strip() for cell in header.decode("ascii").split(separator)]
    if declared != headers or any(not name.isprintable() or "," in name or ";" in name for name in headers):
        raise ValueError("sfi_header: expected unambiguous channel names in source order")
    return separator


def _sfi_units(stream: BytesIO, separator: str, count: int) -> tuple[str, ...]:
    """Recover the physical line skipped by W1 without consuming a data row as units."""
    if not stream.readline():
        raise ValueError("sfi_units: supply a units row after the date header")
    metadata = _sfi_metadata(stream.getvalue()[:stream.tell()])
    units = metadata.removesuffix("\n").rsplit("\n", 1)[-1]
    stamp, *numeric = (unit.strip() for unit in units.split(separator))
    if stamp or len(numeric) != count or not all(numeric):
        raise ValueError("sfi_units: supply a blank date cell and one unit per numeric channel")
    if all(_NUMBER.fullmatch(unit) for unit in numeric) or not all(unit.isprintable() for unit in numeric):
        raise ValueError("sfi_units: expected unit labels, not a sample or control characters")
    return tuple(numeric)


def _samples(buffer: bytes, count: int) -> tuple[float, ...]:
    if len(buffer) != count * 8:
        raise ValueError("sfi_column_size: expected one float64 per row")
    samples = unpack(f"<{count}d", buffer)
    if not all(map(isfinite, samples)):
        raise ValueError("sfi_nonfinite: supply finite numeric samples")
    return samples


def _check_underflow(stream: BytesIO, separator: bytes, columns: tuple[tuple[float, ...], ...]) -> None:
    """A nonzero mantissa rounded to zero must not become an observed zero loss."""
    markers = (b"e-", b"E-", b"." + b"0" * 323)
    if not any(stream.getvalue().find(marker, stream.tell()) >= 0 for marker in markers):
        return
    row = 0
    for line in stream:
        if not line.strip(separator + b" \t\r\n\v\f\x1c\x1d\x1e\x1f"):
            continue
        if any(marker in line for marker in markers):
            for column, cell in zip(columns, line.split(separator)[1:], strict=True):
                if column[row] == 0 and re.search(rb"[1-9]", cell.lower().partition(b"e")[0]):
                    raise ValueError("sfi_underflow: nonzero sample is too small for float64")
        row += 1


def decode_sfi_csv(data: bytes) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[float, ...], ...]]:
    """Return numeric channels in source order; timestamp coverage belongs to readback."""
    if type(data) is not bytes or not data or b"\x00" in data:
        raise ValueError("sfi_bytes_required: supply nonempty CSV bytes without NULs")

    from .kernel import parse_sfi_csv_columnar

    parsed = parse_sfi_csv_columnar(data, True, True)
    if parsed is None:
        raise ValueError("unsupported_sfi_csv: supply unquoted native CSV within the kernel cell limit")
    headers, buffers, count, _, _, _ = parsed
    names = tuple(headers[1:])
    if not names or headers[0].casefold() != "date":
        raise ValueError("sfi_header: expected date followed by numeric channels")
    if not all(names) or len({name.casefold() for name in headers}) != len(headers):
        raise ValueError("sfi_channels: supply distinct nonempty numeric channel names")
    if count <= 0 or len(buffers) != len(names):
        raise ValueError("sfi_columns: supply rows for all numeric channels")
    stream = BytesIO(data)
    separator = _sfi_header(stream, headers)
    units = _sfi_units(stream, separator, len(names))
    columns = tuple(_samples(buffer, count) for buffer in buffers)
    _check_underflow(stream, separator.encode("ascii"), columns)
    return names, units, columns

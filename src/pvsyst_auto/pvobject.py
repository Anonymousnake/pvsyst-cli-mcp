"""Pure PVObject_ syntax parsing, lossless replacements, PAN/profile primitives, and flat grid checks."""
from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.validation import NATIVE_TEXT, NATIVE_TEXT_OR_SEED, SEED_LABEL, TEXT_LABEL

ASSIGNMENT = re.compile(r"^([ \t]*)([A-Za-z_][A-Za-z0-9_#]*)([ \t]*=[ \t]*)(.*?)([ \t]*)$")
LINE_BREAK = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
FIELD = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
MAX_POINTS = 256
OBJECT_CLOSE_ALIAS = {
    "TAgeing": "pvAgeing",
    "TOrientGroup": "pvOrient",
    "TDomeOrientGroup": "pvDomeOrient",
    "TSimulFich": "pvSimulFile",
}
OBJECT_CLOSE = re.compile(
    r"\s*End of (?:PVObject )?(pv\w+|TConverter|TCubicProfile|%s)\s*"
    % "|".join(map(re.escape, OBJECT_CLOSE_ALIAS))
)
PRIVATE_OPEN = {
    ("pvProject", "PrintSettings", "TPrintSettings"),
    ("pvVCalcul", "BatchSimul", "TBatchSimul"),
    ("pvVCalcul", "EconomicEval", "TEcoEvaluation"),
    ("pvVCalcul", "P50_P90", "TP50_P90"),
    ("pvVCalcul", "Histogram", "THistogramme"),
    ("pvSimulPlot", "Histogram", "THistogramme"),
    ("pvCarbonBalance", "Custom_Fractions", "TEnergyMixSet"),
    ("pvCarbonBalance", "Custom_LCE_Definitions", "TEnergyMixSet"),
    ("pvSubArray", "WiringResistance", "TWiringResistance"),
    ("pvShdFTable", "SFTable", "TInterpole2D"),
    *(("pvMeteoTransp", "TransposTable_" + m, "TInterpole2D") for m in "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()),
    ("pvLoad", "HouseHoldUses", "THouseHoldUses"),
    ("pvLoad", "WaterUse", "TWaterUse"),
    ("pvLoad", "HourlyLoad", "THourlyParams"),
    ("pvHydrCircuit", "Fluide", "TFluide"),
    ("TEcoEvaluation", "HourlyTariff", "THourlyParams"),
    ("TEcoEvaluation", "HourlyCSVTariff", "TVarSimul"),
    ("TEcoEvaluation", "ConsumptionHourlyCSVTariff", "TVarSimul"),
    ("THourlyParams", "ParSimulH", "TVarSimul"),
    ("pvGridStorage", "ChargingPVFracParSim", "TParSimulSeries"),
    ("pvGridStorage", "ChargingPowerParSim", "TParSimulSeries"),
    ("pvGridStorage", "DischargingPowerParSim", "TParSimulSeries"),
    ("TParSimulSeries", "fVarSimul", "TVarSimul"),
}
PRIVATE_CLOSE = {
    **dict.fromkeys(("TBatchSimul", "TEnergyMixSet", "TP50_P90", "TPrintSettings", "TWiringResistance"), "EndTags"),
    "THouseHoldUses": "End of HouseHoldUses",
    "TWaterUse": "End of WaterUse",
    "TVarSimul": "End of VarSimul=",
    **{
        k: f"End of {k}"
        for k in (
            "TEcoEvaluation",
            "TFluide",
            "THistogramme",
            "THourlyParams",
            "TInterpole2D",
            "TParSimulSeries",
            "TPipe",
        )
    },
}
PAN_ALIASES = {"ISC": ("ISC", "Isc"), "MuISC": ("MuISC", "muISC")}
PAN_CANONICAL = {alias: name for name, aliases in PAN_ALIASES.items() for alias in aliases}
PAN_DIMENSIONS = {"Width": "LargApp", "Height": "LongApp"}
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
SUPPORTED_VERSIONS = NATIVE_TEXT_OR_SEED


def replace_value(line: str, value: str) -> str:
    """Preserve the tag spelling, spaces, indentation and exact line ending."""
    body = line.rstrip("\r\n")
    match = ASSIGNMENT.fullmatch(body)
    if not match:
        raise ValueError("Expected a component assignment")
    if LINE_BREAK.search(value):
        raise ValueError("A component value must not contain a line break")
    return body[:match.start(4)] + value + body[match.end(4):] + line[len(body):]


def replace_key(line: str, key: str) -> str:
    """Rename a selected assignment without changing its value or whitespace."""
    body = line.rstrip("\r\n")
    match = ASSIGNMENT.fullmatch(body)
    if not match or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValueError("Expected a component assignment and valid key")
    return body[:match.start(2)] + key + body[match.end(2):] + line[len(body):]


@dataclass
class ObjectBlock:
    path: str
    line: int
    object_type: str
    fields: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    end_line: int = 0

    def one(self, name: str) -> tuple[int, str]:
        values = self.fields.get(name, [])
        if len(values) != 1:
            loc = f"{self.object_type} at line {self.line}" + (f" ({self.path})" if self.path else "")
            occ = f"found {len(values)}" + (f", at lines {', '.join(str(i + 1) for i, _ in values)}" if values else "")
            raise ValueError(f"{name} must occur exactly once in {loc} ({occ})")
        return values[0]


@dataclass
class Profile(ObjectBlock):
    def points(self) -> list[list[float]]:
        def count(name: str) -> int:
            val = self.one(name)[1]
            if not re.fullmatch(r"[0-9]+", val):
                raise ValueError(f"{self.path}: {name} must be an integer")
            return int(val)

        capacity, effective = count("NPtsMax"), count("NPtsEff")
        if not 1 <= effective <= capacity <= MAX_POINTS:
            raise ValueError(f"{self.path}: inspection requires 1 <= NPtsEff <= NPtsMax <= {MAX_POINTS}")
        if {n for n in self.fields if n.startswith("Point_")} != {f"Point_{i}" for i in range(1, capacity + 1)}:
            raise ValueError(f"{self.path}: Point_N rows must match NPtsMax")
        pts = []
        for i in range(1, capacity + 1):
            raw = self.one(f"Point_{i}")[1].split(",")
            if len(raw) not in (2, 5):
                raise ValueError(f"{self.path}: invalid Point_{i}")
            try:
                vals = [float(v) for v in raw]
            except ValueError:
                raise ValueError(f"{self.path}: invalid Point_{i}") from None
            if not all(math.isfinite(v) for v in vals):
                raise ValueError(f"{self.path}: Point_{i} must be finite")
            if i <= effective:
                pts.append(vals[:2])
        return pts


def objects(text: str, *, include_private: bool = False) -> list[ObjectBlock]:
    """Keep each field in its owning object, including root and nested Flags."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "parse_pvobjects_rs"):
        raw_blocks = rs.parse_pvobjects_rs(text, include_private)
        return [
            (Profile if obj_type == "TCubicProfile" else ObjectBlock)(
                path, line_no, obj_type, fields, problems, end_line
            )
            for path, line_no, obj_type, end_line, problems, fields in raw_blocks
        ]
    stack: list[tuple[str, ObjectBlock]] = []
    result = []
    for index, line in enumerate(text.splitlines()):
        owner = stack[-1][1].object_type if stack else None
        closer = PRIVATE_CLOSE.get(owner)
        stripped = line.strip()
        if closer and (stripped == closer or (owner == "TVarSimul" and stripped.startswith(closer))):
            stack.pop()[1].end_line = index + 1
            continue
        end = OBJECT_CLOSE.fullmatch(line)
        if end:
            kind = OBJECT_CLOSE_ALIAS.get(end[1], end[1])
            if owner != kind:
                raise ValueError(f"Unmatched object closing tag at line {index + 1}")
            stack.pop()[1].end_line = index + 1
            continue
        match = ASSIGNMENT.fullmatch(line)
        if not match:
            continue
        name, value = match[2], match[4]
        pipe = (owner, name) == ("pvHydrCircuit", "Pipe") and value.isdecimal()
        private = pipe or ((owner, name, value) in PRIVATE_OPEN and (value != "TBatchSimul" or len(stack) == 1))
        if pipe:
            value = "TPipe"
        opens_object = (name.startswith("PVObject_") and re.fullmatch(r"pv\w+", value)) or value in ("TConverter", "TCubicProfile")
        if owner == "TBatchSimul" and (opens_object or private or (name, value) == ("BatchSimul", "TBatchSimul")):
            raise ValueError(f"Unclosed BatchSimul before line {index + 1}")
        if opens_object or private:
            if len(stack) >= 64:
                raise ValueError("Object nesting exceeds 64 supported levels")
            if stack and isinstance(stack[-1][1], Profile):
                stack[-1][1].problems.append("Nested objects inside curves are unsupported")
            path = "/".join([item[0] for item in stack[1:]] + [name]) if stack else ""
            block = (Profile if value == "TCubicProfile" else ObjectBlock)(path, index + 1, value)
            if not private or include_private:
                result.append(block)
            stack.append((name, block))
        elif stack:
            stack[-1][1].fields.setdefault(name, []).append((index, value))
    if stack:
        raise ValueError("Unclosed component object")
    return result


def root_block(text_or_lines: str | list[str], bounds: tuple[int, int] | None = None) -> ObjectBlock:
    """The top-level object of a text, or of lines[bounds[0]:bounds[1] + 1]."""
    lines = text_or_lines.splitlines(keepends=True) if isinstance(text_or_lines, str) else text_or_lines
    if bounds is not None:
        lines = lines[bounds[0]:bounds[1] + 1]
    root = next((block for block in objects("".join(lines)) if not block.path), None)
    if root is None:
        raise ValueError(f"{'Project file' if bounds is None else 'Section'} has no root PVObject block")
    return root


def has_object(lines, *object_types: str) -> bool:
    """Whether any line opens an object of one of `object_types`."""
    return any(
        (match := ASSIGNMENT.fullmatch(line.rstrip("\r\n")))
        and match[2].startswith("PVObject_") and match[4] in object_types
        for line in lines
    )


def profiles(text: str) -> list[Profile]:
    """Locate curves by their object path, never by flattened Point_N names."""
    return [block for block in objects(text) if isinstance(block, Profile)]


def pan_blocks(text: str) -> tuple[ObjectBlock, ObjectBlock]:
    blocks = objects(text)
    roots = [b for b in blocks if not b.path]
    commercial = [b for b in blocks if b.path == "PVObject_Commercial"]
    if len(roots) != 1 or roots[0].object_type != "pvModule":
        raise ValueError("Expected one root pvModule object")
    if len(commercial) != 1 or commercial[0].object_type != "pvCommercial":
        raise ValueError("Expected one direct PVObject_Commercial=pvCommercial")
    return roots[0], commercial[0]


def pan_validation_fields(text: str) -> dict[str, list[str]]:
    """Validate physical fields in root and identity/dimensions in commercial form."""
    root, commercial = pan_blocks(text)
    fields: dict[str, list[str]] = {}
    for key, values in root.fields.items():
        fields.setdefault(PAN_CANONICAL.get(key, key), []).extend(v for _, v in values)
    for key in ("Manufacturer", "Model", "Width", "Height", "Depth"):
        fields.pop(key, None)
        if key in commercial.fields:
            fields[key] = [v for _, v in commercial.fields[key]]
    return fields


validation_fields = pan_validation_fields


def direct_fields(lines, bounds):
    """Read only fields owned by a system/subarray, skipping nested objects."""
    fields, stack, in_unavail = {}, [], False
    for i in range(bounds[0] + 1, bounds[1]):
        line = lines[i].strip()
        if in_unavail:
            if line == "End of PVObject pvUnavail":
                in_unavail = False
            continue
        match = ASSIGNMENT.fullmatch(lines[i].rstrip("\r\n"))
        if line == "SystemUnavail=TUnavailability":
            in_unavail = True
        elif match and (
            match[2].startswith("PVObject_") and re.fullmatch(r"pv\w+", match[4])
            or match[2] != "Comment" and re.fullmatch(r"T[A-Z]\w*", match[4])
        ):
            stack.append(match[4])
        elif line.startswith("End of VarSimul="):
            if stack and stack[-1] == "TVarSimul":
                stack.pop()
        elif line.startswith("End of PVObject ") or line.startswith("End of T"):
            kind = OBJECT_CLOSE_ALIAS.get(
                line.removeprefix("End of PVObject ").removeprefix("End of "),
                line.removeprefix("End of PVObject ").removeprefix("End of "),
            )
            if not stack or stack.pop() != kind:
                raise ValueError("Unmatched nested object in generator configuration scope")
        elif line == "EndTags":
            if not stack:
                raise ValueError("Unmatched EndTags in generator configuration scope")
            stack.pop()
        elif match and not stack:
            fields.setdefault(match[2], []).append((i, match[4]))
    if stack or in_unavail:
        raise ValueError("Unclosed nested object in generator configuration scope")
    return fields


def one(fields, name, required=True):
    entries = fields.get(name, [])
    if len(entries) != 1:
        if not entries and not required:
            return None
        raise ValueError(f"{name} must occur exactly once in its owning object")
    return entries[0]


def finite(value, label, minimum=0, maximum=math.inf, positive=False):
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(number) or not minimum <= number <= maximum or (positive and number <= 0):
        raise ValueError(f"{label} is outside the supported range")
    return number


def _read_number(fields, name):
    raw = one(fields, name, False)
    if raw is None:
        return None
    try:
        value = float(raw[1])
    except ValueError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def read_flat_grid_system(
    lines: list[str],
    system: tuple[int, int] | None,
    *,
    feature_label: str,
    owned_fields: Iterable[str],
    load_storage_error: str,
    unknown_field_error: str,
    hex_flag_error: str,
    exclusive_system_fields: Iterable[str] = (),
) -> tuple[dict[str, list[tuple[int, str]]], int, int]:
    """Validate and parse a flat native 8.1.6 Grid pvSystem block for whole-system editors."""
    if system is None:
        raise ValueError("Require one owning native pvSystem")
    first = next((i for i, line in enumerate(lines[1:], 1) if line.strip().startswith("PVObject_")), len(lines) - 1)
    if one(direct_fields(lines, (0, first)), "Version")[1] not in NATIVE_TEXT:
        raise ValueError(f"{feature_label} requires variant Version={TEXT_LABEL}")
    if has_object(lines, "pvLoad", "pvGridStorage"):
        raise ValueError(load_storage_error)
    if any(line.strip().startswith("PVObject_") or line.strip() == "EndTags" for line in lines[system[0] + 1:system[1]]):
        raise ValueError("Require a flat native grid system")
    fields = direct_fields(lines, system)
    if set(fields) - {"Comment", "Flags", "SystemType", *owned_fields}:
        raise ValueError(unknown_field_error)
    for key in fields:
        one(fields, key)
    if one(fields, "SystemType")[1] != "Grid":
        raise ValueError(f"{feature_label} requires SystemType=Grid")
    index, raw = one(fields, "Flags")
    if not re.fullmatch(r"\$[0-9a-fA-F]{1,8}", raw):
        raise ValueError(hex_flag_error)
    for key in exclusive_system_fields:
        total = sum(m is not None and m[2] == key for line in lines for m in [ASSIGNMENT.fullmatch(line.rstrip("\r\n"))])
        if total != len(fields.get(key, [])):
            raise ValueError(f"Require {key} only in the owning system")
    return fields, index, int(raw[1:], 16)

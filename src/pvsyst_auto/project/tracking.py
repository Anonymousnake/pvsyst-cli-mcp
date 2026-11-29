"""Native tracking controls and in-place cross-orientation conversion (Fixed <-> Seasonal <-> Sheds <-> Tracker)."""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pvsyst_auto.components.editor import ASSIGNMENT, objects, replace_value, root_block
from pvsyst_auto.native.headless import strip_result_cache
from pvsyst_auto.project.circuit import inventory as grid_inventory
from pvsyst_auto.project.variant_updates import run_new_variant_transaction
from pvsyst_auto.validation import bounded_number as _finite
from pvsyst_auto.validation import NATIVE_TEXT, SYNTH_VERSION, TEXT_LABEL

STEP = Decimal("0.1")
RANGES = {"AxisAzim": (Decimal("-20"), Decimal("20")), "MinPhi": (Decimal("-60"), Decimal("-45")), "MaxPhi": (Decimal("45"), Decimal("60"))}
_SHARED_HEAD = ("Comment", "Version", "Flags", "NoOrient", "FieldType")
_SHARED_TAIL = ("UsesTiltAver", "UsesAzimAver", "UsesSlopeAver", "BTNoTrackers")
_SHELF = ("Pitch", "CollectorWidth", "InactiveBandWidth1", "InactiveBandWidth2")
_RECORD_FIELDS = {
    "UnlimTracking": _SHARED_HEAD + ("AxisAzim", "MinPhi", "MaxPhi", "UsesBacktracking", "UsesIrradOptimiz", *_SHELF, "NSheds", "UsesElectricalEffect", "FracShadingFactor", "NModInWidth", "CellWidth") + _SHARED_TAIL,
    "TrackHorizNSAxis": _SHARED_HEAD + ("AxisAzim", "MinPhi", "MaxPhi", "CentralGap", "PitchSlope", "UsesBacktracking", "PartialSystemInclObj", "UsesIrradOptimiz", "UsesWindStow", "WindStowSpeed", "WindStowPosition") + _SHELF + _SHARED_TAIL,
    "TrackTiltedAxis": _SHARED_HEAD + ("AxisTilt", "AxisAzim", "MinPhi", "MaxPhi", "CentralGap", "PitchSlope", "UsesBacktracking", "PartialSystemInclObj", "UsesIrradOptimiz", "UsesWindStow", "WindStowSpeed", "WindStowPosition") + _SHELF + _SHARED_TAIL,
    "TrackVertAxis": _SHARED_HEAD + ("FieldTilt", "AxisAzim", "MinAzim", "MaxAzim", "PartialSystemInclObj") + _SHARED_TAIL,
    "TrackSunShield": _SHARED_HEAD + ("AxisAzim", "MinTilt", "MaxTilt", "UsesBacktracking") + _SHELF + _SHARED_TAIL,
    "TrackHorizAxis": _SHARED_HEAD + ("AxisAzim", "MinTilt", "MaxTilt", "PitchSlope", "UsesBacktracking", "PartialSystemInclObj") + _SHELF + _SHARED_TAIL,
    "TrackTwoAxis": _SHARED_HEAD + ("AxisAzim", "MinAzim", "MaxAzim", "MinTilt", "MaxTilt", "PartialSystemInclObj") + _SHARED_TAIL,
    "TrackFrameNS": _SHARED_HEAD + ("AxisTilt", "AxisAzim", "MinTilt", "MaxTilt", "FrameMinPhi", "FrameMaxPhi", "UsesBacktracking", "PartialSystemInclObj") + _SHELF + _SHARED_TAIL,
    "TrackFrameEW": _SHARED_HEAD + ("AxisAzim", "MinPhi", "MaxPhi", "FrameMinTilt", "FrameMaxTilt", "UsesBacktracking", "PartialSystemInclObj") + _SHELF + _SHARED_TAIL,
}
WRITABLE = {
    "UnlimTracking": ("UsesElectricalEffect", "AxisAzim", "MinPhi", "MaxPhi", "UsesBacktracking", "UsesIrradOptimiz"),
    "TrackHorizNSAxis": ("AxisAzim", "MinPhi", "MaxPhi", "UsesBacktracking", "UsesIrradOptimiz", "UsesWindStow", "WindStowSpeed", "WindStowPosition", "CentralGap", "PitchSlope"),
    "TrackTiltedAxis": ("AxisAzim", "AxisTilt", "MinPhi", "MaxPhi", "UsesBacktracking", "UsesIrradOptimiz", "UsesWindStow", "WindStowSpeed", "WindStowPosition", "CentralGap", "PitchSlope"),
    "TrackVertAxis": ("AxisAzim", "FieldTilt", "MinAzim", "MaxAzim"),
    "TrackSunShield": ("AxisAzim", "MinTilt", "MaxTilt", "UsesBacktracking"),
    "TrackHorizAxis": ("AxisAzim", "MinTilt", "MaxTilt", "PitchSlope", "UsesBacktracking"),
    "TrackTwoAxis": ("AxisAzim", "MinAzim", "MaxAzim", "MinTilt", "MaxTilt"),
    "TrackFrameNS": ("AxisAzim", "AxisTilt", "MinTilt", "MaxTilt", "FrameMinPhi", "FrameMaxPhi", "UsesBacktracking"),
    "TrackFrameEW": ("AxisAzim", "MinPhi", "MaxPhi", "FrameMinTilt", "FrameMaxTilt", "UsesBacktracking"),
}
GENERIC_KEYS = {
    "axis_azimuth_deg": "AxisAzim", "axis_tilt_deg": "AxisTilt", "field_tilt_deg": "FieldTilt",
    "min_rotation_deg": "MinPhi", "max_rotation_deg": "MaxPhi", "min_azimuth_deg": "MinAzim", "max_azimuth_deg": "MaxAzim",
    "min_tilt_deg": "MinTilt", "max_tilt_deg": "MaxTilt", "frame_min_rotation_deg": "FrameMinPhi",
    "frame_max_rotation_deg": "FrameMaxPhi", "frame_min_tilt_deg": "FrameMinTilt", "frame_max_tilt_deg": "FrameMaxTilt",
    "central_gap_m": "CentralGap", "pitch_slope_deg": "PitchSlope", "wind_stow_position_deg": "WindStowPosition",
    "wind_stow_speed_mps": "WindStowSpeed", "backtracking": "UsesBacktracking", "irradiance_optimization": "UsesIrradOptimiz",
    "wind_stow": "UsesWindStow", "electrical_effect": "UsesElectricalEffect",
}
PAIRS = (("MinPhi", "MaxPhi"), ("MinAzim", "MaxAzim"), ("MinTilt", "MaxTilt"), ("FrameMinPhi", "FrameMaxPhi"), ("FrameMinTilt", "FrameMaxTilt"))
BOOLEAN_FIELDS = ("UsesBacktracking", "UsesIrradOptimiz", "UsesWindStow", "UsesElectricalEffect")
FALSE_FLAGS = ("UsesTiltAver", "UsesAzimAver", "UsesSlopeAver")
BT_NO_TRACKERS = "-1,-1,"
UNLIM_GEOMETRY = {"Pitch": Decimal("6.600"), "CollectorWidth": Decimal("3.000"), "InactiveBandWidth1": Decimal("0.020"), "InactiveBandWidth2": Decimal("0.020"), "CellWidth": Decimal("0.156"), "FracShadingFactor": Decimal("1.000")}
UNLIM_INTEGERS = {"NSheds": "10", "NModInWidth": "3"}
TARGET_TYPES = {"fixed": "FixedPlane", "seasonal": "SeasonalTilt", "sheds": "Sheds", "tracker_ns": "UnlimTracking", "tracker_2axis": "TrackTwoAxis", "dome": "Dome"}


def _decimal(text, label):
    try:
        value = Decimal(text.strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be a decimal number") from None
    if not value.is_finite():
        raise ValueError(f"{label} must be finite")
    return value


def _stepped(number, field):
    try:
        stepped = number.quantize(STEP)
    except (InvalidOperation, ArithmeticError):
        raise ValueError(f"{field} is outside the decimal range this adapter can step") from None
    if number != stepped:
        raise ValueError(f"{field} must use at most 0.1 steps")
    return number


def _angle(number, field):
    low, high = RANGES[field]
    if not low <= number <= high:
        raise ValueError(f"{field} must stay within {low}..{high}")
    return _stepped(number, field)


def _check_pairs(fieldtype, values, source):
    allowed = set(WRITABLE[fieldtype])
    for low, high in PAIRS:
        if low not in allowed and high not in allowed:
            continue
        lo = values.get(low) or (source.one(low)[1] if source is not None and low in _RECORD_FIELDS[fieldtype] else None)
        hi = values.get(high) or (source.one(high)[1] if source is not None and high in _RECORD_FIELDS[fieldtype] else None)
        if lo is None or hi is None:
            raise ValueError(f"{low} and {high} must both be readable to check their order")
        if not _decimal(lo, low) < _decimal(hi, high):
            raise ValueError(f"{low} must stay below {high}")


def render_control(field, value):
    """Render one requested control to its native token, or stop."""
    if field in BOOLEAN_FIELDS:
        if type(value) is not bool:
            raise ValueError(f"{field} must be a strict boolean")
        return "True" if value else "False"
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a strict finite number")
    number = _decimal(str(value), field)
    return f"{_angle(number, field) if field in RANGES else _stepped(number, field):.1f}"


def _check_source_numbers(block, fieldtype):
    for name in WRITABLE[fieldtype]:
        if name in BOOLEAN_FIELDS:
            if block.one(name)[1] not in ("True", "False"):
                raise ValueError(f"{name} must already be True or False in the source record")
        else:
            number = _decimal(block.one(name)[1], name)
            _angle(number, name) if name in RANGES else _stepped(number, name)


def tracking_values(tracking, fieldtype, source=None):
    """Check the declared controls for this record type and render exact native tokens."""
    if not isinstance(tracking, dict) or not tracking:
        raise ValueError("tracking must declare at least one control")
    allowed, values = WRITABLE[fieldtype], {}
    for key, value in tracking.items():
        if (field := GENERIC_KEYS.get(key)) is None:
            raise ValueError(f"Unknown tracking control: {key}")
        if field not in allowed:
            raise ValueError(f"{field} is not a control of a {fieldtype} record")
        values[field] = render_control(field, value)
    _check_pairs(fieldtype, values, source)
    return values


def _single_orient_record(lines):
    blocks = objects("".join(lines))
    records = [block for block in blocks if block.object_type == "pvOrient"]
    if len(records) != 1:
        raise ValueError("Requires exactly one pvOrient record")
    block = records[0]
    if block.path != "PVObject_" or not block.end_line:
        raise ValueError("pvOrient must be the complete directly owned record")
    return blocks, block


def orient_block(lines):
    """Return the one directly owned tracking record after checking every owned field."""
    blocks, block = _single_orient_record(lines)
    if block.one("Version")[1] not in NATIVE_TEXT or block.one("Flags")[1] != "$00":
        raise ValueError(f"pvOrient requires Version={TEXT_LABEL} and Flags=$00")
    if block.one("NoOrient")[1] != "1":
        raise ValueError("Only orientation 1 is supported")
    fieldtype = block.one("FieldType")[1]
    if fieldtype not in _RECORD_FIELDS:
        raise ValueError(f"Unsupported FieldType: {fieldtype}")
    own = _RECORD_FIELDS[fieldtype]
    if set(block.fields) != set(own):
        raise ValueError(f"{fieldtype} record fields do not match the recorded native shape")
    for name in own:
        block.one(name)
    writable = set(WRITABLE[fieldtype])
    if any(other is not block and (set(other.fields) & writable) for other in blocks):
        raise ValueError("Tracking controls must exist only in the owning pvOrient record")
    if fieldtype == "UnlimTracking":
        for name, expected in UNLIM_GEOMETRY.items():
            if _decimal(block.one(name)[1], name) != expected:
                raise ValueError(f"{name} must stay at its verified native value")
        for name, expected in UNLIM_INTEGERS.items():
            if block.one(name)[1] != expected:
                raise ValueError(f"{name} must stay at {expected}")
    for name in FALSE_FLAGS:
        if name in own and block.one(name)[1] != "False":
            raise ValueError(f"{name} must stay False")
    if block.one("BTNoTrackers")[1] != BT_NO_TRACKERS:
        raise ValueError(f"BTNoTrackers must stay {BT_NO_TRACKERS}")
    _check_source_numbers(block, fieldtype)
    _check_pairs(fieldtype, {}, block)
    return block


def _check_single_orient_subarray_strings(store, lines, sub_root):
    strings = sub_root.one("NStringCh")[1]
    if sub_root.one("NoOrientation")[1] != "1" or not strings.isdigit() or int(strings) < 1 or sub_root.one("NStrOrient1")[1] != strings:
        raise ValueError("Requires all strings on orientation 1 with NStrOrient1 equal to NStringCh")
    if any(k.startswith("NStrOrient") and k != "NStrOrient1" and sub_root.one(k)[1] != "0" for k in sub_root.fields):
        raise ValueError("Every other NStrOrient* must be zero")
    store._orientation_list(lines)
    store._require_no_geometry(lines)
    if any(block.object_type in ("pvLoad", "pvGridStorage") for block in objects("".join(lines))):
        raise ValueError("Load and storage objects are outside this batch")


def _require_scope(store, lines, arrays, system, *, main_flags=("$01900400",), system_flags=("$06000000",), sub_flags=("$019E1002",)):
    root = root_block(lines)
    if root.one("Version")[1] not in NATIVE_TEXT:
        raise ValueError(f"Requires a native {TEXT_LABEL} variant")
    flags = root.one("Flags")[1]
    if not re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", flags) or int(flags[1:], 16) != 0:
        raise ValueError("Root Flags must be 0")
    if system is None or len(arrays) != 1:
        raise ValueError("Requires one pvSystem and one subarray")
    sys_root = root_block(lines, system)
    if set(sys_root.fields) != {"Flags", "SystemType"}:
        raise ValueError("pvSystem must declare only Flags and SystemType for this batch")
    if sys_root.one("SystemType")[1] != "Grid" or sys_root.one("Flags")[1] not in system_flags:
        raise ValueError("Requires SystemType=Grid with the caller's verified system flag family")
    if (main := store._main_array(lines)) is None:
        raise ValueError("A pvMainArray section is required")
    main_root = root_block(lines, main)
    if main_root.one("Flags")[1] not in main_flags or main_root.one("Flags2")[1] != "$082A":
        raise ValueError("Main array requires the caller's verified flag family and Flags2=$082A")
    sub_root = root_block(lines, next(iter(arrays.values())))
    if sub_root.one("Version")[1] not in NATIVE_TEXT or sub_root.one("Flags")[1] not in sub_flags:
        raise ValueError(f"Subarray requires native {TEXT_LABEL} and the caller's verified flag family")
    if sub_root.one("Flags2")[1] != "$20":
        raise ValueError("Subarray requires the verified Flags2=$20")
    _check_single_orient_subarray_strings(store, lines, sub_root)
    if any(re.match(r"\s*(?:P50_P90|PVObject_Horizon)\s*=", line) for line in lines):
        raise ValueError("P50/P90 and saved horizon objects are outside this batch")
    if grid_inventory(lines, arrays)["counts_valid"] is not True:
        raise ValueError("Requires complete consistent native grid counts")


def create_tracking_variant(store, *, project, source_variant, new_variant, tracking,
                            dry_run=True, variant_name=None, add_utf8_bom=False):
    """Preview or create a NEW VC only; every other field and the source stay untouched."""
    def build(*, lines, **_):
        arrays, system = store._sections(lines)
        _require_scope(store, lines, arrays, system)
        block = orient_block(lines)
        fieldtype = block.one("FieldType")[1]
        values = tracking_values(tracking, fieldtype, block)
        candidate_lines = list(lines)
        for name, rendered in values.items():
            idx = block.one(name)[0]
            candidate_lines[idx] = replace_value(candidate_lines[idx], rendered)

        def verify(checked, _, res):
            checked_arrays, _ = store._sections(checked)
            verified = orient_block(checked)
            if verified.one("FieldType")[1] != fieldtype:
                raise ValueError("Candidate changed the tracked FieldType")
            if len(checked_arrays) != 1 or any(verified.one(n)[1] != r for n, r in values.items()):
                raise ValueError("Candidate did not keep the requested tracking controls")
            res.update(field_type=fieldtype, tracking=values)
            res["warnings"].extend([
                f"Only the declared owning {fieldtype} controls and optional root Comment change; unrequested geometry, controls, topology and source files stay inherited.",
                "Electrical effect is editable only where the native type owns that field. No tracking/backtracking/irradiance/shading model is computed; saving is not native consumption.",
            ])

        return {"candidate_lines": candidate_lines, "verify": verify}

    return run_new_variant_transaction(
        store, project=project, source_variant=source_variant, new_variant=new_variant,
        dry_run=dry_run, add_utf8_bom=add_utf8_bom, variant_name=variant_name, build=build,
        source_changed_error="Template changed while preparing the tracking variant",
    )


# --- Cross-orientation conversion ---

def _strip_block(lines: list[str], start_marker: str, end_marker: str) -> tuple[list[str], bool]:
    out, inside, removed = [], False, False
    for ln in lines:
        s = ln.strip()
        if not inside and s == start_marker:
            inside = removed = True
        elif inside:
            if s == end_marker:
                inside = False
        else:
            out.append(ln)
    return out, removed


def _empty_shading_lines(eol: str) -> list[str]:
    return [
        f"  PVObject_Ombrage=pvShading{eol}",
        f"    Comment=No shading scene defined{eol}",
        f"    Flags=$00080000{eol}",
        f"    Precision=1{eol}",
        f"  End of PVObject pvShading{eol}",
    ]


def _normalize_empty_shading(lines: list[str], *, eol: str) -> tuple[list[str], bool]:
    """Preserve an existing empty pvShading block or replace any 3D scene with canonical empty pvShading."""
    out = list(lines)
    s_idx = next((i for i, ln in enumerate(out) if ln.strip() == "PVObject_Ombrage=pvShading"), None)
    if s_idx is None:
        empty = _empty_shading_lines(eol)
        end_calc = next((i for i in range(len(out) - 1, -1, -1) if out[i].strip() == "End of PVObject pvVCalcul"), len(out))
        out[end_calc:end_calc] = [eol, *empty]
        return out, False
    e_idx = next((i for i in range(s_idx + 1, len(out)) if out[i].strip() == "End of PVObject pvShading"), None)
    if e_idx is None:
        raise ValueError("Unclosed PVObject_Ombrage=pvShading block")
    has_child = any(
        ln.strip().startswith("PVObject_") or "ListeObjets, list of=" in ln or "PVObject_ShdTable" in ln
        for ln in out[s_idx + 1:e_idx]
    )
    flag_vals = [
        m[4] for ln in out[s_idx + 1:e_idx]
        if (m := ASSIGNMENT.fullmatch(ln.rstrip("\r\n"))) is not None and m[2] == "Flags"
    ]
    if not has_child and len(flag_vals) == 1 and flag_vals[0] in ("$00", "$00020000", "$00080000"):
        return out, False
    out[s_idx:e_idx + 1] = _empty_shading_lines(eol)
    return out, True


def _norm_leaf_cabling(lines: list[str], sn) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Extract non-structural StringNode lines for emission and canonical cabling signature for comparison."""
    sn_indent_len = len(lines[sn.line - 1]) - len(lines[sn.line - 1].lstrip(" \t"))
    extras, canon, depth = [], [], 0
    for ln in lines[sn.line:sn.end_line - 1]:
        raw = ln.rstrip("\r\n")
        st = raw.strip()
        m = ASSIGNMENT.fullmatch(raw) if st else None
        key, val = (m[2], m[4]) if m is not None else (None, None)
        if depth == 0 and key in ("NElements", "SubArrayId", "SubArrayName"):
            continue
        if st:
            extras.append(raw[sn_indent_len:] if len(raw) > sn_indent_len and not raw[:sn_indent_len].strip() else "  " + st)
        entering = st.startswith("PVObject_") or st.endswith(("=Start", " Start;")) or val == "Start"
        leaving = st.startswith("End of ") or st == "EndTags" or st.endswith(("=End", " End;")) or val == "End"
        if leaving and depth > 0:
            depth -= 1
        if st:
            if m is not None:
                cval: Any = val
                if key == "Resistance" and (rm := re.fullmatch(r"([^\s]+)\s+m(?:\u03a9|\u2126)", val)):
                    try:
                        cval = ("mOhm", Decimal(rm[1]).normalize())
                    except InvalidOperation:
                        pass
                canon.append((depth, key, cval))
            else:
                canon.append((depth, " ".join(st.split())))
        if entering:
            depth += 1
    return tuple(extras), tuple(canon)


def _collapse_mixed_dome_mppt(lines: list[str], target_sids: set[int], *, eol: str) -> None:
    """Collapse exclusive InverterNode -> MPPTNode -> StringNode branches to InverterNode -> StringNode."""
    if not target_sids:
        return
    from pvsyst_auto.project.circuit_core import _walk, circuit_nodes

    roots = circuit_nodes(lines)
    replacements: list[tuple[int, int, list[str]]] = []
    seen_sids: set[int] = set()
    for root in roots:
        for node in _walk(root):
            if node.kind != "InverterNode":
                continue
            owner_raw = node.one("SubArrayId")
            if owner_raw in (None, "0", "-1"):
                for item in _walk(node):
                    if item is not node and (iraw := item.one("SubArrayId")) and iraw.isdigit() and int(iraw) in target_sids:
                        raise ValueError(f"Cannot collapse shared inverter branch for subarray {iraw} into mixed dome")
                continue
            if not owner_raw.isdigit() or int(owner_raw) not in target_sids:
                continue
            sid = int(owner_raw)
            seen_sids.add(sid)
            if not node.children:
                raise ValueError(f"Subarray {sid} InverterNode has no child nodes")
            if all(c.kind == "StringNode" for c in node.children):
                continue
            if any(c.kind != "MPPTNode" for c in node.children):
                raise ValueError(f"Subarray {sid} circuit topology cannot collapse cleanly into mixed dome")
            str_per_inv, leaf_extras, leaf_canon = 0, None, None
            for mppt in node.children:
                if mppt.one("SubArrayId") != owner_raw or not mppt.children or any(gc.kind != "StringNode" or gc.one("SubArrayId") != owner_raw for gc in mppt.children):
                    raise ValueError(f"Subarray {sid} MPPTNode structure cannot collapse cleanly into mixed dome")
                m_cnt = int(mppt.one("NElements", "1"))
                for sn in mppt.children:
                    extras, canon = _norm_leaf_cabling(lines, sn)
                    if leaf_canon is None:
                        leaf_canon, leaf_extras = canon, extras
                    elif canon != leaf_canon:
                        raise ValueError(f"Subarray {sid} leaf StringNode cabling definitions differ across MPPT branches and cannot collapse cleanly into mixed dome")
                str_per_inv += m_cnt * sum(int(sn.one("NElements", "1")) for sn in mppt.children)
            first_line = node.children[0].line - 1
            last_end = node.children[-1].end_line
            indent = lines[first_line][:len(lines[first_line]) - len(lines[first_line].lstrip(" \t"))]
            sub_name = node.one("SubArrayName") or node.children[0].one("SubArrayName") or "PV Array"
            replacements.append((first_line, last_end, [
                f"{indent}StringNode Start;{eol}",
                f"{indent}  NElements={str_per_inv}{eol}",
                f"{indent}  SubArrayId={sid}{eol}",
                f"{indent}  SubArrayName={sub_name}{eol}",
                *(f"{indent}{ex}{eol}" for ex in (leaf_extras or ())),
                f"{indent}StringNode End;{eol}",
            ]))
    if missing := target_sids - seen_sids:
        raise ValueError(f"Cannot locate exclusive InverterNode branch for subarray {sorted(missing)[0]}")
    for start_idx, end_idx, new_lines in sorted(replacements, key=lambda item: item[0], reverse=True):
        lines[start_idx:end_idx] = new_lines


def _rewrite_converted_subarrays(lines: list[str], *, target_type: str, eol: str) -> None:
    """Update subarray orientation bindings and mixed-orientation flags in-place."""
    spans, start = [], None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s == "PVObject_=pvSubArray":
            start = i
        elif s == "End of PVObject pvSubArray" and start is not None:
            spans.append((start, i))
            start = None
    if not spans:
        return
    blocks = []
    for s, e in spans:
        direct, depth = {}, 0
        for idx in range(s + 1, e):
            st = lines[idx].strip()
            if st.startswith("PVObject_") or st.endswith("=Start"):
                depth += 1
            elif st.startswith("End of ") or st == "EndTags" or st.endswith("=End"):
                depth = max(0, depth - 1)
            elif depth == 0 and (m := ASSIGNMENT.fullmatch(lines[idx].rstrip("\r\n"))):
                direct.setdefault(m[2], (idx, m[4]))
        blocks.append((s, e, direct))

    dual_split = (
        target_type == "dome"
        and len(blocks) == 2
        and all("NoOrientation2" not in d for _, _, d in blocks)
    )
    if target_type == "dome" and dual_split:
        s0, s1 = ((d.get("NStringCh") or (None, ""))[1] for _, _, d in blocks)
        m0, m1 = ((d.get("NModSerie") or (None, ""))[1] for _, _, d in blocks)
        if not s0.isdigit() or int(s0) < 1 or s0 != s1 or not m0.isdigit() or int(m0) < 1 or m0 != m1:
            raise ValueError("Converting 2 subarrays to dual-face dome requires equal NStringCh and NModSerie on front and back faces")
        for _, _, d in blocks:
            nso1 = (d.get("NStrOrient1") or (None, s0))[1]
            if nso1 != s0:
                raise ValueError("Dual-face dome conversion requires all subarray strings on its primary orientation")
    if target_type == "dome" and not dual_split:
        for _, _, d in blocks:
            ps_val = (d.get("PowerSharingInverterId") or (None, "-1"))[1]
            fl_raw = (d.get("Flags") or (None, ""))[1]
            has_ps_flag = bool(re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", fl_raw)) and bool(int(fl_raw[1:], 16) & 0x100)
            if ps_val != "-1" or has_ps_flag:
                raise ValueError(
                    "Converting power-sharing subarrays to mixed dome orientation is not supported; "
                    "disable power sharing or use a 2-subarray dual-face topology"
                )
            raw_str = (d.get("NStringCh") or (None, ""))[1]
            if not raw_str.isdigit() or int(raw_str) < 2 or int(raw_str) % 2 != 0:
                raise ValueError("Converting a subarray to mixed dome orientation requires an even string count >= 2")

    collapse_sids: set[int] = set()
    for sub_pos, (s, e, d) in reversed(list(enumerate(blocks))):
        mixed_target = target_type == "dome" and not dual_split
        oid1 = str(sub_pos + 1) if dual_split else "1"
        n_str_raw = (d.get("NStringCh") or (None, ""))[1]
        n_inv_raw = (d.get("NInverter") or (None, "1"))[1]
        n_mppt_raw = (d.get("NInvMPPT") or (None, "1"))[1]
        if "NoOrientation" in d:
            idx = d["NoOrientation"][0]
            lines[idx] = replace_value(lines[idx], oid1)
        fval = int(d["Flags"][1][1:], 16) if ("Flags" in d and re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", d["Flags"][1])) else None
        is_indep_mppt = (fval is not None and bool(fval & 0x400)) or (n_mppt_raw.isdigit() and int(n_mppt_raw) > 1)
        if mixed_target and is_indep_mppt:
            n_inv = int(n_inv_raw) if n_inv_raw.isdigit() else 1
            if n_inv < 1 or int(n_str_raw) % n_inv != 0:
                raise ValueError("Cannot collapse independent-MPPT subarray to mixed dome: NStringCh must be divisible by NInverter")
            if (sid_raw := (d.get("SubArrayId") or (None, str(sub_pos + 1)))[1]).isdigit():
                collapse_sids.add(int(sid_raw))
            old_mppt = int(n_mppt_raw) if n_mppt_raw.isdigit() else 1
            if "NInvMPPT" in d:
                lines[d["NInvMPPT"][0]] = replace_value(lines[d["NInvMPPT"][0]], "1")
            if "PNomAC_InMPPT" in d and old_mppt > n_inv and old_mppt % n_inv == 0:
                try:
                    p_old = float(d["PNomAC_InMPPT"][1])
                    lines[d["PNomAC_InMPPT"][0]] = replace_value(lines[d["PNomAC_InMPPT"][0]], f"{p_old * (old_mppt // n_inv):.2f}")
                except ValueError:
                    pass
        if fval is not None:
            fidx, fraw = d["Flags"]
            fval = ((fval | 0x40) & ~0x400) if mixed_target else (fval & ~0x40)
            lines[fidx] = replace_value(lines[fidx], f"${fval:0{max(2, len(fraw) - 1)}X}")
        had_orient2 = "NoOrientation2" in d
        if "Flags2" in d and re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", d["Flags2"][1]):
            f2idx, f2raw = d["Flags2"]
            f2val = int(f2raw[1:], 16)
            if mixed_target:
                f2val |= 0x1
            elif had_orient2:
                f2val &= ~0x1
            lines[f2idx] = replace_value(lines[f2idx], f"${f2val:0{max(2, len(f2raw) - 1)}X}")
        if "NStrOrient1" in d and n_str_raw.isdigit():
            lines[d["NStrOrient1"][0]] = replace_value(
                lines[d["NStrOrient1"][0]], str(int(n_str_raw) // 2) if mixed_target else n_str_raw
            )
        if mixed_target:
            if "NoOrientation2" in d:
                lines[d["NoOrientation2"][0]] = replace_value(lines[d["NoOrientation2"][0]], "2")
            elif "NoOrientation" in d:
                ins = d["NoOrientation"][0] + 1
                indent = lines[d["NoOrientation"][0]][:len(lines[d["NoOrientation"][0]]) - len(lines[d["NoOrientation"][0]].lstrip(" \t"))]
                lines.insert(ins, f"{indent}NoOrientation2=2{eol}")
        for idx in sorted((d[k][0] for k in (("NStrOrient2",) if mixed_target else ("NoOrientation2", "NStrOrient2")) if k in d), reverse=True):
            del lines[idx]
    _collapse_mixed_dome_mppt(lines, collapse_sids, eol=eol)


_q3 = lambda v: 0.0 if abs(round(v, 3)) < 1e-9 else round(v, 3)


def _build_orientation_block(target_type: str, params: dict[str, Any], *, eol: str, version: str = SYNTH_VERSION) -> tuple[list[str], dict[str, Any]]:
    from pvsyst_auto.project.synthesize import _fmt_angle

    ft = TARGET_TYPES[target_type]

    def _phi_pair(d_lo: float, d_hi: float, lo_lim: float, hi_lim: float) -> tuple[float, float]:
        r_lo = _finite(params.get("min_phi_deg", d_lo), "min_phi_deg", lo_lim, 0.0)
        r_hi = _finite(params.get("max_phi_deg", d_hi), "max_phi_deg", 0.0, hi_lim)
        q_lo, q_hi = _q3(r_lo), _q3(r_hi)
        if r_lo >= r_hi or q_lo >= q_hi:
            raise ValueError("min_phi_deg must be < max_phi_deg")
        return q_lo, q_hi
    if target_type == "dome":
        from pvsyst_auto.scene.dome import opposite_azimuth_deg
        tilt = _q3(_finite(params.get("tilt_deg", 10.0), "tilt_deg", 0.0, 90.0))
        if tilt <= 0.0:
            raise ValueError("tilt_deg must be positive (> 0..90) for dome")
        azim = _q3(_finite(params.get("azimuth_deg", 90.0), "azimuth_deg", -180.0, 180.0))
        slope = _q3(_finite(params.get("base_slope_deg", 0.0), "base_slope_deg", -45.0, 45.0))
        back_azim = _q3(opposite_azimuth_deg(azim))
        tail = ["    UsesTiltAver=False", "    UsesAzimAver=False", "    UsesSlopeAver=False", "    BTNoTrackers=-1,-1,"]
        def _dome_rec(oid: int, pair_oid: int, rft: str, raz: float, main: bool, lbl: str) -> list[str]:
            return [
                f"    PVObject_=pvDomeOrient{eol}", f"      Comment=Dome {lbl}, Tilt {_fmt_angle(tilt)}°, Azim. {_fmt_angle(raz)}°{eol}",
                f"      Version={version}{eol}", f"      Flags=$00{eol}", f"    NoOrient={oid}{eol}", f"    FieldType={rft}{eol}",
                f"    FieldTilt={_fmt_angle(tilt)}{eol}", f"    FieldAzim={_fmt_angle(raz)}{eol}", f"    BaseSlope={_fmt_angle(slope)}{eol}",
                *(ln + eol for ln in tail), f"    NoPairOrient={pair_oid}{eol}", f"    IsMainOrient={'True' if main else 'False'}{eol}",
                f"    End of TDomeOrientGroup{eol}",
            ]
        meta = {"field_type": ft, "tilt_deg": tilt, "azimuth_deg": azim, "back_azimuth_deg": back_azim, "base_slope_deg": slope}
        return [f"  Orientations, list of=2 TOrientGroup{eol}", eol, *_dome_rec(1, 2, "Dome", azim, True, "front face"),
                eol, *_dome_rec(2, 1, "DomeBackfaces", back_azim, False, "backface"), f"  End of Orientations{eol}"], meta
    if target_type == "fixed":
        tilt = _q3(_finite(params.get("tilt_deg", 25.0), "tilt_deg", 0.0, 90.0))
        azim = _q3(_finite(params.get("azimuth_deg", 0.0), "azimuth_deg", -180.0, 180.0))
        slope = _q3(_finite(params.get("base_slope_deg", 0.0), "base_slope_deg", -45.0, 45.0))
        comment = f"Fixed, Tilt {_fmt_angle(tilt)}°, Azim. {_fmt_angle(azim)}°"
        body = [f"    FieldType={ft}", f"    FieldTilt={_fmt_angle(tilt)}", f"    FieldAzim={_fmt_angle(azim)}", f"    BaseSlope={_fmt_angle(slope)}"]
        meta = {"field_type": ft, "tilt_deg": tilt, "azimuth_deg": azim, "base_slope_deg": slope}
    elif target_type == "seasonal":
        s_tilt = _q3(_finite(params.get("summer_tilt_deg", 15.0), "summer_tilt_deg", 0.0, 90.0))
        w_tilt = _q3(_finite(params.get("winter_tilt_deg", 45.0), "winter_tilt_deg", 0.0, 90.0))
        azim = _q3(_finite(params.get("azimuth_deg", 0.0), "azimuth_deg", -180.0, 180.0))
        w_months = params.get("winter_months", [1, 2, 3, 10, 11, 12])
        if not isinstance(w_months, list) or not w_months or any(type(m) is not int or not 1 <= m <= 12 for m in w_months):
            raise ValueError("winter_months must be a non-empty list of month integers in 1..12")
        mask = sum(1 << (m - 1) for m in set(w_months))
        comment = f"Seasonal, Summer {_fmt_angle(s_tilt)}° / Winter {_fmt_angle(w_tilt)}°, Azim. {_fmt_angle(azim)}°"
        body = [f"    FieldType={ft}", "    FieldTilt=0.0", f"    FieldAzim={_fmt_angle(azim)}", f"    SummerTilt={_fmt_angle(s_tilt)}", f"    WinterTilt={_fmt_angle(w_tilt)}", f"    WinterMonths=${mask:04X}"]
        meta = {"field_type": ft, "summer_tilt_deg": s_tilt, "winter_tilt_deg": w_tilt, "azimuth_deg": azim, "winter_months": sorted(set(w_months))}
    elif target_type == "sheds":
        tilt = _q3(_finite(params.get("tilt_deg", 20.0), "tilt_deg", 0.0, 90.0))
        azim = _q3(_finite(params.get("azimuth_deg", 0.0), "azimuth_deg", -180.0, 180.0))
        pitch = _finite(params.get("pitch_m", 10.0), "pitch_m", 0.5, 200.0)
        width = _finite(params.get("collector_width_m", 4.5), "collector_width_m", 0.2, pitch - 0.05)
        n_sheds = params.get("shed_count", 10)
        if type(n_sheds) is not int or not 1 <= n_sheds <= 1000:
            raise ValueError("shed_count must be an integer in 1..1000")
        comment = f"Unlimited Sheds, Tilt {_fmt_angle(tilt)}°, Pitch {pitch:.1f}m"
        body = [f"    FieldType={ft}", f"    FieldTilt={_fmt_angle(tilt)}", f"    FieldAzim={_fmt_angle(azim)}", f"    Pitch={pitch:.3f}", f"    CollectorWidth={width:.3f}",
                "    InactiveBandWidth1=0.020", "    InactiveBandWidth2=0.020", f"    NSheds={n_sheds}", "    UsesElectricalEffect=False", "    FracShadingFactor=1.000", "    NModInWidth=4", "    CellWidth=0.156"]
        meta = {"field_type": ft, "tilt_deg": tilt, "azimuth_deg": azim, "pitch_m": pitch, "collector_width_m": width, "shed_count": n_sheds}
    elif target_type == "tracker_ns":
        axis_az = _q3(_finite(params.get("axis_azimuth_deg", 0.0), "axis_azimuth_deg", -180.0, 180.0))
        min_phi, max_phi = _phi_pair(-60.0, 60.0, -90.0, 90.0)
        pitch = _finite(params.get("pitch_m", 6.0), "pitch_m", 0.5, 200.0)
        width = _finite(params.get("collector_width_m", 2.3), "collector_width_m", 0.2, pitch - 0.05)
        bt = params.get("backtracking", True)
        if type(bt) is not bool:
            raise ValueError("backtracking must be a strict boolean")
        comment = f"Horizontal N-S Axis Tracker, Phi {min_phi:.0f}°..{max_phi:.0f}°"
        body = [f"    FieldType={ft}", f"    AxisAzim={_fmt_angle(axis_az)}", f"    MinPhi={_fmt_angle(min_phi)}", f"    MaxPhi={_fmt_angle(max_phi)}", f"    UsesBacktracking={'True' if bt else 'False'}", "    UsesIrradOptimiz=False",
                f"    Pitch={pitch:.3f}", f"    CollectorWidth={width:.3f}", "    InactiveBandWidth1=0.020", "    InactiveBandWidth2=0.020", "    NSheds=10", "    UsesElectricalEffect=False", "    FracShadingFactor=1.000", "    NModInWidth=2", "    CellWidth=0.156"]
        meta = {"field_type": ft, "axis_azimuth_deg": axis_az, "min_phi_deg": min_phi, "max_phi_deg": max_phi, "pitch_m": pitch, "collector_width_m": width, "backtracking": bt}
    else:
        axis_az = _q3(_finite(params.get("axis_azimuth_deg", 0.0), "axis_azimuth_deg", -180.0, 180.0))
        min_phi, max_phi = _phi_pair(-120.0, 120.0, -180.0, 180.0)
        raw_min_tilt = _finite(params.get("min_tilt_deg", 10.0), "min_tilt_deg", 0.0, 85.0)
        raw_max_tilt = _finite(params.get("max_tilt_deg", 80.0), "max_tilt_deg", 0.0, 90.0)
        if raw_max_tilt < raw_min_tilt + 1.0 - 1e-12:
            raise ValueError("max_tilt_deg must be >= min_tilt_deg + 1.0")
        min_tilt, max_tilt = _q3(raw_min_tilt), _q3(raw_max_tilt)
        if max_tilt < min_tilt + 1.0 - 1e-9:
            raise ValueError("max_tilt_deg must be >= min_tilt_deg + 1.0")
        comment = f"Two-Axis Tracker, Tilt {min_tilt:.0f}°..{max_tilt:.0f}°, Azim {min_phi:.0f}°..{max_phi:.0f}°"
        body = [f"    FieldType={ft}", f"    AxisAzim={_fmt_angle(axis_az)}", f"    MinAzim={_fmt_angle(min_phi)}", f"    MaxAzim={_fmt_angle(max_phi)}", f"    MinTilt={_fmt_angle(min_tilt)}", f"    MaxTilt={_fmt_angle(max_tilt)}"]
        meta = {"field_type": ft, "axis_azimuth_deg": axis_az, "min_tilt_deg": min_tilt, "max_tilt_deg": max_tilt, "min_phi_deg": min_phi, "max_phi_deg": max_phi}
    body.extend(["    UsesTiltAver=False", "    UsesAzimAver=False", "    UsesSlopeAver=False", "    BTNoTrackers=-1,-1,"])
    return [f"  Orientations, list of=1 TOrientGroup{eol}", eol, f"    PVObject_=pvOrient{eol}", f"      Comment={comment}{eol}", f"      Version={version}{eol}", f"      Flags=$00{eol}", f"    NoOrient=1{eol}", *[ln + eol for ln in body], f"    End of TOrientGroup{eol}", f"  End of Orientations{eol}"], meta


def _splice_shading_block(lines: list[str], shading_lines: list[str], *, eol: str) -> tuple[list[str], bool]:
    """Replace any existing pvShading block (or insert before pvVCalcul end) and report whether a prior 3D block existed."""
    out = list(lines)
    new_block = [f"{ln}{eol}" for ln in shading_lines]
    s_idx = next((i for i, ln in enumerate(out) if ln.strip() == "PVObject_Ombrage=pvShading"), None)
    if s_idx is None:
        end_calc = next((i for i in range(len(out) - 1, -1, -1) if out[i].strip() == "End of PVObject pvVCalcul"), len(out))
        out[end_calc:end_calc] = [eol, *new_block]
        return out, False
    e_idx = next((i for i in range(s_idx + 1, len(out)) if out[i].strip() == "End of PVObject pvShading"), None)
    if e_idx is None:
        raise ValueError("Unclosed PVObject_Ombrage=pvShading block")
    had_3d = any(ln.strip().startswith("PVObject_") or "ListeObjets, list of=" in ln or "PVObject_ShdTable" in ln for ln in out[s_idx + 1:e_idx])
    out[s_idx:e_idx + 1] = new_block
    return out, had_3d


def _dome_face_module_totals(sub_blocks: list) -> tuple[int, int, int | None, list[str]]:
    """Compute electrical module totals on front/back dome faces and collect subarray PAN names."""
    _blk = lambda blk, k, default="": blk.one(k)[1] if k in blk.fields else default
    front_mods, back_mods, first_series, pan_names = 0, 0, None, []
    for sb in sub_blocks:
        ns_raw, sc_raw = _blk(sb, "NModSerie"), _blk(sb, "NStringCh")
        if not ns_raw.isascii() or not ns_raw.isdigit() or int(ns_raw) < 1 or not sc_raw.isascii() or not sc_raw.isdigit() or int(sc_raw) < 1:
            raise ValueError("Converting to dome orientation requires explicit positive NModSerie and NStringCh counts")
        ns, sc = int(ns_raw), int(sc_raw)
        if first_series is None:
            first_series = ns
        pan_names.append(_blk(sb, "PVModule").strip())
        o1 = _blk(sb, "NoOrientation")
        if "NoOrientation2" in sb.fields:
            o2, nso1_raw = _blk(sb, "NoOrientation2"), _blk(sb, "NStrOrient1")
            if not nso1_raw.isascii() or not nso1_raw.isdigit() or not 1 <= int(nso1_raw) < sc:
                raise ValueError("Mixed dome subarray requires positive NStrOrient1 < NStringCh")
            nso1 = int(nso1_raw)
            if (o1, o2) == ("1", "2"):
                front_mods, back_mods = front_mods + ns * nso1, back_mods + ns * (sc - nso1)
            elif (o1, o2) == ("2", "1"):
                front_mods, back_mods = front_mods + ns * (sc - nso1), back_mods + ns * nso1
            else:
                raise ValueError("Mixed dome subarray must reference NoOrientation=1 and NoOrientation2=2")
        elif o1 == "1":
            front_mods += ns * sc
        elif o1 == "2":
            back_mods += ns * sc
        else:
            raise ValueError("Dome subarray must bind to NoOrientation=1 or NoOrientation=2")
    if front_mods < 1 or front_mods != back_mods:
        raise ValueError(f"Dome conversion requires balanced front/back module counts (front={front_mods}, back={back_mods})")
    return front_mods, back_mods, first_series, pan_names


def _attach_dome_shading(
    lines: list[str], *, params: dict[str, Any], meta: dict[str, Any], eol: str, store: Any = None,
) -> tuple[list[str], bool]:
    """Preserve or synthesize the paired 3D pvShdArrayDome shading scene required for native dome conversion."""
    from pvsyst_auto.project.template import _resolve_pan_module_dimensions
    from pvsyst_auto.scene.dome import dome_footprint_depth_m, synthesize_ground_dome_shading, validate_dome_shading_scene

    _blk = lambda blk, k, default="": blk.one(k)[1] if k in blk.fields else default
    parsed = objects("".join(lines))
    sub_blocks = [b for b in parsed if b.object_type == "pvSubArray"]
    if not sub_blocks:
        raise ValueError("Converting to dome orientation requires at least one pvSubArray")
    face_mods, _, first_series, pan_names = _dome_face_module_totals(sub_blocks)
    shd_root = next((b for b in parsed if b.path == "PVObject_Ombrage"), None)
    shd_flags_raw = _blk(shd_root, "Flags") if shd_root is not None else ""
    shd_has_partition = bool(re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", shd_flags_raw) and (int(shd_flags_raw[1:], 16) & 0x200))
    shd_objs = [b for b in parsed if re.fullmatch(r"PVObject_Ombrage/PVObject_[1-9][0-9]*", b.path)]
    dome_shds = [b for b in shd_objs if b.object_type == "pvShdArrayDome"]
    other_shds = [b for b in shd_objs if b.object_type != "pvShdArrayDome"]
    geom_overrides = {"pitch_m", "shed_count", "collector_width_m", "module_rows", "module_columns", "top_spacing_m", "module_width_m", "module_length_m"}
    pairs: list[dict[str, Any]] = []
    if dome_shds:
        pairs, all_angles_match = validate_dome_shading_scene(shd_objs, face_mods=face_mods, meta=meta)
        if all_angles_match and not (geom_overrides & set(params)):
            return lines, False
        is_default_single = len(pairs) == 1 and not other_shds and pairs[0]["exact_default_single"] and not shd_has_partition
        if not is_default_single:
            raise ValueError("Cannot rebuild existing multi-pair, positioned, custom-spaced, or obstacle-bearing dome 3D scene while retaining site geometry")
    elif other_shds:
        if any(b.object_type in ("pvShdGenObject", "pvShdElemObject", "pvShdGround", "pvShdArrayTable", "pvShdArrayTracking") for b in other_shds) or len(other_shds) > 1:
            raise ValueError("Cannot convert a 3D scene with obstacles, terrain, or placed tables directly into a default flat dome scene")

    mw, ml = params.get("module_width_m"), params.get("module_length_m")
    mod_name: str | None = None
    if (mw is not None) != (ml is not None):
        raise ValueError("Provide both module_width_m and module_length_m together for dome conversion")
    if mw is not None and ml is not None:
        mw = _finite(mw, "module_width_m", 0.1, 100.0)
        ml = _finite(ml, "module_length_m", 0.1, 100.0)
    else:
        resolved_pans, unresolved = [], []
        for pname in pan_names:
            pan_dims = _resolve_pan_module_dimensions(store, pname) if (pname and store is not None) else None
            if pan_dims is None:
                unresolved.append(pname or "<missing>")
            else:
                resolved_pans.append((pan_dims["width_m"], pan_dims["length_m"], pan_dims["model_name"] or Path(pname).stem))
        if unresolved:
            raise ValueError(f"Converting to dome orientation requires resolvable module geometry for every subarray ({', '.join(unresolved)})")
        w0, l0, mod_name = resolved_pans[0]
        if any(abs(w - w0) > 1e-3 or abs(l - l0) > 1e-3 for w, l, _ in resolved_pans[1:]):
            raise ValueError("Dual-face dome conversion requires matching PAN module dimensions across subarrays (or explicit module_width_m/module_length_m)")
        if dome_shds:
            p0 = pairs[0]
            rebuilt_long = round(p0["n_cols"] * w0 + max(0, p0["n_cols"] - 1) * 0.02, 6)
            rebuilt_larg = round(p0["n_rows"] * l0 + max(0, p0["n_rows"] - 1) * 0.02, 6)
            if (p0["pan_name"] != mod_name or p0["pan_name_b"] != mod_name
                    or abs(p0["mw"] - round(w0, 3)) > 1e-6 or abs(p0["ml"] - round(l0, 3)) > 1e-6
                    or abs(p0["mw_b"] - round(w0, 3)) > 1e-6 or abs(p0["ml_b"] - round(l0, 3)) > 1e-6
                    or abs(p0["long_shed"] - rebuilt_long) > 1e-6 or abs(p0["long_shed_b"] - rebuilt_long) > 1e-6
                    or abs(p0["larg_shed"] - rebuilt_larg) > 1e-6 or abs(p0["larg_shed_b"] - rebuilt_larg) > 1e-6):
                raise ValueError("Cannot rebuild existing dome 3D scene without altering stored module identity or shed dimensions")
        mw, ml = w0, l0
    if mod_name is None:
        mod_name = pairs[0]["pan_name"] if dome_shds else (Path(pan_names[0]).stem if pan_names and pan_names[0] else "Module")

    n_rows_raw = params.get("module_rows")
    if n_rows_raw is not None:
        if type(n_rows_raw) is not int or n_rows_raw < 1:
            raise ValueError("module_rows must be a positive integer")
        n_rows = n_rows_raw
    elif dome_shds:
        n_rows = pairs[0]["n_rows"]
    else:
        n_rows = 1
    top_gap = _finite(params.get("top_spacing_m", pairs[0]["top_gap"] if dome_shds else 0.2), "top_spacing_m", 0.0, 100.0)
    larg_shed = n_rows * ml + max(0, n_rows - 1) * 0.02
    if params.get("collector_width_m") is not None:
        cw = _finite(params["collector_width_m"], "collector_width_m", 0.1, 100.0)
        if abs(cw - larg_shed) > 1e-3:
            raise ValueError(f"collector_width_m ({cw:.3f}) disagrees with the 3D dome chord width ({larg_shed:.3f})")

    if face_mods % n_rows != 0:
        raise ValueError(f"Per-face module count ({face_mods}) is not divisible by module_rows ({n_rows})")
    cols_total = face_mods // n_rows
    sc_in, mc_in = params.get("shed_count"), params.get("module_columns")
    if sc_in is not None and (type(sc_in) is not int or not 1 <= sc_in <= 1000):
        raise ValueError("shed_count must be an integer in 1..1000")
    if mc_in is not None and (type(mc_in) is not int or mc_in < 1):
        raise ValueError("module_columns must be a positive integer")
    if sc_in is not None and mc_in is not None:
        n_sheds, n_cols = sc_in, mc_in
    elif sc_in is not None:
        if cols_total % sc_in != 0:
            raise ValueError(f"Per-face module grid ({cols_total} columns total) cannot split cleanly across shed_count={sc_in}")
        n_sheds, n_cols = sc_in, cols_total // sc_in
    elif mc_in is not None:
        if cols_total % mc_in != 0 or (cols_total // mc_in) > 1000:
            raise ValueError(f"Per-face module grid ({cols_total} columns total) cannot split cleanly across module_columns={mc_in}")
        n_sheds, n_cols = cols_total // mc_in, mc_in
    elif dome_shds and n_rows == pairs[0]["n_rows"]:
        n_sheds, n_cols = pairs[0]["n_elems"], pairs[0]["n_cols"]
    elif dome_shds and cols_total % pairs[0]["n_cols"] == 0 and (cols_total // pairs[0]["n_cols"]) <= 1000:
        n_sheds, n_cols = cols_total // pairs[0]["n_cols"], pairs[0]["n_cols"]
    elif dome_shds and cols_total % pairs[0]["n_elems"] == 0:
        n_sheds, n_cols = pairs[0]["n_elems"], cols_total // pairs[0]["n_elems"]
    elif first_series and cols_total % first_series == 0 and (cols_total // first_series) <= 1000:
        n_sheds, n_cols = cols_total // first_series, first_series
    else:
        n_sheds = next(d for d in range(min(10, cols_total), 0, -1) if cols_total % d == 0)
        n_cols = cols_total // n_sheds
    if n_sheds * n_rows * n_cols != face_mods:
        raise ValueError(f"Synthesized dome 3D count per face ({n_sheds * n_rows * n_cols}) disagrees with electrical design ({face_mods})")

    footprint = dome_footprint_depth_m(larg_shed, meta["tilt_deg"], top_gap)
    if params.get("pitch_m") is not None:
        pitch = _finite(params["pitch_m"], "pitch_m", 0.1, 500.0)
    elif dome_shds:
        if pairs[0]["pitch_ns"] <= footprint:
            raise ValueError(f"Existing dome PitchNS ({pairs[0]['pitch_ns']:.3f} m) cannot accommodate the new dome footprint depth ({footprint:.3f} m); pass an explicit pitch_m")
        pitch = pairs[0]["pitch_ns"]
    else:
        pitch = max(round(footprint + 1.0, 2), round(footprint * 1.25, 2))
    dome_shading = synthesize_ground_dome_shading(
        shed_count=n_sheds, pitch_m=pitch, tilt_deg=meta["tilt_deg"], azimuth_deg=meta["azimuth_deg"],
        base_slope_deg=meta["base_slope_deg"], top_spacing_m=top_gap,
        module_rows=n_rows, module_columns=n_cols, module_width_m=mw, module_length_m=ml,
        module_name=mod_name, origin=(0.0, 0.0, 0.5),
    )
    return _splice_shading_block(lines, dome_shading, eol=eol)


def _update_root_flags(lines: list[str], *, clear_mask: int, set_mask: int = 0) -> None:
    root = root_block(lines)
    if "Flags" in root.fields:
        f_idx, f_val = root.one("Flags")
        if m := re.fullmatch(r"\$([0-9A-Fa-f]{1,8})", f_val):
            lines[f_idx] = replace_value(lines[f_idx], f"${(int(m[1], 16) & ~clear_mask) | set_mask:08X}")


def convert_orientation_lines(
    lines: list[str], *, target_type: str, params: dict[str, Any] | None = None, store: Any = None,
) -> tuple[list[str], dict[str, Any]]:
    """Replace the Orientations list of a variant with a new orientation type, managing 3D shading scenes."""
    if target_type not in TARGET_TYPES:
        raise ValueError(f"target_type must be one of {sorted(TARGET_TYPES)}")
    objects("".join(lines))
    eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    start = next((i for i, ln in enumerate(lines) if ln.strip().startswith("Orientations, list of=")), None)
    end = next((i for i, ln in enumerate(lines) if ln.strip() in ("End of Orientations", "End of List Orientations")), None)
    if start is None or end is None or start >= end:
        raise ValueError("Variant does not contain a complete Orientations list")
    prior_types = [ln.strip().split("=", 1)[1] for ln in lines[start:end + 1] if ln.strip().startswith("FieldType=")]
    p_dict = params or {}
    new_block, meta = _build_orientation_block(target_type, p_dict, eol=eol)
    cand = list(lines[:start]) + new_block + list(lines[end + 1:])
    cand, removed_ml = _strip_block(cand, "PVObject_ModuleLayout=pvModuleLayout", "End of PVObject pvModuleLayout")
    cand, _ = strip_result_cache(cand)
    _rewrite_converted_subarrays(cand, target_type=target_type, eol=eol)
    if target_type == "dome":
        cand, removed_3d = _attach_dome_shading(cand, params=p_dict, meta=meta, eol=eol, store=store)
        _update_root_flags(cand, clear_mask=0x00000C40, set_mask=0x00000001)
    else:
        cand, removed_3d = _normalize_empty_shading(cand, eol=eol)
        if removed_3d or removed_ml:
            _update_root_flags(cand, clear_mask=0x00000C41)
    return cand, {"previous_field_types": prior_types, "target_type": target_type, "converted": meta, "stripped_3d_shading": removed_3d, "stripped_module_layout": removed_ml}


def convert_orientation(store, *, project: str, source_variant: str, new_variant: str, target_type: str,
                        params: dict[str, Any] | None = None, dry_run: bool = True, variant_name: str | None = None,
                        add_utf8_bom: bool = False) -> dict[str, Any]:
    """Create a new variant converting an existing variant's orientation type in-place."""
    def preflight():
        if target_type not in TARGET_TYPES:
            raise ValueError(f"target_type must be one of {sorted(TARGET_TYPES)}")

    def build(*, lines, **_):
        candidate_lines, summary = convert_orientation_lines(lines, target_type=target_type, params=params or {}, store=store)

        def verify(checked, _, res):
            from pvsyst_auto.project.circuit_branches import validate_structure_lines
            from pvsyst_auto.scene.dome import opposite_azimuth_deg, validate_dome_shading_scene

            parsed = objects("".join(checked))
            root = root_block(checked)
            r_flags_raw = root.one("Flags")[1] if "Flags" in root.fields else ""
            if not re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", r_flags_raw):
                raise ValueError("Converted variant has invalid root Flags")
            r_flags = int(r_flags_raw[1:], 16)
            if target_type == "dome":
                dome_orients = [b for b in parsed if b.object_type == "pvDomeOrient"]
                if len(dome_orients) != 2:
                    raise ValueError("Converted dome variant lacks paired pvDomeOrient blocks")
                if not (r_flags & 0x00000001) or (r_flags & 0x00000C40):
                    raise ValueError("Converted dome variant root Flags failed shading bit verification")
                _ob = lambda blk, k: blk.one(k)[1]
                main_ori = next((b for b in dome_orients if _ob(b, "NoOrient") == "1" and _ob(b, "IsMainOrient") == "True" and _ob(b, "FieldType") == "Dome"), None)
                back_ori = next((b for b in dome_orients if _ob(b, "NoOrient") == "2" and _ob(b, "IsMainOrient") == "False" and _ob(b, "FieldType") == "DomeBackfaces"), None)
                if main_ori is None or back_ori is None:
                    raise ValueError("Converted dome variant pvDomeOrient blocks have invalid NoOrient/IsMainOrient/FieldType")
                m_tilt, m_az, m_slope = float(_ob(main_ori, "FieldTilt")), float(_ob(main_ori, "FieldAzim")), float(_ob(main_ori, "BaseSlope"))
                b_tilt, b_az, b_slope = float(_ob(back_ori, "FieldTilt")), float(_ob(back_ori, "FieldAzim")), float(_ob(back_ori, "BaseSlope"))
                if abs(b_tilt - m_tilt) > 1e-6 or abs(b_slope - m_slope) > 1e-6 or abs(b_az - _q3(opposite_azimuth_deg(m_az))) > 1e-3:
                    raise ValueError("Converted dome variant front/back pvDomeOrient angles disagree")
                sub_blocks = [b for b in parsed if b.object_type == "pvSubArray"]
                face_mods, _, _, _ = _dome_face_module_totals(sub_blocks)
                shd_objs = [b for b in parsed if re.fullmatch(r"PVObject_Ombrage/PVObject_[1-9][0-9]*", b.path)]
                _, angles_ok = validate_dome_shading_scene(
                    shd_objs, face_mods=face_mods, meta={"tilt_deg": m_tilt, "azimuth_deg": m_az, "base_slope_deg": m_slope},
                )
                if not angles_ok:
                    raise ValueError("Converted dome variant pvShdArrayDome angles disagree with pvDomeOrient target angles")
            else:
                if not [b for b in parsed if b.object_type == "pvOrient"]:
                    raise ValueError("Converted variant lost its pvOrient block")
                if (summary["stripped_3d_shading"] or summary["stripped_module_layout"]) and (r_flags & 0x00000C41):
                    raise ValueError("Converted non-dome variant retained stale root shading/layout Flags")
            val = validate_structure_lines(store, checked)
            if val["valid"] is not True:
                raise ValueError(
                    "Converted variant failed structural validation: "
                    + "; ".join(val["issues"] + val["unchecked_checks"])
                )
            res["orientation_conversion"] = summary

        return {"candidate_lines": candidate_lines, "verify": verify}

    return run_new_variant_transaction(
        store, project=project, source_variant=source_variant, new_variant=new_variant,
        dry_run=dry_run, add_utf8_bom=add_utf8_bom, variant_name=variant_name, preflight=preflight, build=build,
        source_changed_error="Source variant changed before orientation conversion",
        write_failure_warning="New variant may contain a partial artifact; original source is preserved.",
    )

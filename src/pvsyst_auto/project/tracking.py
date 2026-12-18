"""Native tracking controls and in-place cross-orientation conversion (Fixed <-> Seasonal <-> Sheds <-> Tracker)."""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pvsyst_auto.pvobject import ASSIGNMENT, objects, replace_value, root_block
from pvsyst_auto.native.variant_cache import strip_result_cache
from pvsyst_auto.project._tracking_dome import (
    TARGET_TYPES,
    _attach_dome_shading,
    _build_orientation_block,
    _collapse_mixed_dome_mppt,
    _dome_face_module_totals,
    _empty_shading_lines,
    _norm_leaf_cabling,
    _normalize_empty_shading,
    _q3,
    _rewrite_converted_subarrays,
    _splice_shading_block,
    _strip_block,
)
from pvsyst_auto.project.circuit import inventory as grid_inventory
from pvsyst_auto.project.transactions import run_new_variant_transaction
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

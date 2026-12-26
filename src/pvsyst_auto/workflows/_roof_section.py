"""Fixed roof cross-section checks for a documented source and a proposed tilt."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import math
from pathlib import Path
import re
import unicodedata


_LENGTHS = ("low_edge", "slope_length", "max_high_edge", "pitch", "min_clearance")
_SECTION_FIELDS = frozenset((*_LENGTHS, "unit", "source", "tilt_deg"))
_AVERAGING = ("UsesTiltAver", "UsesAzimAver", "UsesSlopeAver")
_STUDY_WARNING = "Roof sensitivity_only: isolated study, not for construction, selection or quotation."


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _angle(value):
    return _number(value) and 0 <= value <= 90


def _reference(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 500:
        return False
    text = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    return (text.isprintable() and any(char.isalnum() for char in text)
            and text not in {"n/a", "none", "null", "unknown", "tbd", "not provided", "未提供", "待确认"})


def _study_authorized(value):
    if not _reference(value):
        return False
    text = " ".join(unicodedata.normalize("NFKC", value).casefold().split()).strip(" .!。！")
    if not any(char.isalpha() for char in text) or text in {"true", "false", "yes", "no", "是", "否"}:
        return False
    return not re.search(r"\b(?:denied|refused|revoked|rejected|unauthori[sz]ed|no authori[sz]ation|"
                         r"not (?:approved|authori[sz]ed|permitted))\b(?! for construction)|未获?授权|未批准|拒绝授权", text)


def check_roof_section(section, *, tilt_deg, source_tilt_deg=None, sensitivity_authorization=None):
    """Check both section limits. The source drawing tilt is never inferred from a revision."""
    issues = []
    result = {"status": "unverified", "high_edge_m": None, "projection_m": None,
              "clearance_m": None, "construction_withheld": True, "issues": issues}
    if not isinstance(section, dict):
        issues.append("Missing roof_section: no documented dimensions to verify.")
        return result

    if section.keys() - _SECTION_FIELDS:
        issues.append("Unexpected roof_section fields: use one unit for all dimensions and no embedded overrides.")
    if not _reference(section.get("source")):
        issues.append("roof_section.source must identify the documented section.")
    else:
        result["source"] = section["source"]
    declared = section.get("tilt_deg")
    if not _angle(declared):
        issues.append("roof_section.tilt_deg must explicitly state the source tilt in [0, 90].")
    else:
        result["source_tilt_deg"] = declared
    if source_tilt_deg is not None:
        if not _angle(source_tilt_deg):
            issues.append("Require one native fixed-plane source tilt in [0, 90].")
        else:
            result["native_source_tilt_deg"] = source_tilt_deg
    if not _angle(tilt_deg):
        issues.append("Proposed tilt_deg must be a finite number in [0, 90].")
    else:
        result["tilt_deg"] = tilt_deg

    unit = section.get("unit")
    if unit not in ("m", "mm"):
        issues.append("roof_section.unit must be m or mm.")
    else:
        result["source_unit"] = unit
    lengths = {}
    for field in _LENGTHS:
        value = section.get(field)
        positive = field in ("slope_length", "max_high_edge", "pitch")
        if not _number(value) or value < 0 or (positive and value == 0):
            issues.append(f"roof_section.{field} must be finite and {'positive' if positive else 'nonnegative'}.")
        elif unit in ("m", "mm"):
            metres = Decimal(str(value)).scaleb(-3 if unit == "mm" else 0)
            if metres and not float(metres):
                issues.append(f"roof_section.{field} is too small to represent in metres.")
                continue
            lengths[field] = metres
            result[field + "_m"] = float(metres)
    if issues:
        return result

    radians = math.radians(tilt_deg)
    sine = Decimal("0.5") if tilt_deg == 30 else Decimal(str(math.sin(radians)))
    cosine = Decimal(str({60: 0.5, 90: 0}.get(tilt_deg, math.cos(radians))))
    high = lengths["low_edge"] + lengths["slope_length"] * sine
    projection = lengths["slope_length"] * cosine
    clearance = lengths["pitch"] - projection
    if not math.isfinite(float(high)):
        issues.append("High edge cannot be represented in metres.")
        return result
    result.update(high_edge_m=float(high), projection_m=float(projection), clearance_m=float(clearance))
    mismatch = source_tilt_deg is not None and declared != source_tilt_deg
    if mismatch:
        issues.append("roof_section.tilt_deg differs from the native source tilt.")
    if result["high_edge_m"] > result["max_high_edge_m"]:
        issues.append("High edge exceeds roof_section.max_high_edge.")
    if result["clearance_m"] < result["min_clearance_m"]:
        issues.append("Horizontal clearance falls below roof_section.min_clearance.")
    if sensitivity_authorization is not None and not _study_authorized(sensitivity_authorization):
        issues.append("sensitivity_authorization requires an explicit study authorization reference.")
        result["status"] = "blocked"
    elif sensitivity_authorization is not None and not mismatch:
        result.update(status="sensitivity_only", sensitivity_authorization=sensitivity_authorization)
    elif issues:
        result["status"] = "blocked"
    else:
        result.update(status="compliant", construction_withheld=False)
    return result


def _fixed_tilt(parameters):
    orientations = parameters.get("orientations") or []
    if len(orientations) != 1:
        return math.nan
    values = orientations[0].get("values") or {}
    if values.get("FieldType") != "FixedPlane" or any(values.get(flag, "False") != "False" for flag in _AVERAGING):
        return math.nan
    tilt = _native_number(values.get("FieldTilt"))
    return tilt if 0 <= tilt <= 90 else math.nan


def _native_number(value):
    if _number(value):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
        angle = float(value)
        if Decimal(value) == Decimal(str(angle)):
            return angle
    return math.nan


def bind_revision_limits(record, blocks, inverter_limit, owner_settlement):
    if inverter_limit is not None:
        record["inverter_limit"] = deepcopy(inverter_limit)
    if owner_settlement is not None:
        from ._owner_settlement import validate_settlement

        validate_settlement(owner_settlement)
        if any(block.object_type in ('pvGridStorage', 'pvLoad') for block in blocks):
            raise ValueError('Owner settlement requires a PV-only grid variant without storage or a load profile.')
        record['owner_settlement'] = deepcopy(owner_settlement)


def preflight_revision_constraints(record, parameters, changes, *, source_handoff, blocks, roof_section,
                                   sensitivity_authorization, inverter_limit, owner_settlement=None):
    """Bind constraints after the shared preflight has verified an unused, isolated project."""
    bind_revision_limits(record, blocks, inverter_limit, owner_settlement)
    required = roof_section is not None or sensitivity_authorization is not None
    if not required and "tilt" not in changes:
        return
    native = _fixed_tilt(parameters)
    if required:
        planes = [block for block in blocks if block.object_type in ("pvOrient", "pvDomeOrient")]
        if (len(planes) != 1 or planes[0].object_type != "pvOrient"
                or any(len(planes[0].fields.get(flag, ())) > 1 for flag in _AVERAGING)
                or _fixed_tilt(source_handoff.get("saved") or {}) != native):
            native = math.nan
    target = changes.get("tilt", native)
    check = check_roof_section(roof_section, tilt_deg=target, source_tilt_deg=native,
                               sensitivity_authorization=sensitivity_authorization)
    record["roof_section_check"] = check
    if not required:
        return
    if check["status"] != "unverified":
        record["roof_section"] = deepcopy(roof_section)
        if "tilt" in changes and float(f"{target:.3f}") != target:
            check.update(status="blocked", construction_withheld=True)
            check["issues"].append("Requested roof tilt is not representable at native 0.001 degree precision.")
    if check["status"] in ("blocked", "unverified"):
        raise ValueError("Roof section: " + "; ".join(check["issues"]))
    if check["status"] == "sensitivity_only":
        record.update(sensitivity_authorization=sensitivity_authorization, recommendation_withheld=True,
                      construction_withheld=True, quotation_withheld=True)
        record["warnings"].append(_STUDY_WARNING)


def verify_revision_roof(store, record, *, loading=False):
    """Recompute against the saved revision and its untouched, hash-bound source copy."""
    section = record.get("roof_section")
    authorization = record.get("sensitivity_authorization")
    previous = record.get("roof_section_check")
    handoff = record["input_handoff"]
    if section is None and authorization is None and "roof_section_check" not in handoff:
        if (_STUDY_WARNING in (record.get("warnings") or [])
                or previous is not None and previous != check_roof_section(None, tilt_deg=None)):
            raise ValueError("Roof section decision lacks its documented inputs")
        return

    if not loading:
        record["roof_section_check"] = check_roof_section(None, tilt_deg=None)
        record["roof_section_check"].update(readback_verified=False, issues=["Roof section readback incomplete."])
    project, variant = record["working_project"], record["working_variant"]
    source_project, source_variant = record["source_project"], record["source_variant"]
    if project.casefold() == source_project.casefold() or variant.casefold() == source_variant.casefold():
        raise ValueError("Roof revision requires a distinct project and variant")
    source = store.inspect_parameters(project, source_variant)
    revised = store.inspect_parameters(project, variant)
    original_tilt, actual = _fixed_tilt(source), _fixed_tilt(revised)
    target = record["requested_changes"].get("tilt", original_tilt)
    check = check_roof_section(section, tilt_deg=actual, source_tilt_deg=original_tilt,
                               sensitivity_authorization=authorization)
    check.update(native_tilt_deg=actual if _angle(actual) else None, readback_verified=True)
    failures = []
    if not _angle(target) or target != actual or _fixed_tilt(handoff["saved"]) != actual:
        failures.append("Native roof tilt differs from the requested tilt or the saved handoff.")
    if _fixed_tilt(record["source_handoff"]["saved"]) != original_tilt:
        failures.append("Native roof source tilt differs from the original handoff.")
    if (source["sha256"] != record["source_files"].get(f"{Path(source_project).stem}.{source_variant}")
            or revised["sha256"] != record["working_files"].get(f"{Path(project).stem}.{variant}")):
        failures.append("Roof variant changed since its inputs were bound.")
    if check["status"] not in ("compliant", "sensitivity_only"):
        failures.append("Native roof section did not pass the authorized checks.")
    if failures:
        check.update(status="blocked", construction_withheld=True, readback_verified=False)
        check["issues"].extend(failures)
    if loading:
        if (check != previous or check != handoff.get("roof_section_check") or record.get("source_preserved") is not True
                or (authorization is not None and (record["status"] != "needs_review"
                    or _STUDY_WARNING not in record.get("warnings", [])))):
            raise ValueError("Roof section evidence or sensitivity-only decision differs from native readback")
    else:
        record["roof_section_check"] = check
        handoff["roof_section_check"] = deepcopy(check)
    if failures:
        raise ValueError("Roof section: " + "; ".join(check["issues"]))

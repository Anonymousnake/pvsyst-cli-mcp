"""Project recorded physical checks without treating package creation as approval."""
from __future__ import annotations

import math
import re

from ._handover_inputs import get, mapping


_CHECKS = {
    "inverter_output_check": ("inverter_limit", "within_limit", ("exceeded",), ("max_active_kw", "peak_kw")),
    "roof_section_check": ("roof_section", "compliant", ("blocked", "sensitivity_only"),
                           ("high_edge_m", "projection_m", "clearance_m", "max_high_edge_m", "min_clearance_m", "tilt_deg")),
    "wind_thermal_check": ("wind_factor", "verified", (), ("u_factor", "wind_factor")),
}
_REASONS = {
    "exceeded": "Inverter output exceeded the recorded active-power limit. Correct and rerun the model.",
    "blocked": "The roof section failed the recorded geometry check. Do not construct this layout.",
    "sensitivity_only": "Isolated sensitivity calculation only. This layout is not for construction.",
    "unverified": "Resolve missing, incompatible or unsupported evidence and recheck this run.",
}
_DECISIONS = ("physical_checks", "review_required", "recommendation_withheld", "recommendation", "quote", "construction")
_STAMP = re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}/[0-9]{2}/[0-9]{2,4})[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?")
_READING = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_THERMAL_GROUPS = ("thermal", "native_fields", "readback", "saved_readback", "losses", "loss_model")
_THERMAL_LABELS = ("original", "revised", "original_readback", "revised_readback")


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _thermal_pair(record):
    record = mapping(record)
    for uc_key, uv_key in (("UFactor", "UVFactor"), ("UFactor", "wind_factor"),
                           ("u_factor", "UVFactor"), ("u_factor", "wind_factor"),
                           ("Uc", "Uv"), ("uc", "uv")):
        uc, uv = record.get(uc_key), record.get(uv_key)
        if _number(uc) and _number(uv):
            return float(uc), float(uv)
    for group in _THERMAL_GROUPS:
        nested = record.get(group)
        if isinstance(nested, dict) and (pair := _thermal_pair(nested)) is not None:
            return pair
    return None


def _thermal_label_pair(record, label):
    record = mapping(record)
    candidate = record.get(label)
    if isinstance(candidate, dict):
        return _thermal_pair(candidate)
    if label.endswith("_readback"):
        base = record.get(label.removesuffix("_readback"))
        if isinstance(base, dict):
            return _thermal_pair(base)
    return None


def _thermal_readbacks(record):
    record = mapping(record)
    pairs = {}
    for label in _THERMAL_LABELS:
        if (pair := _thermal_label_pair(record, label)) is not None:
            pairs[label.removesuffix("_readback")] = pair
    nested = record.get("readback")
    if isinstance(nested, dict):
        for label in ("original", "revised"):
            if (pair := _thermal_label_pair(nested, label)) is not None:
                pairs[label] = pair
    return pairs


def _thermal_label_expected(inputs, label):
    expected = []
    for item in inputs:
        if (pair := _thermal_label_pair(item, label)) is not None:
            expected.append(pair)
    return expected


def _violations(record):
    rows = record.get("exceedances")
    if not isinstance(rows, list):
        return []
    projected = []
    for raw in rows:
        row = mapping(raw)
        stamp, value, power = row.get("timestamp"), row.get("raw_value"), row.get("power_kw")
        if (isinstance(stamp, str) and _STAMP.fullmatch(stamp) and isinstance(value, str)
                and len(value) <= 64 and _READING.fullmatch(value) and _number(power)):
            projected.append({"timestamp": stamp, "raw_value": value, "power_kw": power})
    return projected


def _requested(field, result, spec):
    for record in (result, spec, mapping(result.get("parameters"))):
        if record.get(field) is not None:
            return True
        if field == "roof_section" and record.get("sensitivity_authorization") is not None:
            return True
        if field == "wind_factor":
            candidates = (record, mapping(record.get("losses")), mapping(record.get("loss_model")),
                          mapping(record.get("thermal")), mapping(record.get("native_fields")))
            if any(_thermal_pair(candidate) is not None for candidate in candidates):
                return True
            if any(_thermal_label_pair(record, label) is not None for label in ("original", "revised")):
                return True
    return False


def _roof_consistent(check, inputs):
    if not all(key in check for key in ("high_edge_m", "projection_m", "clearance_m")):
        return False
    high, gap = check["high_edge_m"], check["clearance_m"]
    if min(high, gap, check["projection_m"]) < 0:
        return False
    if high > check.get("max_high_edge_m", high) or gap < check.get("min_clearance_m", gap):
        return False
    for item in inputs:
        if item.get("roof_section") is None:
            continue
        section = mapping(item["roof_section"])
        unit = section.get("unit")
        if unit not in ("m", "mm") or not all(_number(section.get(key)) for key in ("max_high_edge", "min_clearance")):
            return False
        divisor = 1000 if unit == "mm" else 1
        if high > section["max_high_edge"] / divisor or gap < section["min_clearance"] / divisor:
            return False
    return True


def _inverter_consistent(record, check, schedule, inputs):
    limit, peak = check.get("max_active_kw"), check.get("peak_kw")
    observed = schedule.get("source_inverter_peak_kw")
    if (check.get("exceedance_count") != 0 or record.get("exceedances") != []
            or not limit or limit <= 0 or peak is None or peak > limit or observed is None
            or not math.isclose(peak, observed, rel_tol=1e-12, abs_tol=1e-12)):
        return False
    for item in inputs:
        if item.get("inverter_limit") is not None:
            requested = get(item, "inverter_limit", "max_active_kw")
            if not _number(requested) or requested != limit:
                return False
    return True


def _thermal_consistent(check, inputs):
    actual = _thermal_pair(check)
    if actual is None:
        return False
    for item in inputs:
        values = mapping(item)
        for group in (values, mapping(values.get("losses")), mapping(values.get("loss_model")),
                      mapping(values.get("thermal")), mapping(values.get("native_fields"))):
            for key, actual_value in (("UFactor", actual[0]), ("u_factor", actual[0]), ("Uc", actual[0]),
                                      ("UVFactor", actual[1]), ("wind_factor", actual[1]), ("Uv", actual[1])):
                if group.get(key) is not None and (not _number(group[key]) or float(group[key]) != actual_value):
                    return False
    readbacks = _thermal_readbacks(check)
    for label, pair in readbacks.items():
        expected = [candidate for item in inputs for candidate in _thermal_label_expected((item,), label)]
        if not expected or any(candidate != pair for candidate in expected):
            return False
    return True


def _thermal_scope_supported(record):
    scope = mapping(record).get("owner_temperature_law")
    return scope is None or scope == "verified"


def physical_decision(result, spec, schedule):
    checks = {}
    inputs = (result, spec, mapping(result.get("parameters")))
    checksum = schedule.get("source_sha256")
    for name, (field, success, adverse, numbers) in _CHECKS.items():
        if name not in result and not _requested(field, result, spec):
            continue
        record = mapping(result.get(name))
        status = record.get("status")
        check = {key: record[key] for key in numbers if _number(record.get(key))}
        issues = record.get("issues")
        if isinstance(issues, list):
            check["issue_count"] = len(issues)
        hashes = (record.get("csv_sha256"), record.get("source_csv_sha256"), get(record, "source_csv", "sha256"),
                  get(record, "provenance", "csv_sha256"))
        mismatch = (any(value is not None and value != checksum for value in hashes)
                    or record.get("year", schedule.get("year")) != schedule.get("year"))
        linked = bool(checksum and checksum in hashes)
        if name != "roof_section_check":
            if linked:
                check["csv_sha256"] = checksum
            else:
                check["csv_binding"] = "not_supplied"
        if name == "inverter_output_check":
            check['native_enforcement_verified'] = False
            count = record.get("exceedance_count")
            if type(count) is int and count >= 0:
                check["exceedance_count"] = count
            rows = _violations(record)
            if rows:
                check["exceedances"] = rows
            if count != len(rows) and (count is not None or rows):
                check["rows_incomplete"] = True
            if status == success and (not linked or not _inverter_consistent(record, check, schedule, inputs)):
                status = "unverified"
        elif name == "roof_section_check" and status == success:
            if not _roof_consistent(check, inputs):
                status = "unverified"
        elif name == "wind_thermal_check" and status == success:
            for key in ("owner_temperature_law", "native_fields", "thermal", "readback", "original_readback", "revised_readback"):
                if key in record:
                    check[key] = record[key]
            if (thermal_pair := _thermal_pair(record)) is not None:
                check.setdefault("u_factor", thermal_pair[0])
                check.setdefault("wind_factor", thermal_pair[1])
            if not linked or not get(schedule, "channels", "TArray") or not _thermal_consistent(record, inputs):
                status = "unverified"
            if not _thermal_scope_supported(record):
                check["owner_temperature_law"] = record.get("owner_temperature_law")
                check["thermal_scope"] = "native_response_only"
                status = "unverified"
        if mismatch:
            check = {"binding_conflict": True}
        if status not in adverse and (status != success or mismatch or issues or not checksum
                                      or result.get("native_consumption_verified") is not True):
            status = "unverified"
        if status != success and record.get("status") == success:
            check["reported_status"] = success
        check["status"] = status
        check["basis"] = "Recorded run check only; not independent engineering approval."
        if status in _REASONS:
            check["limitation"] = _REASONS[status]
        checks[name] = check
    held = result.get("recommendation_withheld") is True or any(
        result.get(key) in ("withheld", "blocked", "sensitivity_only") for key in ("recommendation", "quote", "construction"))
    if not checks and not held:
        return {}
    decision = {"physical_checks": checks}
    if result.get("review_required") is True:
        decision["review_required"] = True
    if held or any(check["status"] in _REASONS for check in checks.values()):
        decision.update(review_required=True, recommendation_withheld=True, recommendation="withheld",
                        quote="withheld", construction="withheld")
    return decision


def compact_decision(record):
    decision = {key: record[key] for key in _DECISIONS if key in record}
    if "physical_checks" in decision:
        decision["physical_checks"] = {
            name: {key: value for key, value in check.items() if key != "exceedances"}
            for name, check in decision["physical_checks"].items()
        }
    return decision

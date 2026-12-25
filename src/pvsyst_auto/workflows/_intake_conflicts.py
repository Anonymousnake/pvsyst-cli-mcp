"""Detect cited conflicts in extracted wiring, capacity, and physical feasibility evidence."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR


def _active(facts, field):
    return [fact for fact in facts if fact.get("field") == field and fact.get("status") not in {
        "invalid", "unknown", "superseded", "ambiguous"
    }]


def _append(report, field, message, facts):
    ids = [fact["id"] for fact in facts]
    conflict = {"field": field, "message": message, "facts": ids}
    if conflict in report.setdefault("conflicts", []):
        return
    report.setdefault("conflicts", []).append(conflict)
    issue = {"field": field, "message": message}
    if issue not in report.setdefault("issues", []):
        report["issues"].append(issue)


def _status_conflicts(report, facts):
    groups = {}
    for fact in _active(facts, "wiring_status"):
        scope = fact.get("scope") or {}
        circuit = str(scope.get("circuit_id") or scope.get("circuit") or "").casefold()
        if circuit:
            groups.setdefault((scope.get("group"), circuit), []).append(fact)
    for (_, circuit), records in groups.items():
        statuses = {str(record["value"]).casefold() for record in records}
        if len(statuses) <= 1:
            continue
        descriptions = ", ".join(f"{record['value']} ({record['source']['source_id']}, line {record['source']['line']})"
                                 for record in records)
        _append(report, "wiring_status",
                f"Circuit {circuit} has conflicting cited states: {descriptions}. Confirm the controlling terminal record.",
                records)


def _numeric(facts, field):
    records = _active(facts, field)
    if not records or len({str(record.get("value")) for record in records}) != 1:
        return None, records
    return Decimal(str(records[0]["value"])), records


def _display(value):
    return format(value.normalize(), "f")


def _capacity_conflicts(report, facts):
    strings = _active(facts, "string_count")
    modules = _active(facts, "modules_per_string")
    power = _active(facts, "schedule_module_wp")
    if not strings or not modules or not power:
        return
    module_values = {Decimal(str(record["value"])) for record in modules}
    power_values = {Decimal(str(record["value"])) for record in power}
    string_values = {Decimal(str(record["value"])) for record in strings}
    if len(module_values) != 1 or len(power_values) != 1:
        return
    module_count = next(iter(module_values))
    module_power = next(iter(power_values))
    alternatives = []
    for record in strings:
        count = Decimal(str(record["value"]))
        capacity = count * module_count * module_power / Decimal(1000)
        alternatives.append((count, capacity, record))
    totals = _active(facts, "schedule_dc_kw")
    if len(string_values) == 1:
        calculated = alternatives[0][1]
        for total in totals:
            if abs(Decimal(str(total["value"])) - calculated) > Decimal("0.0005"):
                _append(report, "schedule_dc_kw", f"Wiring implies {_display(calculated)} kWp, not the cited "
                        f"{total['value']} kWp. Confirm the schedule total.", strings + modules + power + [total])
        return
    details = ", ".join(f"{_display(count)} strings × {_display(module_count)} modules/string × {_display(module_power)} W = {_display(capacity)} kWp"
                         for count, capacity, _ in alternatives)
    referenced = strings + modules + power + _active(facts, "target_dc_kw")
    _append(report, "target_dc_kw", f"Cited schedule quantity alternatives disagree: {details}. Keep each source separate and obtain a signed revision.", referenced)


def _physical_conflict(report, facts):
    strings, string_facts = _numeric(facts, "string_count")
    power, power_facts = _numeric(facts, "schedule_module_wp")
    target, target_facts = _numeric(facts, "target_dc_kw")
    width, width_facts = _numeric(facts, "row_width_limit_m")
    across, across_facts = _numeric(facts, "module_across_factor")
    module_width, module_width_facts = _numeric(facts, "module_width_m")
    gap, gap_facts = _numeric(facts, "module_gap_m")
    if any(value is None for value in (strings, power, target, width, across, module_width, gap)):
        return
    explicit_target = [fact for fact in target_facts if fact.get("status") not in {"derived", "assumption"}]
    if not explicit_target:
        return
    maximum = int(((width + gap) / (across * (module_width + gap))).to_integral_value(rounding=ROUND_FLOOR))
    required = int((target * Decimal(1000) / (strings * power)).to_integral_value(rounding=ROUND_CEILING))
    lower, low_facts = _numeric(facts, "string_length_min")
    upper, high_facts = _numeric(facts, "string_length_max")
    if lower is not None:
        required = max(required, int(lower))
    if upper is not None and required > upper:
        _append(report, "string_length_max", f"The capacity requires {required} modules/string; "
                f"the declared maximum is {upper}.", string_facts + power_facts + target_facts + high_facts)
    if maximum >= required:
        return
    feasible_capacity = strings * Decimal(maximum) * power / Decimal(1000)
    required_width = across * Decimal(required) * module_width + (across * Decimal(required) - 1) * gap
    excess = required_width - width
    geometry = _active(facts, "row_geometry") + low_facts + high_facts
    cited = string_facts + power_facts + target_facts + width_facts + across_facts + module_width_facts + gap_facts + geometry
    message = (f"The cited row limit permits at most {maximum} modules/string ({_display(feasible_capacity)} kWp), "
               f"but {required} modules/string are required for {_display(target)} kWp; the required row is {_display(required_width)} m, "
               f"exceeding the {_display(width)} m limit by {_display(excess)} m. Resolve the capacity and geometry conflict.")
    _append(report, "row_width_limit_m", message, cited)


def detect_intake_conflicts(report):
    facts = [fact for fact in report.get("facts") or () if isinstance(fact, dict)]
    _status_conflicts(report, facts)
    groups = {}
    for fact in facts:
        scope = fact.get("scope") or {}
        if not scope.get("circuit_id"):
            groups.setdefault(scope.get("group"), []).append(fact)
    for records in groups.values():
        _capacity_conflicts(report, records)
        _physical_conflict(report, records)

"""Detect cited conflicts in extracted wiring, capacity, and physical feasibility evidence."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from ._design_facts_extract import _conflict, _key


def _settlement_conflicts(report, boundaries):
    terms = {}
    for fact in boundaries:
        scope = fact["scope"]
        if "account" not in scope:
            continue
        key = _key(scope.get("group", "")), _key(scope["account"]), scope["period"]
        terms.setdefault(key, {}).setdefault(fact["value"], fact)
    for (_, _, period), alternatives in terms.items():
        if len(alternatives) > 1:
            records = list(alternatives.values())
            account = records[0]["scope"]["account"]
            _conflict(report, "settlement_boundary", records,
                      f"Account {account}, {period}: equally effective terms pay gross upstream export before deductions "
                      "or net downstream export after deductions. Obtain a signed settlement boundary and deduction order.")


def _terminal_conflicts(report, statuses, summaries):
    states = {}
    for fact in statuses:
        scope = fact["scope"]
        if "instant" in scope:
            key = _key(scope.get("group", "")), scope["instant"], scope.get("project")
            states.setdefault(key, []).append(fact)
    registers = [fact for fact in summaries if "register" in fact["source"]]
    for (group, instant, project), records in states.items():
        live = {}
        counts = {}
        for fact in records:
            scope = fact["scope"]
            if "energized_modules" in scope:
                counts.setdefault(scope["energized_modules"], fact)
            elif fact["value"] == "energized":
                live[_address(scope)] = fact
        if len(counts) > 1:
            _conflict(report, "wiring_status", counts.values(),
                      f"At {instant} the cited energized module counts disagree: {', '.join(map(str, counts))}. "
                      "Confirm energized circuits separately from installed inventory.")
        for fact in records:
            if fact["value"] != "disconnected":
                continue
            scope = fact["scope"]
            address = _address(scope)
            positive = live.get(address) or live.get(None)
            if not positive:
                continue
            cited = [positive, fact]
            for register in registers:
                row = register["source"]["register"]
                if _key(register["scope"].get("group", "")) != group:
                    continue
                if project and row.get("project") and _key(row["project"]) != project:
                    continue
                if _covers(row, address):
                    cited.append(register)
                    break
            if len(cited) == 2 and address not in live:
                continue
            _conflict(report, "wiring_status", cited,
                      f"{scope['inverter_id']} MPPT {scope['mppt']} socket {scope['socket']} at {instant}: energized "
                      "versus disconnected. Installed modules are not necessarily energized; obtain a signed terminal state.")


def _address(scope):
    if "inverter_id" in scope:
        return _key(scope["inverter_id"]), scope["mppt"], scope["socket"].upper()


def _covers(row, address):
    inverter, mppt, socket = address
    if (_key(row["inverter_id"]), row["mppt"]) != (inverter, mppt):
        return False
    if "socket" in row:
        return row["socket"].upper() == socket
    if len(socket) == 1 and 'A' <= socket <= 'Z':
        return ord(socket) - ord('A') < row["strings"]
    return socket.isdecimal() and 1 <= int(socket) <= row["strings"]


def _status_conflicts(report, wiring):
    groups = {}
    for fact in wiring:
        scope = fact.get("scope") or {}
        circuit = str(scope.get("circuit_id") or scope.get("circuit") or "").casefold()
        if circuit:
            groups.setdefault((scope.get("group"), circuit), []).append(fact)
    for (_, circuit), records in groups.items():
        statuses = {"disconnected" if record["value"] in {"disconnected", "capped", "isolated"} else record["value"]
                    for record in records}
        if len(statuses) <= 1:
            continue
        descriptions = ", ".join(f"{record['value']} ({record['source']['source_id']}, line {record['source']['line']})"
                                 for record in records)
        _conflict(report, "wiring_status", records,
                  f"Circuit {circuit} has conflicting cited states: {descriptions}. Confirm the controlling terminal record.")


def _numeric(facts, field):
    records = facts[field]
    if len({str(record.get("value")) for record in records}) != 1:
        return None, records
    return Decimal(str(records[0]["value"])), records


def _display(value):
    return format(value.normalize(), "f")


def _capacity_conflicts(report, facts):
    strings, modules, power = facts["string_count"], facts["modules_per_string"], facts["schedule_module_wp"]
    if not strings or not modules or not power:
        return
    module_values = {Decimal(str(record["value"])) for record in modules}
    power_values = {Decimal(str(record["value"])) for record in power}
    if len(module_values) != 1 or len(power_values) != 1:
        return
    module_count, module_power = module_values.pop(), power_values.pop()
    counts = [Decimal(str(record["value"])) for record in strings]
    capacities = [count * module_count * module_power / Decimal(1000) for count in counts]
    if len(set(counts)) == 1:
        calculated = capacities[0]
        for total in facts["schedule_dc_kw"]:
            if abs(Decimal(str(total["value"])) - calculated) > Decimal("0.0005"):
                _conflict(report, "schedule_dc_kw", strings + modules + power + [total],
                          f"Wiring implies {_display(calculated)} kWp, not the cited {total['value']} kWp. Confirm the schedule total.")
        return
    details = ", ".join(f"{_display(count)} strings × {_display(module_count)} modules/string × {_display(module_power)} W = {_display(capacity)} kWp"
                         for count, capacity in zip(counts, capacities))
    referenced = strings + modules + power + facts["target_dc_kw"]
    _conflict(report, "target_dc_kw", referenced, f"Cited schedule quantity alternatives disagree: {details}. Keep each source separate and obtain a signed revision.")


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
    if not any(fact["status"] not in {"derived", "assumption"} for fact in target_facts):
        return
    maximum = int(((width + gap) / (across * (module_width + gap))).to_integral_value(rounding=ROUND_FLOOR))
    required = int((target * Decimal(1000) / (strings * power)).to_integral_value(rounding=ROUND_CEILING))
    lower, low_facts = _numeric(facts, "string_length_min")
    upper, high_facts = _numeric(facts, "string_length_max")
    if lower is not None:
        required = max(required, int(lower))
    if upper is not None and required > upper:
        _conflict(report, "string_length_max", string_facts + power_facts + target_facts + high_facts,
                  f"The capacity requires {required} modules/string; the declared maximum is {upper}.")
    if maximum >= required:
        return
    feasible_capacity = strings * Decimal(maximum) * power / Decimal(1000)
    required_width = across * Decimal(required) * module_width + (across * Decimal(required) - 1) * gap
    excess = required_width - width
    geometry = facts["row_geometry"] + low_facts + high_facts
    cited = string_facts + power_facts + target_facts + width_facts + across_facts + module_width_facts + gap_facts + geometry
    message = (f"The cited row limit permits at most {maximum} modules/string ({_display(feasible_capacity)} kWp), "
               f"but {required} modules/string are required for {_display(target)} kWp; the required row is {_display(required_width)} m, "
               f"exceeding the {_display(width)} m limit by {_display(excess)} m. Resolve the capacity and geometry conflict.")
    _conflict(report, "row_width_limit_m", cited, message)


def detect_intake_conflicts(report):
    active = defaultdict(list)
    groups = defaultdict(lambda: defaultdict(list))
    for fact in report["facts"]:
        scope = fact.get("scope") or {}
        group = groups[scope.get("group")] if not scope.get("circuit_id") else None
        if fact.get("status") in {"invalid", "unknown", "superseded", "ambiguous"}:
            continue
        field = fact.get("field")
        if field in ("wiring_status", "settlement_boundary", "feeder_summary"):
            active[field].append(fact)
        elif group is not None:
            group[field].append(fact)
    _terminal_conflicts(report, active["wiring_status"], active["feeder_summary"])
    _settlement_conflicts(report, active["settlement_boundary"])
    _status_conflicts(report, active["wiring_status"])
    for records in groups.values():
        _capacity_conflicts(report, records)
        _physical_conflict(report, records)

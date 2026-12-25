"""Keep table-local inventory distinct from project quantities and wiring evidence."""
from __future__ import annotations

from collections import defaultdict

from ._design_facts_extract import _TOPOLOGY, _WIRE, _issue, _key, _question, _warn


QUANTITY_FIELDS = _TOPOLOGY | {
    "uniform_strings", "target_dc_kw", "ac_capacity_kw", "ambiguous_capacity_kw",
    "local.string_connection", "local.feeder_summary",
}
_IDENTIFIERS = frozenset({
    "row_id", "zone_id", "area_id", "block_id", "array_id", "equipment_id", "device_id",
    "inverter_id", "feeder_id", "circuit_id", "circuit", "terminal", "mppt", "phase",
    "row", "zone", "area", "block", "array", "feeder",
})
COVERAGE_QUESTION = "Specify coverage and supply a confirmed whole-project module count or complete wiring for the project."


def quantity_identifiers(fact):
    """A parsed single-line feeder has its own register and completeness checks."""
    scope = fact.get("scope")
    if not isinstance(scope, dict) or fact.get("field") not in QUANTITY_FIELDS:
        return {}
    source = fact.get("source")
    if isinstance(source, dict) and source.get("feeder"):
        return {}
    return {key: value for key, value in scope.items() if key in _IDENTIFIERS}


def separate_quantities(facts):
    """Remove details only from candidate lists, never from the evidence ledger."""
    details = []
    for field, candidates in facts.items():
        if field not in QUANTITY_FIELDS:
            continue
        eligible = []
        for fact in candidates:
            identifiers = quantity_identifiers(fact)
            if identifiers:
                details.append((fact, identifiers))
            else:
                eligible.append(fact)
        facts[field] = eligible
    return details


def check_quantity_coverage(report, values, details):
    if not details:
        return
    registers = defaultdict(list)
    problems = {}
    for fact, identifiers in details:
        scope, source = fact["scope"], fact["source"]
        if blank := next((key for key, value in identifiers.items() if not value), None):
            problems.setdefault("Empty local identifier", f"{blank}, {fact['id']}")
            continue
        address = tuple(sorted((key, _key(value)) for key, value in identifiers.items()))
        if fact["field"] == "local.string_connection" and fact["value"]:
            address += (("string", _key(_WIRE.fullmatch(fact["value"])[1])),)
        elif fact["field"] == "local.feeder_summary" and fact["value"]:
            address += (("port", _key(fact["value"].partition(":")[0])),)
        revision = _key(source.get("revision", ""))
        registers[(_key(scope.get("group", "")), revision, address, fact["field"])].append(fact)
    for (_, _, address, field), records in registers.items():
        if len(records) < 2:
            continue
        citations = [fact["id"] for fact in records]
        primary = next((key for key in ("row_id", "row") if key in records[0]["scope"]), address[0][0])
        example = f"{primary}, {citations[0]} and {citations[1]}"
        problems.setdefault("Duplicate local identifier", example)
        if len({fact["value"] for fact in records}) > 1:
            problems.setdefault("Conflicting local quantities in the same revision", example)
            report["conflicts"].append({
                "field": "scope." + primary, "facts": citations,
                "message": f"Conflicting local {field} values for the same identifier and revision.",
            })
    if not problems and "module_count" in values:
        _warn(report, "module_count", "Local quantities were retained separately, not summed. "
              "Verify their coverage against the project wiring or total.")
        return
    reason = "; ".join(f"{problem} ({example})" for problem, example in problems.items())
    message = f"{reason or 'Local quantities do not establish a project total'}. {COVERAGE_QUESTION}"
    blockers = {issue["field"] for issue in report["issues"]}
    if "module_count" in blockers:
        _warn(report, "module_count", message)
    elif not problems and blockers.intersection(_TOPOLOGY | {"string_connection", "feeder_summary"}):
        _question(report, "module_count", message)
    else:
        _issue(report, "module_count", message)

"""Bound, allowlisted references for review; never open or copy source documents."""
from __future__ import annotations

from collections import Counter
import math
import re

from ._handover_inputs import get, mapping


_LABEL = re.compile(r"[\w][\w.+-]{0,99}")
_HASH = re.compile(r"[0-9a-f]{64}")
_UNIT = re.compile(r"[A-Za-z0-9%°²³·^._-]{1,16}(?:/[A-Za-z0-9²³°._-]{1,12})?")
_MODEL_FIELDS = ("module_model", "inverter_model", "module.model", "inverter.model")
_PARAMETERS = ("tilt", "tilt_deg", "azimuth", "azimuth_deg", "pitch_m", "u_factor", "UFactor", "wind_factor",
               "soiling_pct", "dc_wiring_loss_pct", "ac_wiring_loss_pct", "modules_in_series", "strings",
               "inverter_count", "target_dc_kw", "max_active_kw")


def _label(value):
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def readiness_summary(identity, result, roles, decision, definitions, bound):
    """Project the already reconciled evidence, never a verdict on a future replay."""
    from ._intake_records import TERM_FIELDS

    hourly = roles["hourly_ac"]
    checks = decision.get("physical_checks", {})
    ceiling = checks.get("inverter_output_check", {})
    thermal = checks.get("wind_thermal_check", {})
    settlement = checks.get("owner_settlement_check", {})
    definition = definitions[0] if len(definitions) == 1 else {}
    source = hourly.get("source_sha256")
    verified = bool(bound and source and definition and result.get("native_consumption_verified") is True)
    reports = (result.get("design_facts"), get(result, "design_evidence", "source_report"))
    conflicts = {name for name, check in (*roles.items(), *checks.items()) if check.get("binding_conflict")}
    for report in reports:
        unresolved = mapping(get(report, "decision_summary")).get("unresolved")
        if isinstance(unresolved, list):
            conflicts.update(field for field in TERM_FIELDS if field in unresolved)
        for issue in _rows(mapping(report), "issues"):
            field = mapping(issue).get("field")
            if isinstance(field, str) and field in TERM_FIELDS:
                conflicts.add(field)
    replay = {"project": identity["project"], "variant": identity["variant"]}
    if definition:
        replay["sfi_name"] = definition["relative"].rsplit("/", 1)[-1]
    if step := hourly.get("source_step_minutes"):
        replay["time_step"] = "hour" if step == 60 else "subhour"
    year = hourly.get("year", identity.get("year"))
    if year:
        replay.update(start_date=f"{year}.01.01", end_date=f"{year}.12.31")
    missing = [key for key, value in (("hourly_ac", source), ("sfi", definition), ("year", year),
                                        ("run_binding", verified)) if not value]
    return {
        "review": {"status": "INCOMPLETE", "conflict_stops": sorted(conflicts), "missing": missing,
                   "reserve_seconds": 120, "reserve_actions": 1,
                   "instruction": "Stop on conflicts. Reserve the last two minutes and one action for the receipt. "
                                  "If time or session capacity runs out, record INCOMPLETE, even for a valid ZIP."},
        "source_sfi_parity": {
            "run_binding": "recorded_hashes" if verified else "unverified", "replay_comparison": "not_assessed",
            "csv_sha256": source, "sfi_sha256": definition.get("sha256"),
            "source_set": roles["sources"]["state"], "rows": hourly.get("source_rows"),
            "units": {name: channel["unit"] for name, channel in hourly.get("channels", {}).items()},
        },
        "replay": {"inputs": replay, "requires": "Resolve missing evidence first. Verify both hashes, use the supplied SFI and a fresh csv_name. "
                   "Compare matching channels, units and intervals before drawing conclusions."},
        "revision": {"dry_run": True, "spec": {"source_project": identity["project"],
                     "source_variant": identity["variant"], "year": year},
                     "required": ["new_project", "new_variant", "objective", "nominal_dc_power_kw", "power_source", "changes"],
                     "requires": "Choose a fresh .PRJ and unused variant. For roof tilt changes supply section evidence per plane."},
        "ac_ceiling": {"status": ceiling.get("status", "not_assessed"), "peak_kw": hourly.get("source_inverter_peak_kw"),
                       "max_active_kw": ceiling.get("max_active_kw"), "exceedance_count": ceiling.get("exceedance_count")},
        "thermal": {"status": thermal.get("status", "not_assessed"), "u_factor": thermal.get("u_factor"),
                    "wind_factor": thermal.get("wind_factor"), "temperature_available": "TArray" in hourly.get("channels", {})},
        "roof_section": get(checks, "roof_section_check", "status") or "not_assessed",
        "settlement": {"status": settlement.get("status", "not_assessed"),
                       "native_settlement_verified": False, "annual": settlement.get("annual")},
    }


def _rows(record, key):
    rows = record.get(key)
    return rows if isinstance(rows, list) else []


def _fact_references(result, binding):
    reports = (mapping(get(result, "design_evidence", "source_report")), mapping(result.get("design_facts")))
    report = next((item for item in reports if _rows(item, "facts") and item.get("binding_sha256") == binding), {})
    sources = {}
    for raw in _rows(report, "sources"):
        source = mapping(raw)
        name, checksum = source.get("id"), source.get("sha256")
        if not _label(name) or name in sources or not isinstance(checksum, str) or not _HASH.fullmatch(checksum):
            return []
        sources[name] = checksum
    facts = []
    for raw in _rows(report, "facts")[:1000]:
        fact = mapping(raw)
        where = mapping(fact.get("source"))
        name, field = where.get("source_id"), fact.get("field")
        value, unit = fact.get("canonical_value", fact.get("value")), fact.get("canonical_unit", fact.get("unit"))
        if (not _label(name) or name not in sources or where.get("sha256") != sources[name]
                or not _label(field) or not _label(fact.get("id"))
                or not (_number(value) or field in _MODEL_FIELDS and _label(value))):
            continue
        source = {"source_id": name, "sha256": sources[name]}
        for key in ("line", "column", "page"):
            if type(where.get(key)) is int and where[key] > 0:
                source[key] = where[key]
        if _label(where.get("column")):
            source["column"] = where["column"]
        for key in ("revision", "stage"):
            if _label(where.get(key)):
                source[key] = where[key]
        projected = {"id": fact["id"], "field": field, "value": value, "source": source}
        if unit and not (isinstance(unit, str) and _UNIT.fullmatch(unit)):
            continue
        if unit:
            projected["unit"] = unit
        if _label(fact.get("status")):
            projected["status"] = fact["status"]
        if dependencies := _rows(fact, "depends_on"):
            projected["depends_on"] = [item for item in dependencies if _label(item)]
        scope = mapping(fact.get("scope"))
        projected["scope"] = {key: scope[key] for key in ("group", "equipment", "zone", "row", "feeder")
                              if _label(scope.get(key)) or type(scope.get(key)) is int}
        facts.append(projected)
    identifiers = {fact["id"] for fact in facts}
    if len(identifiers) != len(facts):
        return []
    while facts:
        connected = [fact for fact in facts if all(ref in identifiers for ref in fact.get("depends_on", ()))]
        if len(connected) == len(facts):
            break
        facts = connected
        identifiers = {fact["id"] for fact in facts}
    return facts


def _terminals(result):
    report = mapping(get(result, "roof_evidence", "module_mapping"))
    if report.get("stored_membership_verified") is not True or report.get("issues") or get(report, "summary", "issue_count"):
        return []
    strings = {}
    for raw in _rows(report, "strings"):
        row = mapping(raw)
        number, count = row.get("global_string"), row.get("expected_module_count")
        if (type(number) is not int or number < 1 or number in strings or type(count) is not int or count < 1
                or type(row.get("mapped_module_count")) is not int or row["mapped_module_count"] != count):
            return []
        runs = mapping(get(row, "wiring", "terminal_runs"))
        pair = {key: get(runs, key, "terminal") for key in ("negative", "positive")}
        if not all(_label(label) for label in pair.values()) or pair["negative"] == pair["positive"]:
            return []
        strings[number] = {"global_string": number, "module_count": count, **pair}
        if type(row.get("subarray_id")) is int:
            strings[number]["subarray_id"] = row["subarray_id"]
    if set(strings) != set(range(1, len(strings) + 1)):
        return []
    counts = {number: row["module_count"] for number, row in strings.items()}
    total = sum(counts.values())
    summary = mapping(report.get("summary"))
    if any(summary.get(key, total) != total for key in ("module_count", "mapped_module_count")):
        return []
    if "modules" in report:
        membership = [mapping(module).get("global_string") for module in _rows(report, "modules")]
        if not all(type(number) is int for number in membership) or Counter(membership) != counts:
            return []
    return [strings[number] for number in sorted(strings)]


def review_documents(identity, result, roles):
    schedule = roles["monthly_ac"]
    checksum = schedule.get("source_sha256")
    revision = identity.get("kind") == "engineering_revision"
    key = "run_manifest_sha256" if revision else "design_digest"
    if (not checksum or get(result, "metrics", "sha256") != checksum or not identity.get(key)
            or result.get("native_consumption_verified") is not True
            or not revision and identity[key] != result.get(key)
            or not revision and any(get(result, section, key) not in (None, identity[key])
                                    for section in ("design_evidence", "plan"))):
        return {}
    shared = {"identity": identity, "source_csv_sha256": checksum, "year": schedule["year"],
              "engineering_approval": "not_assessed"}
    documents = {}
    evidence = mapping(result.get("design_evidence"))
    basis = {}
    for section, record in (("declared", evidence.get("declared")), ("saved_readback", evidence.get("saved_readback")),
                            ("parameters", result.get("parameters"))):
        values = mapping(record)
        projected = {name: values[name] for name in _PARAMETERS if _number(values.get(name))}
        for field in ("losses", "loss_model", "inverter_limit"):
            group = mapping(values.get(field))
            if numbers := {name: group[name] for name in _PARAMETERS if _number(group.get(name))}:
                projected[field] = numbers
        if projected:
            basis[section] = projected
    references = roles["sources"].get("evidence", [])
    if len(references) == 1:
        binding = references[0]["sha256"]
        if binding == get(evidence, "design_input_sha256", "design_sources") and (facts := _fact_references(result, binding)):
            basis["binding_sha256"] = binding
            basis["facts"] = facts
    if basis:
        documents["design_basis"] = {**shared, **basis,
            "limitations": "Selected recorded parameters and source references only. Not a complete or approved design. "
                           "Verify scope, units, revisions and unresolved dependencies against authorized originals."}
    if identity.get("kind") == "house" and (strings := _terminals(result)):
        documents["terminal_schedule"] = {**shared, "strings": strings,
            "limitations": "Recorded polarity labels for strings with stored module membership. Field terminations, "
                           "inverter ports and construction suitability are not independently verified."}
    return documents

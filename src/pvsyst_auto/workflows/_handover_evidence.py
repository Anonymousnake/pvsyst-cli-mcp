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

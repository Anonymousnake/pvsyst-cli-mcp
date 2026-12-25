"""Produce model-scoped alternatives without promoting a catalogue to project facts."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace

from ._design_facts_extract import _MISSING, _add_unit, _key
from ._equipment_text import superseded


def _compatible(source, row, other, term):
    if term.group != row.group or term.equipment not in (None, row.equipment):
        return False
    if other.entry["kind"] not in {"design", "schedule", "datasheet"}:
        return False
    if superseded(other.metadata()):
        return False
    revisions = dict(row.rating_evidence).get("table_revision") or source.entry.get("revision"), other.entry.get("revision")
    return not all(revisions) or revisions[0] == revisions[1]


def _scoped_basis(source, row, rules, offers, open_exports):
    matches = []
    revision = source.entry.get("revision")
    for other, term in rules:
        if not _compatible(source, row, other, term):
            continue
        scope = offers.get((other.entry["id"], _key(row.model)))
        if scope:
            matches.append({**other.evidence(term), "scope_source": other.evidence(scope)})
        elif (revision and other.entry.get("revision") == revision and
              _key(dict(row.rating_evidence).get("status", "")) == "open" and
              len(open_exports[revision]) == 1 and len(open_exports[revision][source.entry["id"]]) == 2 and
              re.search(r"\bclauses apply to both open grades\b", " ".join(term.block.text.split()), re.I)):
            matches.append(other.evidence(term))
    return matches[0] if len(matches) == 1 else None


def associate_catalogue(rows):
    roles = defaultdict(set)
    definitions = []
    exports = set()
    rules = []
    curve_rules = []
    offers = {}
    open_exports = defaultdict(lambda: defaultdict(set))
    qualifiers = defaultdict(lambda: defaultdict(set))
    for source, row in rows:
        if row.label == "model" and row.model and row.rating_evidence:
            evidence = dict(row.rating_evidence)
            for key in ("manufacturer", "variant", "suffix", "region", "grid"):
                if key in evidence:
                    qualifiers[row.equipment, _key(row.model)][key].add(_key(evidence[key]))
            roles[_key(row.model)].add(row.equipment)
            if row.equipment == "inverter" and _key(dict(row.rating_evidence).get("status", "")) == "open":
                open_exports[source.entry.get("revision")][source.entry["id"]].add(_key(row.model))
        if row.label == "eta_definition" and row.original:
            definitions.append((source, row))
        if row.label == "active_equivalence" and row.original:
            rules.append((source, row))
        if row.label == "dc_load_basis" and row.original:
            curve_rules.append((source, row))
        if row.label == "offered_model" and row.original:
            offers[source.entry["id"], _key(row.value)] = row
        if dict(row.rating_evidence).get("unscaled_eta"):
            exports.add(source.entry["id"])
    for source, row in rows:
        if row.model and row.rating_evidence:
            details = qualifiers.get((row.equipment, _key(row.model)), {})
            ambiguous = [name for name, values in details.items()
                         if len(values) > 1 or name in {"suffix", "variant"} and any(values)]
            if ambiguous:
                row = replace(row, rating_evidence=(*row.rating_evidence, ("ambiguous_identity", ", ".join(ambiguous))))
        if row.label == "received_model" and row.original:
            matches = roles[_key(row.value)]
            if len(matches) != 1 or row.equipment and row.equipment not in matches:
                continue
            row = replace(row, label="model", model=row.value, equipment=next(iter(matches)),
                          rating_evidence=(("original_label", row.column), ("identity_register", 1)))
        if dict(row.rating_evidence).get("unscaled_eta") and len(exports) == len(definitions) == 1:
            other, term = definitions[0]
            revision = source.entry.get("revision")
            if _compatible(source, row, other, term) and (source is other or revision and revision == other.entry.get("revision")):
                context = dict(row.rating_evidence)
                del context["unscaled_eta"]
                context.update(unit="%", unit_source=other.evidence(term))
                row = replace(row, value=_add_unit(row.value, "%"), rating_evidence=tuple(context.items()))
        if row.model and row.label.startswith("inverter.efficiency_at_") and not dict(row.rating_evidence).get("basis"):
            basis = _scoped_basis(source, row, curve_rules, offers, open_exports)
            if basis:
                row = replace(row, rating_evidence=(*row.rating_evidence, ("load_basis_source", basis)))
        yield source, row
        if row.label == "inverter.nominal_ac_kw" and row.model and "header_line" in dict(row.rating_evidence):
            basis = _scoped_basis(source, row, rules, offers, open_exports)
            if basis:
                yield source, replace(row, label="inverter.max_ac_kw",
                                      rating_evidence=(*row.rating_evidence, ("basis_source", basis)))


def equipment_options(rows, selection, parse_value):
    options = {}
    for source, row in rows:
        if not row.model or not row.equipment or not row.rating_evidence:
            continue
        if _key(row.model) == _key(selection.get(row.equipment) or ""):
            continue
        key = row.equipment, _key(row.model), row.group
        evidence = source.evidence(row)
        option = options.setdefault(key, {"equipment": row.equipment, "model": row.model, "ratings": {}})
        if row.group:
            option["group"] = row.group
        if row.label == "model":
            if evidence.get("identity_register"):
                option.setdefault("identity_sources", []).append(evidence)
                continue
            option.setdefault("source", evidence)
            if evidence.get("document_status"):
                option["status"] = "superseded"
                option.setdefault("status_sources", []).append({**evidence, "line": evidence["document_status_line"],
                                                                "column": "document status"})
            elif evidence.get("status"):
                status = evidence["status"]
                option["status"] = status if _key(option.get("status", status)) == _key(status) else "conflict"
                option.setdefault("status_sources", []).append({**evidence, "line": evidence["status_line"],
                                                                "column": evidence["status_column"]})
            continue
        if not row.label.startswith(row.equipment + "."):
            continue
        try:
            value, raw, unit, canonical = parse_value(row.label, row.value)
            item = {"value": value, "unit": canonical, "raw_value": raw, "raw_unit": evidence.get("unit", unit),
                    "source": evidence}
            if "basis_source" in evidence:
                item.update(status="derived", depends_on=["inverter.nominal_ac_kw"])
            if superseded(evidence):
                item.update(status="superseded")
            if evidence.get("ambiguous_identity"):
                item.update(status="ambiguous", value=None)
                option["status"] = "ambiguous"
        except ValueError:
            item = {"value": None, "unit": evidence.get("unit", ""), "raw_value": row.value, "source": evidence,
                    "status": "unknown" if _key(row.value) in _MISSING else "invalid"}
        ratings = option["ratings"]
        if row.label not in ratings:
            ratings[row.label] = item
            continue
        previous = ratings[row.label]
        if "candidates" not in previous:
            previous["candidates"] = [previous.copy()]
        previous["candidates"].append(item)
        if item.get("status") == "unknown":
            continue
        if previous.get("status") == "unknown":
            ratings[row.label] = {**item, "candidates": previous["candidates"]}
        elif previous["value"] != item["value"]:
            previous.update(value=None, status="conflict")
    return [option for option in options.values() if option["ratings"]]

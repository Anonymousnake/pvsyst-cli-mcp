"""Reconcile physical measurements in their engineering contexts."""

from collections import defaultdict

from .. import domain
from ..domain.evidence import ISOLATED, equivalent, has_incompatible_units

_PHYSICAL = ("launch", "recommend")
_GRID = ("export_limit", "controller_limit", "approved_capacity")


def _wiring_disputes(facts):
    runs = defaultdict(list)
    sockets = defaultdict(list)
    for fact in facts:
        if fact.field != "installed_wiring":
            continue
        endpoint = fact.endpoint
        run = endpoint[0] if endpoint else None
        runs[fact.applicability, run].append(fact)
        if endpoint and fact.condition not in ISOLATED:
            sockets[fact.applicability, endpoint[1:]].append(fact)
    for group in runs.values():
        if len({fact.endpoint or fact.normalized for fact in group}) > 1:
            yield group
        energized = [fact for fact in group if fact.condition == "energized"]
        isolated = [fact for fact in group if fact.condition in ISOLATED]
        if energized and isolated:
            yield energized + isolated
    for group in sockets.values():
        if len({fact.endpoint[0] for fact in group}) > 1:
            yield group


def _measurements(facts, field_ids):
    groups = defaultdict(list)
    for fact in facts:
        if fact.field in _GRID or fact.field in ("installed_wiring", "dxf_ring", "roof_section"):
            continue
        if fact.fact_id in field_ids:
            # Compiled table dimensions and their input survey describe different quantities.
            key = fact.context
        elif fact.field in ("site", "total_quantity") or fact.scope == "plane":
            key = fact.field, fact.scope, fact.applicability
        else:
            key = fact.context
        groups[key].append(fact)
    for group in groups.values():
        if len(group) > 1 and not equivalent(group):
            yield group


def _conflicts(facts, field_ids):
    for conflict in domain.grid_conflicts(facts):
        yield domain.Hold(conflict.code, conflict.conflict_id, "project", _PHYSICAL,
                          conflict.candidate_ids, conflict.remedy)
    for group in (*_wiring_disputes(facts), *_measurements(facts, field_ids)):
        first = group[0]
        installed = first.field in ("installed_wiring", "string_state") or any(
            item.condition == "installed" for item in group)
        code = "installed_contradiction" if installed else "safety"
        yield domain.Hold(code, first.field, first.scope, _PHYSICAL,
                          tuple(f.fact_id for f in group), f"Reconcile conflicting {first.field} measurements.")


def reconcile(source, scope, *, candidate_id="base"):
    """Select resolved measurements. Never promote an obsolete or contested citation."""
    resolved = None
    field_ids = set()
    holds = []
    if isinstance(source, domain.EvidenceLedger):
        domain.require(source.scope == scope, "wrong project scope")
        resolved = set(source.resolved_ids)
        field_ids = {link.fact_id for link in source.derivations if link.rule == "field"}
        holds.extend(h for h in source.holds.holds if h.scope != "commercial")
    elif has_incompatible_units(source.diagnostics):
        holds.append(domain.Hold("incompatible_units", scope, "project", _PHYSICAL,
                                 tuple(sorted({s.source_id for s in source.sources})), "Correct incompatible units."))
    facts = tuple(f for f in source.facts if f.scope != "commercial"
                  and (resolved is None or f.fact_id in resolved)
                  and (f.scope != "project" or f.applicability == scope)
                  and (not f.model_column.startswith("candidate=") or f.model_column == "candidate=" + candidate_id))
    holds.extend(_conflicts(facts, field_ids))
    return facts, domain.HoldSet(tuple(holds))

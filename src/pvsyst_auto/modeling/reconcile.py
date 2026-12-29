"""Resolve active evidence without deriving physical inputs from local observations."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from pvsyst_auto.domain import (
    FIELD_SPECS, AuthorizedChange, CandidateFact, ConflictRecord, ConstraintPolicy, Equipment,
    EvidenceChoice, EvidenceLedger, ExtractionBatch, Hold, HoldSet, InstalledWiring, ParentLineage,
    PhysicalIntent, Plane, ProjectSpec, ProposedWiring, ZeroLossBasis, fingerprint,
)
from pvsyst_auto.domain.physical import ChangeField, Requirement
from pvsyst_auto.domain.values import Purpose, Value, distinct, require


_PHYSICAL = ("launch", "compare", "recommend", "construct", "quote")
_COMMERCIAL = ("compare", "recommend", "quote")
_GRID = ("approved_capacity", "export_limit")
_SINGLETONS = (*_GRID, "site", "total_quantity", "installed_wiring")


@dataclass(frozen=True, slots=True)
class ReconciliationIntent(Value):
    """One explicit (source_id, revision) per source; citations are active fact IDs."""

    purpose: Purpose
    scope: str
    family: Literal["fixed_ground", "ci_roof"]
    active_revisions: tuple[tuple[str, str], ...]
    budget: int
    allowed_candidates: tuple[str, ...]
    physical_intent: PhysicalIntent | None = None
    planes: tuple[Plane, ...] = ()
    equipment: tuple[Equipment, ...] = ()
    wiring: InstalledWiring | ProposedWiring | None = None
    parent: ParentLineage | None = None
    authority_ids: tuple[str, ...] = ()
    locked_fields: tuple[ChangeField, ...] = ()
    changes: tuple[AuthorizedChange, ...] = ()
    required_evidence: tuple[Requirement, ...] = ("native_readback",)
    zero_loss_comparison_basis: ZeroLossBasis | None = None

    def _check(self):
        require(all(len(pair) == 2 for pair in self.active_revisions), "provide source and revision pairs")
        distinct((source for source, revision in self.active_revisions), "active source revisions")
        distinct(self.allowed_candidates, "allowed candidates")
        distinct(self.authority_ids, "authority citations", required=False)
        distinct((plane.plane_id for plane in self.planes), "planes", required=False)
        distinct(((item.kind, item.model) for item in self.equipment), "equipment", required=False)
        require(self.budget >= 0, "negative budget")
        require(self.parent is None or self.purpose == "revision", "unexpected parent")
        if self.wiring is not None:
            installed = type(self.wiring) is InstalledWiring
            require(installed == (self.purpose == "as_built"), "use installed or proposed wiring for purpose")


def _active_batch(batch, intent):
    active = dict(intent.active_revisions)
    sources = tuple(source for source in batch.sources if active.get(source.source_id) == source.revision)
    require(active.keys() == {source.source_id for source in batch.sources},
            "specify one active revision for every source")
    require(len(sources) == len(active), "stale source: supply the exact active revision")
    facts = tuple(fact for fact in batch.facts if active[fact.source_id] == fact.revision)
    return ExtractionBatch(sources, facts, batch.diagnostics)


def _context(fact):
    return fact.field, fact.scope, fact.applicability, fact.condition, fact.model_column


def _equivalent(group):
    spec = FIELD_SPECS[group[0].field]
    values = [fact.normalized for fact in group]
    if spec.value_type == "text":
        return len(set(values)) == 1
    return max(values) - min(values) <= spec.tolerance


def _applicable(facts, intent):
    planes = {plane.plane_id for plane in intent.planes}
    for fact in facts:
        if fact.scope in ("project", "commercial") and fact.applicability != intent.scope:
            continue
        if fact.scope == "plane" and planes and fact.applicability not in planes:
            require(fact.fact_id not in intent.authority_ids, "roof authority does not cover plane")
            continue
        yield fact


def _groups(facts):
    groups = defaultdict(list)
    singletons = defaultdict(list)
    for fact in facts:
        installed_plane = fact.field in ("geometry", "roof_section") and fact.condition == "installed"
        if fact.field in _SINGLETONS or installed_plane:
            singletons[fact.field, fact.applicability].append(fact)
        else:
            groups[_context(fact)].append(fact)
    for group in singletons.values():
        if not _equivalent(group):
            yield group
        else:
            for fact in group:
                groups[_context(fact)].append(fact)
    yield from groups.values()


def _conflict(group: list[CandidateFact], basis: str) -> ConflictRecord:
    field = group[0].field
    actions = _COMMERCIAL if group[0].scope == "commercial" else _PHYSICAL
    if _equivalent(group):
        code = "equivalent"
        remedy = "Preserve every equivalent citation."
    elif any(fact.condition == "installed" for fact in group):
        code = "installed_contradiction"
        remedy = f"Correct the installed {field} record at source."
    elif field in _GRID:
        code = "grid_authority"
        remedy = f"Obtain a corrected grid authority for {field}."
    elif FIELD_SPECS[field].conflict_policy == "selectable":
        code = "selectable"
        remedy = f"Select a cited {field} alternative with scoped authority and rationale."
    else:
        code = "missing_identity" if field in ("site", "equipment", "authorization") else "safety"
        remedy = f"Correct conflicting {field} evidence at source and resubmit."
    ids = tuple(sorted(fact.fact_id for fact in group))
    identity = fingerprint("source-conflict", basis, ids)
    return ConflictRecord(identity, code, ids, actions, remedy)


def _resolve(facts, basis, choices):
    latest = {choice.conflict_id: choice.candidate_id for choice in choices}
    resolved = {}
    conflicts = []
    holds = []
    for group in _groups(facts):
        if len(group) == 1:
            resolved[group[0].fact_id] = group[0]
            continue
        conflict = _conflict(group, basis)
        conflicts.append(conflict)
        selected = latest.get(conflict.conflict_id)
        if conflict.code == "equivalent":
            resolved.update((fact.fact_id, fact) for fact in group)
        elif selected is not None:
            require(conflict.code == "selectable", "non-waivable conflict: correct the source")
            require(selected in conflict.candidate_ids, "ineligible candidate")
            winner = next(fact for fact in group if fact.fact_id == selected)
            resolved.update((fact.fact_id, fact) for fact in group if _equivalent((winner, fact)))
        else:
            code = "unresolved_conflict" if conflict.code == "selectable" else conflict.code
            holds.append(Hold(code, conflict.conflict_id, group[0].scope, conflict.affected_actions,
                              conflict.candidate_ids, conflict.remedy))
    return resolved, tuple(conflicts), holds


def _physical_gaps(physical, fields, resolved):
    if physical is None:
        yield "physical_intent"
        return
    if physical.site_fact_id not in resolved:
        yield "site"
    if physical.quantity_fact_id not in resolved:
        yield "total_quantity"
    if physical.export_fact_id is not None and physical.export_fact_id not in resolved:
        yield "export_limit"
    if "export_limit" in fields and physical.export_fact_id is None:
        yield "export_limit"


def _wiring_gaps(intent, resolved, authority_ids):
    wiring = intent.wiring
    if wiring is None:
        yield "wiring"
    if intent.purpose == "revision" and intent.parent is None:
        yield "parent_lineage"
    if intent.purpose == "as_built":
        installed = {key for key, fact in resolved.items() if fact.field == "installed_wiring"}
        if not installed or (wiring and not set(wiring.supporting_fact_ids) <= installed):
            yield "installed_wiring"
    else:
        proposals = {key for key in authority_ids if resolved[key].field == "authorization"}
        if not proposals or (wiring and not set(wiring.authorization_ids) <= proposals):
            yield "authorization"


def _missing_fields(intent, resolved, authority_ids):
    fields = {fact.field for fact in resolved.values()}
    yield from {"site", "total_quantity", "geometry", "tariff"} - fields
    yield from _physical_gaps(intent.physical_intent, fields, resolved)
    yield from _wiring_gaps(intent, resolved, authority_ids)
    if not intent.planes or any(plane.geometry_fact_id not in resolved for plane in intent.planes):
        yield "geometry"
    if {item.kind for item in intent.equipment} != {"inverter", "module"}:
        yield "equipment"
    if any(item.fact_id not in resolved for item in intent.equipment):
        yield "equipment"


def _gap_hold(field, intent, facts, sources):
    evidence = tuple(fact.fact_id for fact in facts if fact.field == field)
    evidence = evidence or tuple(source.source_id for source in sources)
    if field == "tariff":
        actions = _COMMERCIAL if "settlement" in intent.required_evidence else ("quote",)
        return Hold("commercial_gap", field, "commercial", actions, evidence, "Supply a scoped tariff.")
    spec = FIELD_SPECS.get(field)
    scope = spec.scopes[0] if spec else "project"
    code = "missing_identity" if field in ("site", "equipment") else "missing_coverage"
    if field == "export_limit":
        code = "grid_authority"
    return Hold(code, field, scope, _PHYSICAL, evidence, f"Supply explicit, cited {field} for this project.")


def _authorities(intent, facts, resolved, conflicts):
    permitted = ("authorization", "study_only_authority", "zero_loss_comparison_basis")
    eligible = {fact.fact_id for fact in facts if fact.field in permitted}
    disputed = {key for conflict in conflicts for key in conflict.candidate_ids}
    require(set(intent.authority_ids) <= eligible & (resolved.keys() | disputed),
            "unresolved or stale authority citation")
    return tuple(key for key in intent.authority_ids if key in resolved)


def _roof_restrictions(intent, resolved):
    if intent.family != "ci_roof":
        return
    for plane in intent.planes:
        authority = resolved.get(plane.roof_authority_id)
        if authority is None:
            yield Hold("roof_authority_missing", plane.plane_id, "plane", _PHYSICAL,
                       (plane.geometry_fact_id,), "Document the section or cite explicit study-only authority.")
        elif authority.field == "study_only_authority":
            yield Hold("sensitivity_only", plane.plane_id, "plane", ("recommend", "construct", "quote"),
                       (authority.fact_id,), "Obtain documented roof section authority before making claims.")


def _check_inventory(intent):
    counts = {plane.plane_id: 0 for plane in intent.planes}
    modules = {item.model for item in intent.equipment if item.kind == "module"}
    for string in intent.wiring.topology.strings:
        require(string.plane_id in counts, "unknown wiring plane")
        require(string.module_model in modules, "unknown wiring module")
        counts[string.plane_id] += string.module_count
    require(sum(counts.values()) == intent.physical_intent.module_count, "module inventory mismatch")
    for plane in intent.planes:
        require(0 < counts[plane.plane_id] <= plane.module_capacity, "plane inventory mismatch")


def reconcile(batch: ExtractionBatch, intent: ReconciliationIntent, choices: tuple[EvidenceChoice, ...]) -> tuple[
    EvidenceLedger, ProjectSpec | None, ConstraintPolicy
]:
    """Project the active revisions into a ledger; never arbitrate an installed contradiction."""
    require(type(batch) is ExtractionBatch and type(intent) is ReconciliationIntent, "invalid reconciliation input")
    require(type(choices) is tuple and all(type(choice) is EvidenceChoice for choice in choices),
            "supply immutable evidence choices")
    active = _active_batch(batch, intent)
    facts = tuple(_applicable(active.facts, intent))
    ordered = tuple(sorted(facts, key=lambda fact: fact.fact_id))
    basis = fingerprint("choice-basis", active.sources, ordered, active.diagnostics, intent.purpose, intent.scope)
    resolved, conflicts, restrictions = _resolve(facts, basis, choices)
    authority_ids = _authorities(intent, facts, resolved, conflicts)
    gaps = set(_missing_fields(intent, resolved, authority_ids))
    restrictions.extend(_gap_hold(field, intent, facts, active.sources) for field in gaps)
    restrictions.extend(_roof_restrictions(intent, resolved))
    holds = HoldSet(tuple(restrictions))
    ledger = EvidenceLedger(active.sources, active.facts, intent.purpose, intent.scope, authority_ids,
                            tuple(resolved), conflicts, choices, (), tuple(gaps), active.diagnostics, holds)
    policy = ConstraintPolicy(ledger, intent.locked_fields, intent.changes, intent.required_evidence,
                              intent.budget, intent.allowed_candidates, intent.zero_loss_comparison_basis, holds)
    if holds.prohibits("launch"):
        return ledger, None, policy
    _check_inventory(intent)
    spec = ProjectSpec(ledger, intent.family, intent.physical_intent, intent.planes, intent.equipment,
                       intent.wiring, intent.parent, holds)
    return ledger, spec, policy

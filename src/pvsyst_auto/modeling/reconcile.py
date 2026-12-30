"""Resolve active evidence without deriving physical inputs from local observations."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Literal, get_args

from pvsyst_auto.domain import (
    FIELD_SPECS, AuthorizedChange, BlockDisposition, CandidateFact, ConflictRecord, ConstraintPolicy, Equipment,
    EvidenceChoice, EvidenceLedger, ExtractionBatch, ExtractionGap, GrantClaim, Hold, HoldSet,
    InstalledWiring, Instrument, OptionDeltaSpec, ParentLineage, PhysicalIntent, Plane, ProjectSpec,
    ProposedWiring, RestrictionClaim, ReviewAttestation, SourceBlock, SourceDocument, TariffBand,
    TypedDiagnostic, ZeroLossBasis, fingerprint,
)
from pvsyst_auto.domain.evidence import (
    ISOLATED, SETTLEMENT_FIELDS, equivalent, grid_conflicts, has_incompatible_units, unbound_controllers,
)
from pvsyst_auto.domain.physical import ChangeField, Requirement
from pvsyst_auto.domain.values import Digest, HoldCode, Purpose, Use, Value, distinct, require

from .roof import roof_holds


_PHYSICAL = ("launch", "compare", "recommend", "construct", "quote")
_COMMERCIAL = ("compare", "recommend", "quote")
_SINGLETONS = ("site", "total_quantity")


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
    documents: tuple[SourceDocument, ...] = ()
    blocks: tuple[SourceBlock, ...] = ()
    instruments: tuple[Instrument, ...] = ()
    grants: tuple[GrantClaim, ...] = ()
    restrictions: tuple[RestrictionClaim, ...] = ()
    deltas: tuple[OptionDeltaSpec, ...] = ()
    tariffs: tuple[TariffBand, ...] = ()
    dispositions: tuple[BlockDisposition, ...] = ()
    reviews: tuple[ReviewAttestation, ...] = ()
    extraction_gaps: tuple[ExtractionGap, ...] = ()
    typed_diagnostics: tuple[TypedDiagnostic, ...] = ()
    assurance_level: Literal["machine_structured", "independently_reviewed", "operator_interpreted"] = "machine_structured"
    granted_uses: tuple[Use, ...] = ()
    disclosure_sha256: Digest | None = None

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
        require(all(type(item) is GrantClaim for item in self.grants), "typed grants required")
        require(all(type(item) is RestrictionClaim for item in self.restrictions), "typed restrictions required")
        require(all(type(item) is TypedDiagnostic for item in self.typed_diagnostics), "typed diagnostics required")


def _active_batch(batch, intent):
    active = dict(intent.active_revisions)
    sources = tuple(source for source in batch.sources if active.get(source.source_id) == source.revision)
    require(active.keys() == {source.source_id for source in batch.sources},
            "specify one active revision for every source")
    require(len(sources) == len(active), "stale source: supply the exact active revision")
    facts = tuple(fact for fact in batch.facts if active[fact.source_id] == fact.revision)
    return ExtractionBatch(sources, facts, batch.diagnostics)


def _provenance(batch, active, intent):
    """Keep rejected citations auditable without promoting obsolete revisions into active evidence."""
    if len(batch.sources) == len(active.sources):
        return active
    cited = {item.fact_id for item in intent.equipment}
    for plane in intent.planes:
        cited.update((plane.geometry_fact_id, plane.roof_authority_id))
    physical = intent.physical_intent
    if physical:
        cited.update((physical.site_fact_id, physical.quantity_fact_id, physical.export_fact_id))
    if type(intent.wiring) is InstalledWiring:
        cited.update(intent.wiring.supporting_fact_ids)
    revisions = set(intent.active_revisions)
    revisions.update((fact.source_id, fact.revision) for fact in batch.facts if fact.fact_id in cited)
    sources = tuple(item for item in batch.sources if (item.source_id, item.revision) in revisions)
    facts = tuple(item for item in batch.facts if (item.source_id, item.revision) in revisions)
    return ExtractionBatch(sources, facts, active.diagnostics)


def _applicable(facts, intent):
    planes = {plane.plane_id for plane in intent.planes}
    named = any(fact.field == "candidate" and fact.applicability == intent.scope for fact in facts)
    for fact in facts:
        if fact.scope in ("project", "commercial") and fact.applicability != intent.scope:
            continue
        if not named and fact.scope == "plane" and planes and fact.applicability not in planes:
            require(fact.fact_id not in intent.authority_ids, "roof authority does not cover plane")
            continue
        yield fact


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


def _proposal_totals(facts, purpose):
    candidates = {(fact.applicability, fact.model_column) for fact in facts if fact.field == "candidate"
                  and fact.model_column == "candidate=" + fact.normalized}
    installed = {fact.source_id for fact in facts if fact.field == "installed_wiring" and not fact.endpoint}
    proposed = {(fact.source_id, fact.model_column) for fact in facts if fact.field == "local_quantity"
                and fact.scope == "string" and fact.condition == "declared" and fact.source_id not in installed}
    totals = [fact for fact in facts if fact.field == "total_quantity"]
    common = {fact.applicability for fact in totals if fact.condition != "declared"
              or (fact.applicability, fact.model_column) not in candidates}
    return {fact.fact_id for fact in totals if (purpose != "as_built" and fact.applicability not in common)
            or (installed and fact.condition == "declared" and (fact.applicability, fact.model_column) in candidates
                and (fact.source_id, fact.model_column) in proposed)}


def _groups(facts, purpose):
    disputed = set()
    emitted = set()
    for group in _wiring_disputes(facts):
        ids = frozenset(fact.fact_id for fact in group)
        if ids not in emitted:
            emitted.add(ids)
            disputed.update(ids)
            yield group
    groups = defaultdict(list)
    singletons = defaultdict(list)
    proposals = _proposal_totals(facts, purpose)
    for fact in facts:
        if fact.fact_id in disputed:
            continue
        installed_plane = fact.field in ("geometry", "roof_section", "plane_origin") and fact.condition == "installed"
        if (fact.field in _SINGLETONS and fact.fact_id not in proposals) or installed_plane:
            singletons[fact.field, fact.applicability].append(fact)
        else:
            groups[fact.context].append(fact)
    for group in singletons.values():
        if not equivalent(group):
            yield group
        else:
            for fact in group:
                groups[fact.context].append(fact)
    yield from groups.values()


def _conflict(group: list[CandidateFact], basis: str) -> ConflictRecord:
    field = group[0].field
    actions = _COMMERCIAL if group[0].scope == "commercial" else _PHYSICAL
    if equivalent(group):
        code = "equivalent"
        remedy = "Preserve every equivalent citation."
    elif field in SETTLEMENT_FIELDS:
        code = "commercial_dispute"
        remedy = f"Supply one signed settlement instruction for the same account and period, correcting {field}."
    elif field in ("installed_wiring", "string_state") or any(fact.condition == "installed" for fact in group):
        code = "installed_contradiction"
        remedy = f"Correct the installed {field} record at source."
    elif FIELD_SPECS[field].conflict_policy == "selectable":
        code = "selectable"
        remedy = f"Select a cited {field} alternative with scoped authority and rationale."
    else:
        code = "missing_identity" if field in ("site", "equipment", "authorization") else "safety"
        remedy = f"Correct conflicting {field} evidence at source and resubmit."
    ids = tuple(sorted(fact.fact_id for fact in group))
    identity = fingerprint("source-conflict", basis, ids)
    return ConflictRecord(identity, code, ids, actions, remedy)


def _resolve(facts, basis, choices, purpose):
    latest = {choice.conflict_id: choice.candidate_id for choice in choices}
    resolved = {}
    conflicts = list(grid_conflicts(facts))
    holds = []
    disputed = set()
    for conflict in conflicts:
        require(conflict.conflict_id not in latest, "non-waivable conflict: correct the source")
        disputed.update(conflict.candidate_ids)
        holds.append(Hold(conflict.code, conflict.conflict_id, "project", conflict.affected_actions,
                          conflict.candidate_ids, conflict.remedy))
    for group in _groups(tuple(fact for fact in facts if fact.fact_id not in disputed), purpose):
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
            resolved.update((fact.fact_id, fact) for fact in group if equivalent((winner, fact)))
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
        claims = {key: fact for key, fact in resolved.items() if fact.field == "installed_wiring"}
        installed = {key for key, fact in claims.items() if fact.condition == "installed" and not fact.endpoint}
        citations = set(wiring.supporting_fact_ids) if wiring else set(claims)
        if not citations <= claims.keys() or not installed.intersection(citations):
            yield "installed_wiring"
        elif any(fact.condition in ISOLATED for fact in claims.values()) or any(
            fact.field == "string_state" and fact.normalized == "disconnected" for fact in resolved.values()
        ):
            yield "installed_wiring"
    else:
        proposals = {key for key in authority_ids if resolved[key].field == "authorization"}
        if not proposals or (wiring and not set(wiring.authorization_ids) <= proposals):
            yield "authorization"


def _missing_fields(intent, resolved, authority_ids):
    fields = {fact.field for fact in resolved.values()}
    yield from {"site", "total_quantity", "geometry"} - fields
    if not intent.tariffs and "tariff" not in fields:
        yield "tariff"
    yield from _physical_gaps(intent.physical_intent, fields, resolved)
    if any(unbound_controllers(resolved.values())):
        yield "export_limit"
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
        missing = tuple(unbound_controllers(facts))
        if missing:
            return Hold(code, field, scope, _PHYSICAL, missing,
                        "Supply utility export approval for the commissioned meter and effective period.")
    return Hold(code, field, scope, _PHYSICAL, evidence, f"Supply explicit, cited {field} for this project.")


def _authorities(intent, facts, resolved, conflicts):
    permitted = ("authorization", "study_only_authority", "zero_loss_comparison_basis")
    eligible = {fact.fact_id for fact in facts if fact.field in permitted}
    disputed = {key for conflict in conflicts for key in conflict.candidate_ids}
    require(set(intent.authority_ids) <= eligible & (resolved.keys() | disputed),
            "unresolved or stale authority citation")
    return tuple(key for key in intent.authority_ids if key in resolved)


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


def _active_claims(claims):
    superseded = {item.supersedes for item in claims if item.supersedes}
    return tuple(item for item in claims if item.claim_id not in superseded)


def _safe_hold(code, subject, scope, uses, evidence, remedy):
    valid = code if code in get_args(HoldCode) else "unresolved_conflict"
    try:
        return Hold(valid, subject, scope, tuple(uses), tuple(evidence), remedy)
    except ValueError:
        return Hold("unresolved_conflict", subject, scope, tuple(uses), tuple(evidence), remedy)


def _diagnostic_code(code, uses):
    if code in ("incompatible_units", "grid_authority", "commercial_gap", "safety"):
        return code
    if code in ("coverage_incomplete", "extraction_gap", "missing_text_layer", "unsupported_format") \
            and {"launch", "recommend"} <= set(uses):
        return "missing_coverage"
    return "unresolved_conflict"


def _typed_holds(intent, sources):
    holds = []
    for claim in _active_claims(intent.restrictions):
        if claim.prohibited_uses:
            holds.append(_safe_hold(claim.code, claim.subject, claim.scope,
                                    claim.prohibited_uses, (claim.claim_id,),
                                    "Resolve the active typed restriction claim."))
    for diagnostic in intent.typed_diagnostics:
        if diagnostic.prohibited_uses:
            code = _diagnostic_code(diagnostic.code, diagnostic.prohibited_uses)
            ids = diagnostic.source_ids or tuple(source.source_id for source in sources)
            holds.append(_safe_hold(code, diagnostic.subject, diagnostic.scope,
                                    diagnostic.prohibited_uses, ids, diagnostic.detail))
    for gap in intent.extraction_gaps:
        if gap.blocks_launch:
            holds.append(_safe_hold("missing_coverage", gap.locator, "project", _PHYSICAL,
                                    (gap.source_id,), gap.detail))
    return tuple(holds)


def _granted_uses(ledger, intent):
    requested = set(intent.granted_uses)
    if not ledger.grants:
        return requested
    issued = {i.instrument_id for i in ledger.instruments if i.project_id == intent.scope
              and i.signed and i.state == "issued"}
    granted = set()
    for claim in ledger.active_grants:
        if (claim.disposition != "grant" or claim.project_id != intent.scope
                or claim.purpose != intent.purpose or claim.instrument_id not in issued):
            continue
        if claim.candidates and set(claim.candidates) != set(intent.allowed_candidates):
            continue
        if claim.start_limit is None or intent.budget <= claim.start_limit:
            granted.update(claim.granted_uses)
    return granted & requested if requested else granted


def _policy(ledger, intent, holds):
    """Bind permissions and disclosure to the ledger that actually carries the reviews."""
    granted = _granted_uses(ledger, intent)
    reviewed = granted & ledger.trusted_uses
    accountable = {use for review in ledger.reviews if review.trusted and review.verdict == "agree"
                   and review.method in ("engineer", "external_attestation") for use in review.reviewed_uses}
    uses = tuple(tuple(sorted(group)) for group in (granted, reviewed, reviewed & accountable))
    disclosure = intent.disclosure_sha256 or fingerprint("disclosure", ledger.grants, ledger.restrictions,
                                                         ledger.dispositions, ledger.reviews, *uses)
    return ConstraintPolicy(ledger, intent.locked_fields, intent.changes, intent.required_evidence,
                            intent.budget, intent.allowed_candidates, intent.zero_loss_comparison_basis,
                            holds, *uses, disclosure)


def _ledger_extras(intent):
    return {
        "documents": intent.documents, "blocks": intent.blocks, "instruments": intent.instruments,
        "grants": intent.grants, "restrictions": intent.restrictions, "deltas": intent.deltas,
        "tariffs": intent.tariffs, "dispositions": intent.dispositions, "reviews": intent.reviews,
        "extraction_gaps": intent.extraction_gaps, "typed_diagnostics": intent.typed_diagnostics,
        "assurance_level": intent.assurance_level,
    }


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
    resolved, conflicts, restrictions = _resolve(facts, basis, choices, intent.purpose)
    authority_ids = _authorities(intent, facts, resolved, conflicts)
    gaps = set(_missing_fields(intent, resolved, authority_ids))
    restrictions.extend(_gap_hold(field, intent, facts, active.sources) for field in gaps)
    if has_incompatible_units(active.diagnostics) or has_incompatible_units(intent.typed_diagnostics):
        sources = tuple(source.source_id for source in active.sources)
        restrictions.append(Hold("incompatible_units", "incompatible_units", "project", _PHYSICAL, sources,
                                 "Correct the incompatible grid or electrical unit before launch."))
    typed_holds = _typed_holds(intent, active.sources)
    holds = HoldSet(tuple(restrictions) + typed_holds)
    provenance = _provenance(batch, active, intent)
    ledger = EvidenceLedger(provenance.sources, provenance.facts, intent.purpose, intent.scope, authority_ids,
                            tuple(resolved), conflicts, choices, (), tuple(gaps), active.diagnostics, holds,
                            **_ledger_extras(intent))
    covered = tuple(plane for plane in intent.planes if plane.geometry_fact_id in resolved)
    if intent.family == "ci_roof" and covered:
        holds = holds | roof_holds(ledger, covered)
        ledger = replace(ledger, holds=holds)
    policy = _policy(ledger, intent, holds)
    if holds.prohibits("launch"):
        return ledger, None, policy
    _check_inventory(intent)
    spec = ProjectSpec(ledger, intent.family, intent.physical_intent, intent.planes, intent.equipment,
                       intent.wiring, intent.parent, holds)
    return ledger, spec, policy

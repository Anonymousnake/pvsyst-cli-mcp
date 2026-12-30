"""Compile typed documentary authority and scoped obligations without interpreting prose."""

from collections import defaultdict
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from typing import get_args

from .. import domain
from ..domain import fingerprint, require
from ..domain.evidence import SETTLEMENT_FIELDS, equivalent


_USES = get_args(domain.Use)
_COMMERCIAL = ("compare", "recommend", "quote")
_OFFER = {"capital_cost", "incremental_cost", "annual_opex", "incremental_opex", "quote_id",
          "issue_date", "valid_until", "offer_status"}


def _ordered(uses):
    return tuple(use for use in _USES if use in uses)


def _eligible(instrument):
    return instrument.state == "issued" and instrument.signed


def _authority(claim, instrument):
    body = claim.body
    if isinstance(body, (domain.GrantClaim, domain.OptionDeltaSpec)):
        return instrument.role == "owner"
    if claim.grid:
        if claim.grid.field == "controller_limit":
            return instrument.role in ("installer", "grid")
        return instrument.role == "grid"
    if isinstance(body, domain.TariffBand):
        return instrument.role in ("commercial", "owner", "grid")
    if isinstance(body, domain.CandidateFact):
        return instrument.role == domain.FIELD_SPECS[body.field].authority
    return instrument.role != "reviewer"


def _authority_hint(claim):
    body = claim.body
    if isinstance(body, (domain.GrantClaim, domain.OptionDeltaSpec)):
        return "Cite owner authority for this claim."
    if claim.grid:
        roles = "installer or grid" if claim.grid.field == "controller_limit" else "grid"
        return f"Cite {roles} authority for {claim.grid.field}."
    if isinstance(body, domain.TariffBand):
        return "Cite commercial, owner, or grid authority for tariff bands."
    if isinstance(body, domain.CandidateFact):
        return f"Cite {domain.FIELD_SPECS[body.field].authority} authority for {body.field}."
    return "Cite authority for this quantity."


def _context(claim):
    body = claim.body
    if isinstance(body, domain.GrantClaim):
        return body.project_id, body.purpose
    if isinstance(body, domain.RestrictionClaim):
        return body.scope, body.subject, body.code, body.locked_field
    if isinstance(body, domain.CandidateFact):
        return body.field, claim.context
    if isinstance(body, domain.TariffBand):
        return body.account, body.direction, tuple(sorted(body.months)), body.start_minute, body.end_minute, body.day_type
    return body.candidate_id, body.base_type, body.base_ref


def history(claims, instruments):
    """Order successors after retained predecessors. Every chain has a single current tip."""
    by_id = {c.claim_id: c for c in claims}
    replaced = set()
    graph = TopologicalSorter()
    for claim in claims:
        graph.add(claim.claim_id)
        if not claim.supersedes:
            continue
        prior = by_id.get(claim.supersedes)
        require(prior and prior.claim_id not in replaced, "supersession_invalid: missing or forked predecessor")
        require(type(prior.body) is type(claim.body) and prior.option == claim.option
                and _context(prior) == _context(claim), "supersession_invalid: different scope or quantity")
        issuer, previous = instruments[claim.instrument_id], instruments[prior.instrument_id]
        require(_eligible(issuer) and _authority(claim, issuer) and issuer.role == previous.role,
                "supersession_invalid: unauthorized issuer")
        require(not issuer.issued_date or not previous.issued_date or issuer.issued_date >= previous.issued_date,
                "supersession_invalid: reversed dates")
        graph.add(claim.claim_id, prior.claim_id)
        replaced.add(prior.claim_id)
    try:
        ordered = tuple(by_id[key] for key in graph.static_order())
    except CycleError as error:
        raise ValueError("supersession_invalid: cycle") from error
    return ordered, tuple(c for c in ordered if c.claim_id not in replaced)


class _Obligations:
    def __init__(self):
        self.holds = []
        self.diagnostics = []
        self.conflicts = []

    def block(self, code, subject, scope, sources, remedy, uses, hold_code="unresolved_conflict", evidence=()):
        ids = tuple(sorted(set(sources)))
        self.diagnostics.append(domain.TypedDiagnostic(code, subject, scope, ids, remedy, uses))
        if uses:
            self.holds.append(domain.Hold(hold_code, subject, scope, uses, evidence or ids, remedy))

    def restrict(self, body, sources):
        if not body.prohibited_uses:
            return
        remedy = "Respect the current restriction or obtain a signed successor."
        terms = body.subject, body.scope, body.prohibited_uses, (body.claim_id,), remedy
        try:
            hold = domain.Hold(body.code, *terms)
        except ValueError:
            # Documentary codes may be custom or narrower than the named domain hold.
            hold = domain.Hold("unresolved_conflict", *terms)
        self.holds.append(hold)
        self.diagnostics.append(domain.TypedDiagnostic("prohibited_action", body.subject, body.scope,
                                                      tuple(sorted(set(sources))), remedy, body.prohibited_uses))

    def coverage(self, blocks, gaps, dispositions):
        for gap in gaps:
            code = gap.code if gap.code in get_args(domain.DiagnosticCode) else "extraction_gap"
            self.block(code, gap.locator, "project", (gap.source_id,), gap.detail,
                       _USES if gap.blocks_launch else (), "missing_coverage")
        for item in dispositions:
            if item.kind == "unresolved":
                source = blocks[item.block_id - 1].source_id
                self.block("coverage_incomplete", f"block {item.block_id}", "project", (source,),
                           "Resolve the cited span before using this evidence.", _USES, "missing_coverage")

    def conflict(self, code, facts, remedy, *, key=None):
        ids = tuple(sorted(f.fact_id for f in facts))
        scope = facts[0].scope
        uses = _COMMERCIAL if scope == "commercial" else _USES
        identity = fingerprint("intake-conflict", code, ids, key)
        record = domain.ConflictRecord(identity, code, ids, uses, remedy)
        self.conflicts.append(record)
        if code == "equivalent":
            return
        hold_code = "unresolved_conflict" if code == "selectable" else code
        diagnostic = "commercial_gap" if scope == "commercial" else "safety"
        if code == "grid_authority":
            diagnostic = code
        self.block(diagnostic, identity, scope, (f.source_id for f in facts), remedy, uses, hold_code, ids)


def _affected(claim):
    body = claim.body
    if isinstance(body, domain.GrantClaim):
        return "project", claim.uses
    if isinstance(body, domain.TariffBand) or getattr(body, "scope", None) == "commercial":
        return "commercial", _COMMERCIAL
    return getattr(body, "scope", "project"), _USES


def _authorized(active, instruments, obligations):
    granted = set()
    qualified = []
    for claim in active:
        body = claim.body
        issuer = instruments[claim.instrument_id]
        sources = tuple(a.source_id for a in claim.anchors + issuer.anchors)
        if isinstance(body, domain.RestrictionClaim):
            obligations.restrict(body, sources)
            continue
        scope, uses = _affected(claim)
        if not _eligible(issuer):
            obligations.block("unsigned_instrument", claim.claim_id, scope, sources,
                              "Obtain a signed, issued instrument.", uses, evidence=(claim.claim_id,))
            continue
        if not _authority(claim, issuer):
            obligations.block("scope_mismatch", claim.claim_id, scope, sources,
                              _authority_hint(claim), uses, evidence=(claim.claim_id,))
            continue
        if isinstance(body, domain.GrantClaim):
            if body.disposition != "grant":
                obligations.block("prohibited_action", claim.claim_id, scope, sources,
                                  "Obtain an explicit positive grant.", uses, evidence=(claim.claim_id,))
                continue
            granted.update(body.granted_uses)
        if isinstance(body, domain.CandidateFact) and body.field == "study_only_authority":
            obligations.block("prohibited_action", body.applicability, body.scope, sources,
                              "Obtain full plane authority before relying on a sensitivity study.",
                              ("recommend", "construct", "quote"), "sensitivity_only", (body.fact_id,))
        qualified.append(claim)
    return tuple(qualified), _ordered(granted)


def _grant_facts(grant, blocks):
    """Project positive current authority into the closed, citable study field registry."""
    anchor = grant.anchors[0]
    block = blocks[anchor.block_id - 1]
    values = [("authorization", grant.purpose)]
    values.extend(("candidate", name) for name in grant.candidates)
    for key in ("start_limit", "objective", "reference_candidate", "absolute_tolerance", "relative_tolerance"):
        values.append((key, getattr(grant, key)))
    values.append(("zero_loss_comparison_basis", grant.zero_loss_basis))
    for field, value in values:
        if value is not None:
            identity = fingerprint("grant-fact", grant, field, value)
            axis = "candidate=" + value if field == "candidate" else field
            yield domain.CandidateFact(identity, block.locator, anchor.source_id, block.revision, field, str(value),
                                       value, domain.FIELD_SPECS[field].unit, axis, "approved", grant.project_id, "project")


def _grid_obligations(claims, candidates, obligations):
    facts = {c.body.fact_id: c.body for c in claims}
    by_option = defaultdict(list)
    for claim in claims:
        by_option[claim.option].append(claim.grid)
    common = by_option.pop(None, [])
    intervals = set()
    for option in sorted(candidates | by_option.keys()) or (None,):
        limits = common + by_option[option]
        for function in (domain.uncovered_controller_intervals, domain.conflicting_grid_intervals):
            for interval in function(limits):
                if interval in intervals:
                    continue
                intervals.add(interval)
                meter = interval.meter
                remedy = (f"Reconcile {meter.direction} authority at {meter.meter_id} "
                          f"from {meter.start_date or 'open'} through {meter.end_date or 'open'}.")
                group = [facts[key] for key in interval.fact_ids]
                obligations.conflict("grid_authority", group, remedy, key=interval)


def _fact_conflicts(facts, obligations):
    groups = defaultdict(list)
    for fact in facts:
        if fact.field not in ("approved_capacity", "controller_limit", "export_limit"):
            groups[fact.context].append(fact)
    for group in groups.values():
        if len(group) < 2:
            continue
        field = group[0].field
        if equivalent(group):
            obligations.conflict("equivalent", group, "Preserve all equivalent citations.")
        elif field in SETTLEMENT_FIELDS:
            obligations.conflict("commercial_dispute", group, "Reconcile settlement terms.")
        elif group[0].scope == "commercial":
            obligations.block("commercial_gap", field, "commercial", (f.source_id for f in group),
                              "Reconcile competing offer terms.", _COMMERCIAL, "commercial_gap",
                              tuple(f.fact_id for f in group))
        else:
            code = "installed_contradiction" if group[0].condition == "installed" else "safety"
            if code == "safety" and domain.FIELD_SPECS[field].conflict_policy == "selectable":
                code = "selectable"
            obligations.conflict(code, group, f"Reconcile conflicting {field} values.")


def _firm(offer, dates):
    issued, end = offer.get("issue_date"), offer.get("valid_until")
    return (offer.get("offer_status") == "firm" and issued and end and offer.get("currency")
            and len(dates) == 1 and issued <= next(iter(dates)) <= end)


def _overlaps(left, right):
    return (left.account == right.account and left.direction == right.direction
            and (left.day_type == right.day_type or "all" in (left.day_type, right.day_type))
            and (not left.months or not right.months or not set(left.months).isdisjoint(right.months))
            and max(left.start_minute, right.start_minute) < min(left.end_minute, right.end_minute))


def _tariff_conflicts(tariffs, sources, obligations):
    for index, band in enumerate(tariffs):
        for other in tariffs[:index]:
            if band.rate != other.rate and _overlaps(band, other):
                obligations.block("commercial_gap", band.account, "commercial", sources,
                                  "Reconcile overlapping tariff rates for the same direction.",
                                  _COMMERCIAL, "commercial_gap")


def _commercial(facts, tariffs, sources, obligations):
    offers = defaultdict(dict)
    currencies = {band.currency for band in tariffs}
    dates = set()
    for fact in facts:
        if fact.scope != "commercial":
            continue
        if fact.field == "currency":
            currencies.add(fact.normalized)
        if fact.field == "valuation_date":
            dates.add(fact.normalized)
        if fact.field in _OFFER or fact.field == "currency":
            offers[fact.model_column][fact.field] = fact.normalized
    if len(currencies) > 1 or len(dates) > 1:
        obligations.block("commercial_gap", "valuation", "commercial", sources,
                          "Use one currency and valuation date.", _COMMERCIAL, "commercial_gap")
    _tariff_conflicts(tariffs, sources, obligations)
    for name, offer in offers.items():
        if not _OFFER.intersection(offer):
            continue
        if not _firm(offer, dates):
            obligations.block("commercial_gap", name, "commercial", sources,
                              "Supply a firm dated offer valid on the valuation date with matching currency.",
                              _COMMERCIAL, "commercial_gap")


@dataclass(frozen=True, slots=True)
class Decision:
    ledger: domain.EvidenceLedger
    granted: tuple[domain.Use, ...]
    ordered: tuple


def _cited_history(ordered):
    """Carry superseded quantities into the current citation without resolving them again."""
    hashes = {}
    for claim in ordered:
        prior = hashes.get(claim.supersedes)
        hashes[claim.claim_id] = fingerprint("claim-history", prior, claim)
        if prior and isinstance(claim.body, domain.CandidateFact):
            identity = hashes[claim.claim_id]
            body = replace(claim.body, fact_id=identity)
            limit = replace(claim.grid, fact_id=identity) if claim.grid else None
            claim = replace(claim, body=body, grid=limit)
        yield claim


def _tariff_facts(scope, ordered, blocks):
    history_ids = {}
    replaced = {c.supersedes for c in ordered}
    for claim in ordered:
        if isinstance(claim.body, domain.TariffBand):
            identity = fingerprint("tariff-citation", history_ids.get(claim.supersedes), claim)
            history_ids[claim.claim_id] = identity
            if claim.claim_id in replaced:
                continue
            block = blocks[claim.anchors[0].block_id - 1]
            axis = fingerprint("tariff-window", _context(claim), claim.option)
            value = claim.body.rate
            yield domain.CandidateFact(identity, block.locator, block.source_id, block.revision, "tariff",
                                       str(value), value, "currency/kWh", axis, "declared", scope, "commercial")


def _unqualified_facts(active, qualified):
    eligible = {c.claim_id for c in qualified}
    for claim in active:
        if not isinstance(claim.body, domain.CandidateFact):
            continue
        # The ledger's meter projection supports only common export quantities.
        if claim.claim_id not in eligible or claim.grid and (claim.grid.meter.direction == "import" or claim.option):
            yield claim.body.fact_id


def _resolved(facts, active, qualified, obligations):
    disputed = {key for h in obligations.holds if h.code != "sensitivity_only" for key in h.evidence_ids}
    disputed.update(_unqualified_facts(active, qualified))
    # Equivalent citations are indivisible in the domain ledger.
    obligations.conflicts[:] = [
        c for c in obligations.conflicts
        if c.code != "equivalent" or disputed.isdisjoint(c.candidate_ids)
    ]
    excluded = {f.context for f in facts if f.fact_id in disputed}
    selected = tuple(f for f in facts if f.context not in excluded)
    # A conflict can exclude a permit spanning several partitions. Do not resolve
    # a controller against that excluded fact, even in a different partition.
    orphaned = set(domain.unbound_controllers(selected))
    return tuple(f.fact_id for f in selected if f.fact_id not in orphaned)


def _declarations(ordered, qualified, machine_tariffs):
    grants = tuple(c.body for c in ordered if isinstance(c.body, domain.GrantClaim))
    restrictions = tuple(c.body for c in ordered if isinstance(c.body, domain.RestrictionClaim))
    deltas = tuple(c.body for c in qualified if isinstance(c.body, domain.OptionDeltaSpec))
    tariffs = machine_tariffs + tuple(c.body for c in qualified if isinstance(c.body, domain.TariffBand))
    return grants, restrictions, deltas, tariffs


def _observations(scope, batch, blocks, active, qualified, ordered, current, obligations):
    facts = batch.facts + tuple(c.body for c in active if isinstance(c.body, domain.CandidateFact))
    facts += tuple(f for grant in current for f in _grant_facts(grant, blocks))
    facts += tuple(_tariff_facts(scope, ordered, blocks))
    candidates = {candidate for grant in current for candidate in grant.candidates}
    grid = tuple(c for c in active if c.grid and (c.grid.field == "controller_limit" or c in qualified))
    _grid_obligations(grid, candidates, obligations)
    _fact_conflicts(facts, obligations)
    return facts


def compile_policy(scope, batch, documents, blocks, gaps, machine_tariffs, instruments, claims,
                   dispositions, assurance):
    obligations = _Obligations()
    obligations.coverage(blocks, gaps, dispositions)
    issuers = {i.instrument_id: i for i in instruments}
    ordered, active = history(claims, issuers)
    ordered = tuple(_cited_history(ordered))
    current_ids = {c.claim_id for c in active}
    active = tuple(c for c in ordered if c.claim_id in current_ids)
    qualified, granted = _authorized(active, issuers, obligations)
    grants, restrictions, deltas, tariffs = _declarations(ordered, qualified, machine_tariffs)
    current = tuple(c.body for c in qualified if isinstance(c.body, domain.GrantClaim))
    facts = _observations(scope, batch, blocks, active, qualified, ordered, current, obligations)
    _commercial(facts, tariffs, tuple(doc.logical_id for doc in documents), obligations)
    resolved = _resolved(facts, active, qualified, obligations)
    authority = tuple(f.fact_id for f in facts if f.fact_id in resolved and f.field in (
        "authorization", "study_only_authority", "zero_loss_comparison_basis"))
    purpose = current[0].purpose if current else "design"
    ledger = domain.EvidenceLedger(
        batch.sources, facts, purpose, scope, authority, resolved, tuple(obligations.conflicts), (), (), (),
        batch.diagnostics, domain.HoldSet(tuple(obligations.holds)), assurance_level=assurance, documents=documents,
        blocks=blocks, extraction_gaps=gaps, instruments=instruments, grants=grants, restrictions=restrictions,
        deltas=deltas, tariffs=tariffs, dispositions=dispositions, typed_diagnostics=tuple(obligations.diagnostics))
    return Decision(ledger, granted, ordered)


def _material(claim):
    body = claim.body
    if isinstance(body, domain.GrantClaim):
        terms = (body.purpose, body.disposition, _ordered(claim.uses), body.start_limit, tuple(sorted(body.candidates)),
                 body.reference_candidate, body.objective, body.loss_channel, body.absolute_tolerance,
                 body.relative_tolerance, body.zero_loss_basis)
    elif isinstance(body, domain.RestrictionClaim):
        terms = (_context(claim), _ordered(body.prohibited_uses))
    elif claim.grid:
        terms = (claim.grid.field, claim.grid.meter, claim.grid.limit_kw)
    elif isinstance(body, domain.CandidateFact):
        terms = (_context(claim), body.normalized, body.unit)
    elif isinstance(body, domain.OptionDeltaSpec):
        terms = (_context(claim), body.operations, body.locked_fields)
    else:
        terms = (body,)
    return fingerprint("review-terms", claim.instrument_id, claim.option, type(body).__name__, terms)


def _differences(bound, independent, issuers):
    _, original = history(bound, issuers)
    _, reported = history(independent, issuers)
    required = {domain.GrantClaim, domain.RestrictionClaim}
    optional = {type(c.body) for c in independent if not c.grid}
    expected = [c for c in original if c.grid or type(c.body) in required | optional]
    return sorted(map(_material, expected)) != sorted(map(_material, reported))


def reconcile_review(inspection, review, independent):
    if independent is not None:
        issuers = {i.instrument_id: i for i in inspection.instruments}
        if _differences(inspection.bound_claims, independent, issuers):
            review = replace(review, verdict="dispute")
    require(all(item.review_id != review.review_id for item in inspection.reviews), "duplicate review")
    return review


def review_effects(reviews):
    """A disputed use cannot regain credit through an additional agreement."""
    agreed, accountable, disputed = set(), set(), set()
    obligations = _Obligations()
    for review in reviews:
        if not review.trusted:
            obligations.block("review_untrusted", review.review_id, "project", (),
                              "Authenticate the reviewer and proof independently.", ())
            continue
        if review.verdict != "agree":
            disputed.update(review.reviewed_uses)
            obligations.block("review_dispute", review.review_id, "project", (),
                              "Reconcile the independent findings.", review.reviewed_uses, evidence=(review.review_id,))
        else:
            agreed.update(review.reviewed_uses)
            if review.method in ("engineer", "external_attestation"):
                accountable.update(review.reviewed_uses)
    return (_ordered(agreed - disputed), _ordered(accountable - disputed),
            tuple(obligations.diagnostics), domain.HoldSet(tuple(obligations.holds)))

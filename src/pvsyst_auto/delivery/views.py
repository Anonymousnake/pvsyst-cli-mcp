"""Immutable sections of the recorded decision, in declaration order."""

from dataclasses import dataclass
from decimal import Context, Decimal, localcontext

from ..domain import (
    AssuranceLevel, ConflictRecord, Finding, HoldSet, NativeReceipt, NeedsVerification, Recommended,
    Settlement, Source, StudyArtifact, Tie, Use, VerifyState, Withheld,
)


@dataclass(frozen=True, slots=True)
class DecisionView:
    study_id: str
    plan_sha256: str
    purpose: str
    scope: str
    objective: str | None
    reference_candidate: str | None
    outcome: Withheld | NeedsVerification | Tie | Recommended
    uncertainty: float
    required_evidence: tuple[str, ...]
    assurance_level: AssuranceLevel
    permitted_uses: tuple[Use, ...]
    granted_uses: tuple[Use, ...]
    reviewed_uses: tuple[Use, ...]
    accountable_uses: tuple[Use, ...]
    documentary_review_status: VerifyState
    offer_status: str | None
    budget_used: int
    budget: int
    parent_charges: int
    holds: HoldSet

    @property
    def remaining_budget(self):
        return self.budget - self.budget_used

    def disclosure(self):
        return dict(assurance_level=self.assurance_level, permitted_uses=self.permitted_uses,
                    granted_uses=self.granted_uses, reviewed_uses=self.reviewed_uses,
                    accountable_uses=self.accountable_uses, documentary_review_status=self.documentary_review_status)

    def metrics(self):
        return dict(objective=self.objective, reference_candidate=self.reference_candidate, offer_status=self.offer_status,
                    uncertainty=self.uncertainty, budget_used=self.budget_used, budget=self.budget,
                    parent_charges=self.parent_charges, remaining_budget=self.remaining_budget)


@dataclass(frozen=True, slots=True)
class EvidenceView:
    evidence_id: str
    ledger_id: str
    sources: tuple[Source, ...]
    conflicts: tuple[ConflictRecord, ...]
    gaps: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CandidateView:
    candidate_id: str
    model_id: str
    feasible: bool
    findings: tuple[Finding, ...]
    holds: HoldSet
    run_id: str | None


@dataclass(frozen=True, slots=True)
class RunView:
    candidate_id: str | None
    run_id: str
    receipt: NativeReceipt
    settlement: Settlement | None
    grid_kwh: Decimal | None
    grid_delta_kwh: Decimal | None
    amount_delta_minor: int | None
    incremental_npv_delta_minor: int | None


def grid_total(receipt: NativeReceipt) -> Decimal | None:
    grid = next((series for series in receipt.readback.series if series.variable == "E_Grid"), None)
    if grid is None:
        return None
    with localcontext(Context(prec=680)):
        return sum(Decimal(str(value)) for value in grid.samples)


def _difference(value, reference):
    if value is None or reference is None:
        return None
    with localcontext(Context(prec=680)):
        return value - reference


def _runs(decision, reference_candidate):
    plan = decision.plan
    if plan.baseline is not None:
        receipt = plan.baseline
        yield RunView(None, receipt.run_id, receipt, None, grid_total(receipt), None, None, None)
    receipts = {item.candidate_id: item.receipt for item in decision.receipts}
    settlements = {item.run_id: item for item in decision.settlement}
    totals = {key: grid_total(receipt) for key, receipt in receipts.items()}
    reference = receipts.get(reference_candidate) if "compare" in decision.permitted_uses else None
    base = settlements.get(reference.run_id) if reference else None
    for item in plan.candidates:
        key = item.candidate_id
        if key not in receipts:
            continue
        receipt = receipts[key]
        price = settlements.get(receipt.run_id)
        yield RunView(
            key, receipt.run_id, receipt, price, totals[key],
            _difference(totals[key], totals[reference_candidate]) if reference else None,
            _difference(price.amount_minor, base.amount_minor) if price and base else None,
            _difference(price.incremental_npv_minor, base.incremental_npv_minor) if price and base else None,
        )


@dataclass(frozen=True, slots=True)
class ReportViews:
    decision: DecisionView
    evidence: EvidenceView
    candidates: tuple[CandidateView, ...]
    runs: tuple[RunView, ...]


def comparison_grants(policy):
    """Only current, applicable comparison instruments can name the objective and reference."""
    ledger = policy.ledger
    issued = {item.instrument_id for item in ledger.instruments
              if item.signed and item.state == "issued" and item.project_id == ledger.scope}
    for grant in ledger.active_grants:
        if (grant.instrument_id in issued and grant.disposition == "grant" and grant.project_id == ledger.scope
                and grant.purpose == ledger.purpose and "compare" in grant.granted_uses
                and (not grant.candidates or set(grant.candidates) == set(policy.allowed_candidates))
                and (grant.start_limit is None or policy.budget <= grant.start_limit)):
            yield grant


def _mandate(decision):
    policy = decision.plan.policy
    ledger = policy.ledger
    selected = set(ledger.resolved_ids)
    fields = {"objective": set(), "reference_candidate": set(), "offer_status": set()}
    for fact in ledger.facts:
        if fact.field in fields and fact.applicability == ledger.scope and fact.fact_id in selected:
            fields[fact.field].add(fact.normalized)
    for grant in comparison_grants(policy):
        for key in ("objective", "reference_candidate"):
            if (value := getattr(grant, key)) is not None:
                fields[key].add(value)
    declared = any(fact.field in ("candidate", "objective") and fact.applicability == ledger.scope
                   for fact in ledger.facts)
    if not fields["objective"] and not declared and "incremental_npv" not in decision.required_evidence:
        fields["objective"].add("year1_revenue" if "settlement" in decision.required_evidence else "E_Grid")
    return {key: next(iter(values)) if len(values) == 1 else None for key, values in fields.items()}


def _review_status(policy) -> VerifyState:
    ledger = policy.ledger
    if any(item.trusted and item.verdict != "agree" and not set(item.reviewed_uses).isdisjoint(policy.granted_uses)
           for item in ledger.reviews):
        return "failed"
    if ledger.assurance_level == "machine_structured":
        return "not_requested"
    if ledger.assurance_level == "independently_reviewed" and policy.reviewed_uses:
        return "passed"
    return "unreviewed"


def build_views(artifact: StudyArtifact) -> ReportViews:
    if type(artifact) is not StudyArtifact:
        raise ValueError("handover: expected a sealed StudyArtifact")
    decision = artifact.adjudication
    plan = decision.plan
    policy = plan.policy
    ledger = policy.ledger
    summary = DecisionView(
        study_id=artifact.study_id, plan_sha256=artifact.plan_sha256, purpose=ledger.purpose,
        scope=decision.scope, **_mandate(decision), outcome=decision.outcome, uncertainty=decision.uncertainty,
        required_evidence=decision.required_evidence, assurance_level=ledger.assurance_level,
        permitted_uses=decision.permitted_uses, granted_uses=policy.granted_uses, reviewed_uses=policy.reviewed_uses,
        accountable_uses=policy.accountable_uses, documentary_review_status=_review_status(policy),
        budget_used=decision.budget_used, budget=policy.budget,
        parent_charges=sum(attempt.charged for attempt in plan.baseline.attempts) if plan.baseline else 0,
        holds=decision.holds,
    )
    evidence = EvidenceView(ledger.evidence_id, ledger.ledger_id, ledger.sources, ledger.conflicts, ledger.gaps)
    runs = tuple(_runs(decision, summary.reference_candidate))
    by_candidate = {run.candidate_id: run for run in runs}
    candidates = []
    for item in plan.candidates:
        model = item.model
        run = by_candidate.get(item.candidate_id)
        holds = model.holds | run.receipt.holds if run else model.holds
        candidates.append(CandidateView(item.candidate_id, model.model_id, model.feasible, model.findings,
                                        holds, run.run_id if run else None))
    return ReportViews(summary, evidence, tuple(candidates), runs)

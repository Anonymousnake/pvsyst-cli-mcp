"""Immutable sections of the recorded decision, in declaration order."""

from dataclasses import dataclass
from decimal import Context, Decimal, localcontext

from ..domain import (
    ConflictRecord, Finding, HoldSet, NativeReceipt, NeedsVerification, Recommended,
    Settlement, Source, StudyArtifact, Tie, Use, Withheld,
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
    permitted_uses: tuple[Use, ...]
    budget_used: int
    budget: int
    parent_charges: int
    holds: HoldSet

    @property
    def remaining_budget(self):
        return self.budget - self.budget_used

    def metrics(self):
        return dict(objective=self.objective, reference_candidate=self.reference_candidate,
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

    @property
    def grid_kwh(self):
        grid = next((series for series in self.receipt.readback.series if series.variable == "E_Grid"), None)
        if grid is None:
            return None
        with localcontext(Context(prec=680)):
            return float(sum(Decimal(str(value)) for value in grid.samples))


@dataclass(frozen=True, slots=True)
class ReportViews:
    decision: DecisionView
    evidence: EvidenceView
    candidates: tuple[CandidateView, ...]
    runs: tuple[RunView, ...]


def _mandate(decision):
    ledger = decision.plan.policy.ledger
    selected = set(ledger.resolved_ids)
    fields = {"objective": set(), "reference_candidate": set()}
    for fact in ledger.facts:
        if fact.field in fields and fact.applicability == ledger.scope and fact.fact_id in selected:
            fields[fact.field].add(fact.normalized)
    objective, reference = (next(iter(values)) if len(values) == 1 else None for values in fields.values())
    if not any(fact.field in ("candidate", "objective") and fact.applicability == ledger.scope for fact in ledger.facts):
        if "incremental_npv" not in decision.required_evidence:
            objective = "year1_revenue" if "settlement" in decision.required_evidence else "E_Grid"
    return objective, reference


def build_views(artifact: StudyArtifact) -> ReportViews:
    if type(artifact) is not StudyArtifact:
        raise ValueError("handover: expected a sealed StudyArtifact")
    decision = artifact.adjudication
    plan = decision.plan
    ledger = plan.policy.ledger
    summary = DecisionView(
        artifact.study_id, artifact.plan_sha256, ledger.purpose, decision.scope, *_mandate(decision), decision.outcome,
        decision.uncertainty, decision.required_evidence, decision.permitted_uses,
        decision.budget_used, plan.policy.budget,
        sum(attempt.charged for attempt in plan.baseline.attempts) if plan.baseline else 0, decision.holds,
    )
    evidence = EvidenceView(ledger.evidence_id, ledger.ledger_id, ledger.sources, ledger.conflicts, ledger.gaps)
    settlements = {item.run_id: item for item in decision.settlement}
    runs = []
    if plan.baseline is not None:
        runs.append(RunView(None, plan.baseline.run_id, plan.baseline, None))
    by_candidate = {}
    for binding in decision.receipts:
        run_id = binding.receipt.run_id
        run = RunView(binding.candidate_id, run_id, binding.receipt, settlements.get(run_id))
        by_candidate[binding.candidate_id] = run
        runs.append(run)
    candidates = []
    for item in plan.candidates:
        model = item.model
        run = by_candidate.get(item.candidate_id)
        holds = model.holds | run.receipt.holds if run else model.holds
        candidates.append(CandidateView(item.candidate_id, model.model_id, model.feasible, model.findings,
                                        holds, run.run_id if run else None))
    return ReportViews(summary, evidence, tuple(candidates), tuple(runs))

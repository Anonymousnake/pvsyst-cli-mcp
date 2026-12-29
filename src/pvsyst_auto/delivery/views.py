"""Immutable sections of the recorded decision, in declaration order."""

from dataclasses import dataclass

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
    outcome: Withheld | NeedsVerification | Tie | Recommended
    uncertainty: float
    required_evidence: tuple[str, ...]
    permitted_uses: tuple[Use, ...]
    budget_used: int
    budget: int
    holds: HoldSet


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


@dataclass(frozen=True, slots=True)
class ReportViews:
    decision: DecisionView
    evidence: EvidenceView
    candidates: tuple[CandidateView, ...]
    runs: tuple[RunView, ...]


def build_views(artifact: StudyArtifact) -> ReportViews:
    if type(artifact) is not StudyArtifact:
        raise ValueError("handover: expected a sealed StudyArtifact")
    decision = artifact.adjudication
    plan = decision.plan
    ledger = plan.policy.ledger
    summary = DecisionView(
        artifact.study_id, artifact.plan_sha256, ledger.purpose, decision.scope, decision.outcome,
        decision.uncertainty, decision.required_evidence, decision.permitted_uses,
        decision.budget_used, plan.policy.budget, decision.holds,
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

"""Pre-dispatch checks and budget accounting for the approved feasible set."""

from dataclasses import dataclass

from ..domain import (
    CandidatePlan, ConstraintPolicy, HoldSet, NativeExecutionPlan, NativeReceipt, ReceiptBinding, StudyPlan,
)
from ..domain.values import distinct, require
from .screening import ScreeningScore


def prepare_study_plan(physical_request_sha256: str, policy: ConstraintPolicy, candidates: tuple[CandidatePlan, ...],
                       authority_id: str, baseline: NativeReceipt | None) -> StudyPlan:
    """Check the entire clipping proof before the plan evaluates individual zero-loss claims."""
    require(type(policy) is ConstraintPolicy, "expected constraint policy")
    required = {"IL_Imax", "IL_Pmax"}.intersection(policy.required_evidence)
    if required:
        require(type(baseline) is NativeReceipt, "required_channel_missing: baseline")
        observed = {loss.channel for loss in baseline.readback.loss_totals}
        require(required <= observed, "required_channel_missing")
    return StudyPlan(physical_request_sha256, policy, candidates, authority_id, baseline)


@dataclass(frozen=True, slots=True)
class ComparisonState:
    feasible: tuple[CandidatePlan, ...]
    holds: HoldSet
    remaining: int
    blockers: tuple[str, ...]
    dispatch_blockers: tuple[str, ...]


def _journal(plan, receipts, feasible):
    distinct((binding.candidate_id for binding in receipts), "receipt bindings", required=False)
    runs = [plan.baseline] if plan.baseline else []
    approved = {item.candidate_id: item.plan for item in feasible}
    for binding in receipts:
        execution = approved.get(binding.candidate_id)
        require(type(execution) is NativeExecutionPlan, "unapproved execution")
        receipt = binding.receipt
        require(receipt.execution.execution_id == execution.execution_id, "wrong native execution")
        require(receipt.original_request_sha256 == plan.physical_request_sha256, "wrong request")
        runs.append(receipt)
    attempts = tuple(attempt for run in runs for attempt in run.attempts)
    distinct((attempt.launch_id for attempt in attempts), "launch IDs", required=False)
    remaining = plan.policy.budget - sum(attempt.charged for attempt in attempts)
    require(remaining >= 0, "budget exceeded")
    return runs, remaining


def _comparison_blockers(plan, feasible, holds, *, physical):
    reasons = [(hold.code, hold.remedy) for hold in holds.holds
               if "launch" in hold.prohibited_uses or
               ("compare" in hold.prohibited_uses and (not physical or hold.scope != "commercial"))]
    axes = set()
    outputs = [item.plan.output for item in feasible if type(item.plan) is NativeExecutionPlan]
    if any("E_Grid" not in output.required_variables for output in outputs):
        reasons.append(("required_channel_missing", "E_Grid"))
    if plan.baseline:
        outputs.append(plan.baseline.execution.output)
    for output in outputs:
        axes.add((output.calendar, output.start_utc, output.cadence_seconds, output.interval_count))
    if len(axes) > 1:
        reasons.append(("missing_coverage", "align comparison intervals"))
    if not feasible:
        reasons.append(("no_feasible_option", None))
    priority = {"required_channel_missing": 0, "inconsistent_results": 1, "baseline_loss_not_observed": 2}
    ordered = sorted(dict.fromkeys(reasons), key=lambda reason: priority.get(reason[0], 3))
    return tuple(f"{code}: {message}" if message else code for code, message in ordered)


def comparison_state(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *,
                     prior_holds: HoldSet | None = None) -> ComparisonState:
    """W1 has already proved the baseline, D3 basis and full candidate authority."""
    require(type(plan) is StudyPlan, "expected approved study plan")
    require(type(receipts) is tuple and all(type(item) is ReceiptBinding for item in receipts),
            "expected immutable receipt bindings")
    feasible = tuple(item for item in plan.candidates if item.model.feasible)
    runs, remaining = _journal(plan, receipts, feasible)
    restrictions = [plan.policy.holds]
    if prior_holds is not None:
        restrictions.append(prior_holds)
    restrictions.extend(item.model.holds for item in feasible)
    restrictions.extend(run.holds for run in runs)
    holds = HoldSet(tuple(hold for group in restrictions for hold in group.holds))
    return ComparisonState(feasible, holds, remaining, _comparison_blockers(plan, feasible, holds, physical=False),
                           _comparison_blockers(plan, feasible, holds, physical=True))


def next_candidates(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *,
                    scores: tuple[ScreeningScore, ...]) -> tuple[str, ...]:
    """Order a budget-bounded queue, not reservations. Recheck after each attempt."""
    state = comparison_state(plan, receipts)
    require(type(scores) is tuple and all(type(item) is ScreeningScore for item in scores),
            "expected immutable screening scores")
    distinct((item.candidate_id for item in scores), "screening scores", required=False)
    estimates = {item.candidate_id: item.estimated_value for item in scores}
    require(estimates.keys() <= set(plan.policy.allowed_candidates), "unauthorized screening candidate")
    if not state.feasible or not state.remaining:
        return ()
    require(not state.dispatch_blockers, "; ".join(state.dispatch_blockers))
    done = {item.candidate_id for item in receipts}
    pending = [item.candidate_id for item in state.feasible
               if type(item.plan) is NativeExecutionPlan and item.candidate_id not in done]
    ranked = sorted((key for key in pending if key in estimates), key=lambda key: (-estimates[key], key))
    ranked.extend(key for key in pending if key not in estimates)
    return tuple(ranked[:state.remaining])

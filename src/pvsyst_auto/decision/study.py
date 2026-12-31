"""Feasible candidates, receipt matching and comparison coverage."""

from dataclasses import dataclass

from ..domain import CandidatePlan, ConstraintPolicy, HoldSet, NativeExecutionPlan, NativeReceipt, ReceiptBinding, StudyPlan
from ..domain.values import distinct, require
from .screening import ScreeningScore


def prepare_study_plan(physical_request_sha256: str, policy: ConstraintPolicy, candidates: tuple[CandidatePlan, ...],
                       baseline: NativeReceipt | None = None) -> StudyPlan:
    """Preserve excluded models and their findings in the plan."""
    return StudyPlan(physical_request_sha256, policy, candidates, baseline)


@dataclass(frozen=True, slots=True)
class ComparisonState:
    feasible: tuple[CandidatePlan, ...]
    holds: HoldSet
    blockers: tuple[str, ...]


def _coverage(feasible, baseline):
    if not feasible:
        return ("no_feasible_option",)
    outputs = [item.plan.output for item in feasible if type(item.plan) is NativeExecutionPlan]
    if any("E_Grid" not in output.required_variables for output in outputs):
        return ("required_channel_missing: E_Grid",)
    if baseline:
        outputs.append(baseline.execution.output)
    axes = {(o.calendar, o.start_utc, o.cadence_seconds, o.interval_count) for o in outputs}
    return ("missing_coverage: align comparison intervals",) if len(axes) > 1 else ()


def comparison_state(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...]) -> ComparisonState:
    require(type(plan) is StudyPlan, "expected study plan")
    require(type(receipts) is tuple and all(type(item) is ReceiptBinding for item in receipts),
            "expected immutable receipt bindings")
    distinct((binding.candidate_id for binding in receipts), "receipt bindings", required=False)
    feasible = tuple(item for item in plan.candidates if item.model.feasible)
    executions = {item.candidate_id: item.plan for item in feasible}
    runs = [plan.baseline] if plan.baseline else []
    for binding in receipts:
        execution = executions.get(binding.candidate_id)
        require(type(execution) is NativeExecutionPlan, "unexpected execution")
        receipt = binding.receipt
        require(receipt.execution == execution, "wrong native execution")
        require(receipt.original_request_sha256 == plan.physical_request_sha256, "wrong request")
        runs.append(receipt)
    distinct((attempt.launch_id for run in runs for attempt in run.attempts), "launch IDs", required=False)
    groups = [plan.policy.holds, *(item.model.holds for item in feasible), *(run.holds for run in runs)]
    holds = HoldSet(tuple(hold for group in groups for hold in group.holds))
    return ComparisonState(feasible, holds, _coverage(feasible, plan.baseline))


def next_candidates(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *,
                    scores: tuple[ScreeningScore, ...] = ()) -> tuple[str, ...]:
    """Screening affects execution order only."""
    state = comparison_state(plan, receipts)
    require(type(scores) is tuple and all(type(item) is ScreeningScore for item in scores),
            "expected immutable screening scores")
    distinct((item.candidate_id for item in scores), "screening scores", required=False)
    if not state.feasible:
        return ()
    if len(plan.candidates) > 1:
        require(not state.blockers, ", ".join(state.blockers))
    estimates = {item.candidate_id: item.estimated_value for item in scores}
    done = {item.candidate_id for item in receipts}
    pending = [item.candidate_id for item in state.feasible
               if type(item.plan) is NativeExecutionPlan and item.candidate_id not in done]
    ranked = sorted((key for key in pending if key in estimates), key=lambda key: (-estimates[key], key))
    return (*ranked, *(key for key in pending if key not in estimates))

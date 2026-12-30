"""Sealed study inputs and structural proof obligations, not a ranking engine."""

from dataclasses import dataclass, field, fields, replace
from typing import Literal, get_args

from .claims import AssuranceLevel
from .evidence import EvidenceLedger
from .execution import NativeExecutionPlan, NativeReceipt
from .physical import ConstraintPolicy, ModelPlan
from .values import Digest, HoldSet, Use, Value, Version, distinct, fingerprint, logical_name_key, require


@dataclass(frozen=True, slots=True)
class CandidatePlan(Value):
    candidate_id: str
    plan: ModelPlan | NativeExecutionPlan

    @property
    def model(self) -> ModelPlan:
        return self.plan.model if type(self.plan) is NativeExecutionPlan else self.plan


def _unchanged_except(original: Value, reviewed: Value, exceptions: tuple[str, ...]) -> bool:
    return all(getattr(original, member.name) == getattr(reviewed, member.name)
               for member in fields(original) if member.name not in exceptions)


def _review_extension(original: EvidenceLedger, reviewed: EvidenceLedger) -> bool:
    prior = len(original.reviews)
    added = reviewed.reviews[prior:]
    return (
        reviewed.assurance_level == "independently_reviewed"
        and reviewed.bundle_id == original.bundle_id
        and reviewed.reviews[:prior] == original.reviews
        and bool(added) and all(item.trusted and item.verdict == "agree" for item in added)
        and _unchanged_except(original, reviewed, ("reviews", "assurance_level"))
    )


@dataclass(frozen=True, slots=True)
class StudyPlan(Value):
    physical_request_sha256: Digest
    policy: ConstraintPolicy
    candidates: tuple[CandidatePlan, ...]
    authority_id: str
    baseline: NativeReceipt | None

    def _check(self):
        ledger = self.policy.ledger
        require(self.authority_id in ledger.authority_ids, "uncited plan authority")
        require(ledger.cite(self.authority_id, "authorization").applicability == self.policy.scope,
                "wrong plan scope")
        distinct((item.candidate_id for item in self.candidates), "candidate IDs")
        require({item.candidate_id for item in self.candidates} == set(self.policy.allowed_candidates),
                "unauthorized candidate set or subset")
        reference = self.baseline.execution.model if self.baseline else self.candidates[0].model
        for candidate in self.candidates:
            prior = candidate.model.spec.ledger
            require(prior == ledger or _review_extension(prior, ledger), "candidate ledger mismatch")
            self._check_variation(reference, candidate.model)
            if type(candidate.plan) is NativeExecutionPlan:
                require(not self.policy.holds.prohibits("launch"), "policy prohibits launch")
                channels = set(self.policy.required_evidence).intersection(("IL_Imax", "IL_Pmax"))
                require(channels <= set(candidate.plan.output.required_variables), "required_channel_missing")
        self._check_baseline()

    def _check_variation(self, reference, model):
        require(model.spec.intent.site == reference.spec.intent.site, "unrelated project site")
        original = dict(reference.physical_inputs())
        changed = {key for key, value in model.physical_inputs() if value != original[key]}
        require(not changed.intersection(self.policy.locked_fields), "locked physical input changed")
        if model.spec.purpose == "revision":
            require(changed <= {change.key for change in self.policy.changes}, "unauthorized revision")
        if model.spec.purpose == "as_built":
            require(not changed, "installed base changed")
        elif model.spec.purpose == "revision" or "wiring" in changed:
            wiring = model.spec.wiring
            require(any(change.key == "wiring" and change.authorization_id in wiring.authorization_ids
                        and change.change_sha256 == wiring.topology.topology_id for change in self.policy.changes),
                    "unauthorized revision or wiring change")

    def _check_baseline(self):
        if self.baseline:
            source = self.baseline.execution.model.spec
            require(source.ledger.scope == self.policy.scope, "wrong baseline scope")
            require(not self.baseline.holds.prohibits("compare"), "baseline comparison prohibited")
            reused = self.baseline.original_request_sha256 != self.physical_request_sha256
            if self.policy.ledger.purpose == "revision":
                for candidate in self.candidates:
                    parent = candidate.model.spec.parent
                    require(parent.spec_id == source.spec_id and parent.topology_id == source.wiring.topology.topology_id,
                            "wrong baseline parent")
                    if reused and type(candidate.plan) is NativeExecutionPlan:
                        self._check_reuse(candidate.plan)
            else:
                require(not reused, "design must acquire its own baseline")
        required = {"IL_Imax", "IL_Pmax"}.intersection(self.policy.required_evidence)
        if required:
            require(self.baseline, "required_channel_missing: baseline")
            losses = tuple(self.baseline.observed_loss(key) for key in sorted(required))
            require(not any(loss.observed_zero for loss in losses) or self.policy.zero_loss_comparison_basis,
                    "baseline_loss_not_observed")

    def _check_reuse(self, execution):
        prior = self.baseline.execution
        for role in ("PRJ", "variant"):
            observed = next(item for item in prior.dependencies if item.role == role)
            if role == "variant" and any(item.role == "parent_variant" for item in execution.dependencies):
                observed = replace(observed, role="parent_variant")
            require(observed in execution.dependencies, "baseline project or variant mismatch")
        require(prior.output.calendar == execution.output.calendar
                and prior.output.start_utc == execution.output.start_utc
                and prior.output.interval_count == execution.output.interval_count
                and prior.output.cadence_seconds == execution.output.cadence_seconds,
                "baseline coverage mismatch")

    @property
    def plan_sha256(self) -> str:
        return fingerprint("approved-plan", self)


def _same_execution_inputs(original, reviewed) -> bool:
    """Allow refreshed documentary bindings while comparing every other field exactly."""
    if original == reviewed:
        return True
    if type(original) is not type(reviewed):
        return False
    if type(original) is NativeExecutionPlan:
        if original.execution_id != reviewed.execution_id:
            return False
        original, reviewed = original.model, reviewed.model
    if original.model_id != reviewed.model_id:
        return False
    if not _review_extension(original.spec.ledger, reviewed.spec.ledger):
        return False
    spec = replace(original.spec, ledger=reviewed.spec.ledger)
    return replace(original, spec=spec) == reviewed


def _accountability_preserved(prior: ConstraintPolicy, current: ConstraintPolicy) -> bool:
    previous = set(prior.accountable_uses)
    requested = set(current.accountable_uses)
    if not previous <= requested:
        return False
    added = current.ledger.reviews[len(prior.ledger.reviews):]
    endorsed = {use for review in added
                if review.trusted and review.verdict == "agree"
                and review.method in ("engineer", "external_attestation")
                for use in review.reviewed_uses}
    return requested - previous <= endorsed


def review_lineage_compatible(original_plan: StudyPlan, reviewed_plan: StudyPlan) -> bool:
    """Check review-only changes against the complete prior approval, including policy holds."""
    prior, current = original_plan.policy, reviewed_plan.policy
    if not _review_extension(prior.ledger, current.ledger):
        return False
    if not set(prior.reviewed_uses) <= set(current.reviewed_uses):
        return False
    return (
        _accountability_preserved(prior, current)
        and _unchanged_except(prior, current, ("ledger", "reviewed_uses", "accountable_uses"))
        and _unchanged_except(original_plan, reviewed_plan, ("policy", "candidates"))
        and all(a.candidate_id == b.candidate_id and _same_execution_inputs(a.plan, b.plan)
                for a, b in zip(original_plan.candidates, reviewed_plan.candidates, strict=True))
    )


@dataclass(frozen=True, slots=True)
class ReceiptBinding(Value):
    candidate_id: str
    receipt: NativeReceipt


@dataclass(frozen=True, slots=True)
class Settlement(Value):
    run_id: Digest
    tariff_sha256: Digest
    amount_minor: int
    currency: str
    settlement_version: Version = "1.0.0"
    incremental_npv_minor: int | None = None

    def _check(self):
        require(len(self.currency) == 3 and self.currency.isascii() and self.currency.isalpha()
                and self.currency.isupper(), "expected three-letter currency")


@dataclass(frozen=True, slots=True)
class Withheld(Value):
    required_evidence: tuple[str, ...]

    def _check(self):
        distinct(self.required_evidence, "withheld evidence")


@dataclass(frozen=True, slots=True)
class NeedsVerification(Value):
    missing: tuple[str, ...]
    remaining_budget: int

    def _check(self):
        distinct(self.missing, "missing verification")
        require(self.remaining_budget > 0, "verification budget exhausted")


@dataclass(frozen=True, slots=True)
class Tie(Value):
    candidate_ids: tuple[str, ...]
    uncertainty: float

    def _check(self):
        distinct(self.candidate_ids, "tied candidates")
        require(len(self.candidate_ids) >= 2 and self.uncertainty >= 0, "invalid tie")


@dataclass(frozen=True, slots=True)
class Recommended(Value):
    selected_id: str
    scope: str
    margin: float
    holds: HoldSet = field(kw_only=True)

    def _check(self):
        require(self.margin > 0, "non-positive margin")
        require(not self.holds.prohibits("recommend") and not self.holds.prohibits("compare"),
                "material restriction prohibits recommendation")


Outcome = Withheld | NeedsVerification | Tie | Recommended


def effective_permitted_uses(
    outcome: Outcome, granted_uses: tuple[Use, ...], holds: HoldSet, assurance: AssuranceLevel,
    reviewed_uses: tuple[Use, ...] = (), accountable_uses: tuple[Use, ...] = (),
) -> tuple[Use, ...]:
    """Intersect outcome eligibility with positive authority, review and restrictions."""
    require(type(outcome) in get_args(Outcome), "unknown outcome")
    require(assurance in get_args(AssuranceLevel), "unknown assurance level")
    require(type(holds) is HoldSet, "expected HoldSet")
    for uses in (granted_uses, reviewed_uses, accountable_uses):
        require(type(uses) is tuple and all(use in get_args(Use) for use in uses), "invalid uses")
        distinct(uses, "uses", required=False)
    eligible = ("compare",)
    if type(outcome) is Recommended and assurance != "operator_interpreted":
        eligible += ("recommend", "construct", "quote")
    return tuple(
        use for use in eligible
        if use in granted_uses
        and (use == "compare" or assurance != "independently_reviewed" or use in reviewed_uses)
        and (use not in ("construct", "quote") or use in accountable_uses)
        and not holds.prohibits(use)
    )


def _policy_uses(policy: ConstraintPolicy, outcome: Outcome, holds: HoldSet) -> tuple[Use, ...]:
    return effective_permitted_uses(outcome, policy.granted_uses, holds, policy.ledger.assurance_level,
                                    policy.reviewed_uses, policy.accountable_uses)


@dataclass(frozen=True, slots=True)
class Adjudication(Value):
    plan: StudyPlan
    receipts: tuple[ReceiptBinding, ...]
    settlement: tuple[Settlement, ...]
    outcome: Outcome
    uncertainty: float
    permitted_uses: tuple[Use, ...]
    holds: HoldSet
    adjudicator_version: Version = "1.0.0"
    schema_version: Literal[1] = field(default=1, kw_only=True)

    @property
    def scope(self) -> str:
        return self.plan.policy.scope

    @property
    def required_evidence(self):
        return self.plan.policy.required_evidence

    @property
    def budget_used(self) -> int:
        runs = [binding.receipt for binding in self.receipts]
        if self.plan.baseline:
            runs.append(self.plan.baseline)
        return sum(attempt.charged for receipt in runs for attempt in receipt.attempts)

    def _check(self):
        require(self.uncertainty >= 0, "negative uncertainty")
        distinct(self.permitted_uses, "permitted uses", required=False)
        self.holds.includes(self.plan.policy.holds)
        if self.plan.baseline:
            self.holds.includes(self.plan.baseline.holds)
        feasible = {item.candidate_id: item for item in self.plan.candidates if item.model.feasible}
        for item in feasible.values():
            self.holds.includes(item.model.holds)
        verified = self._check_receipts(feasible)
        require(self.budget_used <= self.plan.policy.budget, "budget exceeded")
        require(not any(self.holds.prohibits(use) for use in self.permitted_uses), "prohibited use")
        self._check_outcome(feasible.keys() - verified, verified)
        require(self.permitted_uses == _policy_uses(self.plan.policy, self.outcome, self.holds),
                "permitted uses disagree with positive authority")

    def with_review(self, reviewed_plan: StudyPlan, outcome: Outcome) -> "Adjudication":
        """Recheck a decision using the original receipts, settlements, uncertainty and all holds."""
        require(review_lineage_compatible(self.plan, reviewed_plan), "incompatible review lineage")
        uses = _policy_uses(reviewed_plan.policy, outcome, self.holds)
        return replace(self, plan=reviewed_plan, outcome=outcome, permitted_uses=uses)

    def _priced_runs(self):
        distinct((item.run_id for item in self.settlement), "settlements", required=False)
        priced = {item.run_id for item in self.settlement}
        require(priced <= {item.receipt.run_id for item in self.receipts}, "unknown settlement run")
        if "incremental_npv" in self.required_evidence:
            priced = {item.run_id for item in self.settlement if item.incremental_npv_minor is not None}
        else:
            require(all(item.incremental_npv_minor is None for item in self.settlement), "unapproved NPV")
        require(len({(item.currency, item.tariff_sha256, item.settlement_version)
                     for item in self.settlement}) <= 1, "mixed settlement terms")
        return priced

    def _check_receipts(self, feasible):
        distinct((item.candidate_id for item in self.receipts), "receipt bindings", required=False)
        priced = self._priced_runs()
        launches = []
        if self.plan.baseline:
            launches.extend(attempt.launch_id for attempt in self.plan.baseline.attempts)
        verified = set()
        for binding in self.receipts:
            candidate = feasible.get(binding.candidate_id)
            require(candidate and type(candidate.plan) is NativeExecutionPlan, "unapproved execution")
            receipt = binding.receipt
            require(receipt.execution.execution_id == candidate.plan.execution_id, "wrong native execution")
            require(receipt.original_request_sha256 == self.plan.physical_request_sha256, "wrong request")
            self.holds.includes(receipt.holds)
            if receipt.execution.model.spec.ledger != candidate.model.spec.ledger:
                require(_same_execution_inputs(receipt.execution, candidate.plan), "incompatible receipt evidence")
            launches.extend(attempt.launch_id for attempt in receipt.attempts)
            if "settlement" not in self.required_evidence or receipt.run_id in priced:
                verified.add(binding.candidate_id)
        distinct(launches, "launch IDs", required=False)
        return verified

    def _check_outcome(self, missing, verified):
        outcome = self.outcome
        if type(outcome) is Withheld:
            return
        require(not self.holds.prohibits("recommend") and not self.holds.prohibits("compare"),
                "material restriction requires withholding")
        if type(outcome) is NeedsVerification:
            require(set(outcome.missing) == missing, "wrong verification gaps")
            require(outcome.remaining_budget == self.plan.policy.budget - self.budget_used,
                    "wrong remaining budget")
            return
        require(not missing, "unverified feasible challenger")
        if type(outcome) is Tie:
            require(set(outcome.candidate_ids) <= verified and outcome.uncertainty == self.uncertainty,
                    "unverified tie or uncertainty mismatch")
            return
        require(outcome.selected_id in verified and outcome.scope == self.scope, "ineligible recommendation")
        require(outcome.holds == self.holds, "recommendation hold mismatch")
        require(outcome.margin > self.uncertainty, "margin within uncertainty")
        require("recommend" in self.permitted_uses, "recommendation not permitted")


@dataclass(frozen=True, slots=True)
class SealedRequest(Value):
    physical_request_sha256: Digest
    evidence_id: Digest
    tariff_sha256: Digest | None
    load_sha256: Digest | None


@dataclass(frozen=True, slots=True)
class Asset(Value):
    name: str
    sha256: Digest
    role: Literal["evidence", "receipt", "native", "report", "settlement"]


@dataclass(frozen=True, slots=True)
class StudyArtifact(Value):
    request: SealedRequest
    plan_sha256: Digest
    adjudication: Adjudication
    assets: tuple[Asset, ...]
    schema_version: Literal[1] = field(default=1, kw_only=True)

    def _check(self):
        plan = self.adjudication.plan
        require(self.plan_sha256 == plan.plan_sha256, "stale approval")
        require(self.request.physical_request_sha256 == plan.physical_request_sha256, "unapproved request")
        require(self.request.evidence_id == plan.policy.ledger.evidence_id, "stale evidence")
        require(all(item.tariff_sha256 == self.request.tariff_sha256 for item in self.adjudication.settlement),
                "tariff mismatch")
        distinct((logical_name_key(item.name) for item in self.assets), "asset names")

    @property
    def study_id(self) -> str:
        return fingerprint("sealed-study", self)

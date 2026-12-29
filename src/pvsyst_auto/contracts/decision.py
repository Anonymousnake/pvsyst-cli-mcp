from __future__ import annotations

from typing import Callable, Literal, TypedDict


Token = str
Digest = str
JsonName = str
Currency = str
Text = str
Positive = float
Money = float
Count = int
Cap = int
Legacy = dict[str, object]
Route = Literal[
    'design',
    'revision',
]
Operation = Literal[
    'design',
    'house',
    'revision',
]
Objective = Literal[
    'net_grid_kwh',
    'incremental_npv',
]
Point = Literal[
    'injection',
    'inverter',
]
State = Literal[
    'screened_only',
    'infeasible',
    'pending',
    'failed',
    'not_comparable',
    'verified_ineligible',
    'verified_eligible',
]
Pricing = Literal[
    'priced',
    'unpriced_pending_cost_evidence',
    'conflict',
]
Status = Literal[
    'withheld',
    'needs_verification',
    'tie',
    'recommended',
]
Scope = Literal[
    'physical_only',
    'economic',
    'diagnostic',
]
Method = Literal[
    'baseline',
    'bvh',
    'electrical',
    'geometry',
    'resistance',
]
Disposition = Literal[
    'passed',
    'failed',
    'missing',
    'conflict',
]
CableMode = Literal[
    'resistance',
    'percent',
]
TariffMode = Literal[
    'feed_in',
    'tou',
]
Outcome = Literal[
    'completed',
    'failed',
    'unknown',
]
Format = Literal[
    'decision.v1',
]
ReceiptFormat = Literal[
    'decision.run.v1',
]
ArchiveFormat = Literal[
    'decision.package.v1',
]
Role = Literal[
    'project',
    'variant',
    'sfi',
    'csv',
    'manifest',
    'met',
    'sit',
    'pan',
    'ond',
    'scene',
    'pdf',
    'dependency',
    'source',
]
Phase = Literal[
    'preview',
    'executed',
]
CheckKind = Literal[
    'permission',
    'grid_terminal',
    'grid_injection',
    'evidence',
    'electrical',
    'geometry',
    'price',
    'history',
    'native',
]
Signal = Literal[
    'IL_Pmax',
    'IL_Imax',
    'shading',
    'dc_ohmic',
    'tilt',
]
Unit = Literal[
    'kWh',
    'currency',
]
LimitQuantity = Literal[
    'active',
]
Register = Literal[
    'E_Grid',
    'EOutInv',
]
Reason = Literal[
    'authorization_missing',
    'locked_field_changed',
    'grid_unproven',
    'grid_conflict',
    'history_unbound',
    'inconsistent_results',
    'cost_conflict',
    'cost_required',
    'uncertainty_missing',
    'no_feasible_option',
    'plan_mismatch',
    'unsupported_scope',
    'ac_excess',
    'unreconciled_launch',
    'evidence_changed',
    'baseline_pending',
    'budget_exhausted',
    'challenger_pending',
    'run_failed',
    'required_channel_missing',
    'preview_only',
    'within_uncertainty',
    'verified_separation',
    'only_feasible',
]


class Citation(TypedDict):
    source_id: Text
    locator: Text
    sha256: Digest


class Grid(TypedDict):
    point: Point
    quantity: LimitQuantity
    limit_kw: Positive
    approval: Citation


class Lock(TypedDict):
    path: Text
    value_sha256: Digest
    basis: Citation


class SizingRequired(TypedDict):
    subarray_id: int


class Sizing(SizingRequired, total=False):
    n_mod_serie: int
    n_string_ch: int
    n_inverter: int
    n_inv_mppt: int


class Cable(TypedDict):
    mode: CableMode
    value: Positive
    subarray_id: int


class Swap(TypedDict):
    ond_name: Text


class Patch(TypedDict, total=False):
    tilt: float
    pitch_m: Positive
    subarray_sizing: list[Sizing]
    dc_cabling: Cable
    components: Swap


class Trial(TypedDict):
    candidate_id: Token
    changes: Patch
    permitted_dependencies: list[Text]
    basis: Citation


class TariffPeriod(TypedDict):
    name: Text
    hours: list[int]
    import_rate: float
    export_rate: float


class TariffRequired(TypedDict):
    mode: TariffMode
    feed_in_tariff: float
    import_tariff: float


class Tariff(TariffRequired, total=False):
    tou_schedule: list[TariffPeriod]


class Financial(TypedDict):
    currency: Currency
    project_life_years: int
    discount_rate_pct: float
    first_year_degradation_pct: float
    annual_degradation_pct: float
    opex_escalation_pct: float
    tariff_escalation_pct: float


class Quote(TypedDict):
    candidate_id: Token
    capex_total: Money
    annual_opex: Money
    basis: Citation


class CostEvidence(TypedDict):
    financial: Financial
    tariff: Tariff
    tariff_basis: Citation
    quotes: list[Quote]
    npv_scale_amount: Positive | None
    scale_basis: Citation | None


class RequestRequired(TypedDict):
    study_id: Token
    objective: Objective
    signal: Signal
    locked_constraints: list[Lock]
    authorized_variables: list[Trial]
    max_native_simulations: Cap
    uncertainty_pct: float | None
    uncertainty_basis: Citation | None
    grid_evidence: Grid | None


class Request(RequestRequired, total=False):
    cost_evidence: CostEvidence | None
    baseline_receipt: JsonName | None
    expected_plan_sha256: Digest | None


class FileRef(TypedDict):
    role: Role
    relative: Text
    sha256: Digest
    bytes: Count


class Receipt(TypedDict):
    schema: ReceiptFormat
    operation: Operation
    run_id: Token
    manifest_name: JsonName
    project: Text
    variant: Text
    year: int
    cli_build: Text
    request_sha256: Digest
    resolved_sha256: Digest
    binding_sha256: Digest | None
    design_digest: Digest | None
    input_sha256: Digest
    files: list[FileRef]
    native_consumption_verified: bool
    association_verified: bool


class RunRecord(TypedDict):
    receipt: Receipt
    original_request: Legacy
    effective_request: Legacy
    source_binding: Legacy | None
    supplied_fields: list[Text]


class Screen(TypedDict):
    method: Method
    rank: Count | None
    estimate_kwh: float | None
    basis: Text


class Check(TypedDict):
    kind: CheckKind
    status: Disposition
    field: Text
    observed: Text | None
    required: Text | None
    source: Citation | None


class Diagnosis(TypedDict):
    signal: Signal
    channel: Text
    value: float | None
    unit: Text
    denominator: Text | None
    finding: Text


class Native(TypedDict):
    receipt: Receipt
    receipt_sha256: Digest
    rows: Count
    step_minutes: int
    timebase_sha256: Digest
    weather_sha256: Digest
    grid_kwh: float
    dc_kwp: Positive
    ac_kw: Positive
    point: Point
    register: Register
    limit_kw: Positive
    peak_kw: float
    excess_hours: Count
    losses: list[Diagnosis]


class Economics(TypedDict):
    pricing: Pricing
    currency: Currency | None
    capex_total: Money | None
    annual_opex: Money | None
    year1_net_benefit: float | None
    npv: float | None


class Deltas(TypedDict):
    grid_kwh: float | None
    grid_pct: float | None
    capex: float | None
    year1_net_benefit: float | None
    npv: float | None


class Change(TypedDict):
    path: Text
    before: Text
    after: Text


class Row(TypedDict):
    candidate_id: Token
    baseline_id: Token
    changes: Patch | None
    derived_changes: list[Change]
    screen: Screen
    state: State
    native: Native | None
    economics: Economics | None
    deltas: Deltas | None
    constraint_checks: list[Check]
    evidence_refs: list[Citation]
    launch_ids: list[Count]
    reason_codes: list[Reason]


class Attempt(TypedDict):
    launch_id: Count
    candidate_id: Token
    project: Text
    outcome: Outcome


class Usage(TypedDict):
    limit: Cap
    launches: Count
    remaining: Cap
    attempts: list[Attempt]
    reused_run_ids: list[Token]
    verified_count: Count
    usable_count: Count
    operator_active_minutes: Money | None
    machine_wait_minutes: Money | None


class Plan(TypedDict):
    route: Route
    request: Request
    outer_sha256: Digest
    baseline_id: Token
    baseline_sha256: Digest | None
    cli_build: Text
    evidence_hashes: list[Digest]
    order: list[Token]


class Study(TypedDict):
    phase: Phase
    plan: Plan
    plan_sha256: Digest
    candidates: list[Row]
    usage: Usage
    blockers: list[Reason]


class Verdict(TypedDict):
    status: Status
    selected_id: Token | None
    tied_ids: list[Token]
    pending_ids: list[Token]
    reason_codes: list[Reason]
    required_evidence: list[Text]
    scope: Scope
    margin: float | None
    threshold: float | None
    unit: Unit


class Ledger(TypedDict):
    schema: Format
    study: Study
    verdict: Verdict
    summary: Text


class Response(TypedDict):
    decision: Ledger
    decision_manifest: JsonName | None


class PackageRun(TypedDict):
    candidate_id: Token
    receipt_sha256: Digest
    prefix: Text


class Package(TypedDict):
    schema: ArchiveFormat
    ledger_sha256: Digest
    runs: list[PackageRun]
    files: list[FileRef]


class ReplayRow(TypedDict):
    candidate_id: Token
    matched: bool
    grid_kwh: float
    delta_kwh: float
    relative_error_pct: Money | None
    excess_hours: Count


class ReplayResult(TypedDict):
    matched: bool
    ledger_sha256: Digest
    runs: list[ReplayRow]
    verdict_matched: bool
    replay_launches: Count
    issues: list[Text]


Execute = Callable[[str, str, Patch | None, bool], tuple[dict, Receipt | None]]

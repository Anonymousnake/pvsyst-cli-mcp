"""TypedDict contracts for hot-path workflow results (incremental static typing)."""
from __future__ import annotations

from typing import Any, Literal, TypedDict

WorkflowStatus = Literal["ready", "ready_for_weather", "prepared", "completed", "needs_review", "blocked", "failed",
                         "confirmation_required", "no_eligible_run", "partial", "error"]


class IssueRecord(TypedDict):
    field: str
    message: str


class DesignFlowPreview(TypedDict, total=False):
    discovery: dict[str, Any] | None
    envelope: dict[str, Any] | None
    weather: dict[str, Any] | None
    prepare: dict[str, Any] | None
    simulation: dict[str, Any] | None
    project_preparation: dict[str, Any] | None
    template_seed: dict[str, Any] | None
    template_seed_write: dict[str, Any] | None
    seed_confirmed: dict[str, Any] | None
    workspace: dict[str, Any] | None
    native: dict[str, Any] | None


class DesignFlowArtifacts(TypedDict, total=False):
    acquire: dict[str, Any]
    prepare: dict[str, Any]
    simulate: dict[str, Any]
    project_preparation: dict[str, Any]
    seed: dict[str, Any]
    planned: dict[str, str]


class DesignFlowResult(TypedDict, total=False):
    status: WorkflowStatus
    stage: str
    dry_run: bool
    operation: str
    prepared: bool
    simulated: bool
    native_consumption_verified: bool
    execution_preflight_complete: bool
    pending_stage: str
    design_temperatures_c: dict[str, int]
    project_temperatures_c: dict[str, int]
    design_evidence: dict[str, Any]
    design_digest: str
    weather_comparison: dict[str, Any]
    issues: list[IssueRecord]
    warnings: list[str]
    selected: dict[str, Any] | None
    preview: DesignFlowPreview
    metrics: dict[str, Any] | None
    artifacts: DesignFlowArtifacts
    recovery: list[Any]
    prepared_project: dict[str, Any]
    diagnostics: dict[str, Any]
    bifacial_metrics: dict[str, Any]
    electrical_shading_metrics: dict[str, Any]
    utility_summary: dict[str, Any]
    p50_p90: dict[str, Any]


class DesignSelectorResult(TypedDict, total=False):
    operation: Literal["compare_design_options"]
    status: WorkflowStatus
    dry_run: bool
    # Legacy selector errors are text; intent and preflight diagnostics carry fields.
    issues: list[str | IssueRecord]
    warnings: list[str]
    site_summary: dict[str, Any]
    candidates: list[dict[str, Any]]
    rejected_candidates: list[dict[str, Any]]
    comparison_table: list[dict[str, Any]]
    recommended_design: dict[str, Any] | None
    report: dict[str, Any] | None
    artifacts: dict[str, Any]
    rank_by: str
    currency: str | None
    economics_summary: dict[str, Any]
    elapsed_seconds: float


class RepowerResult(TypedDict, total=False):
    schema_version: int
    operation: Literal["engineering_revision"]
    scope: str
    dry_run: bool
    status: WorkflowStatus
    stage: str
    phase: str
    native_consumption_verified: bool
    source_preserved: bool
    issues: list[Any]
    warnings: list[str]
    changes: list[Any]
    database_references: list[Any]
    hourly_rows: int
    numeric_columns: list[str]
    result_files: dict[str, Any]
    metrics: dict[str, Any] | None
    artifacts: dict[str, Any]
    baseline: dict[str, Any]
    delta: dict[str, Any]
    baseline_vs_revised: dict[str, Any]
    repower_economics: dict[str, Any]
    error: str

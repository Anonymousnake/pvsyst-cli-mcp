"""Engineering workflows MCP operations: sizing, brownfield revisions, economics, reporting, feasibility, and design comparison."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field, StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    categorized_tool,
    cli,
    resolve_lazy_attr,
    variant_store,
)
from pvsyst_auto.api.schemas import (
    AgeingLossSpec,
    BifacialUpdates,
    EconomicsFinancialConfig,
    EconomicsMonteCarloConfig,
    EconomicsScenarioInput,
    EconomicsSensitivityConfig,
    EconomicsTariffConfig,
    FeasibilityBessSizingConfig,
    FeasibilityInlineComponent,
    FeasibilityReportConfig,
    GridAvailabilityProfile,
    GridStorageUpdates,
    LossRequest,
    P50P90Spec,
    ReportScenarioInput,
    SingleDesignRequest,
    WiringConstraints,
    StrictNum,
    TrackingControls,
    TransformersConfig,
    _StrictModel,
)
from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.api.schemas_limits import InverterLimit, OwnerSettlement, Reference, RoofSection
from pvsyst_auto.api.schemas_economics import EconomicsCalendarConfig, MeterSettlement
from pvsyst_auto.api.schemas_repower import (
    ACCablingUpdates,
    AutoResizeSpec,
    ComponentSwapSpec,
    DCCablingUpdates,
    RepowerEconomicsSpec,
    SubarraySizingOverride,
)

_LAZY_EXPORTS = {
    "suggest_sizing": "pvsyst_auto.engineering.sizing",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class EngineeringChanges(_StrictModel):
    tilt: StrictNum | None = None
    azimuth: StrictNum | None = None
    losses: LossRequest | None = None
    tracking: TrackingControls | None = None
    storage: GridStorageUpdates | None = None
    components: ComponentSwapSpec | None = None
    subarray_sizing: Annotated[list[SubarraySizingOverride], Field(min_length=1, max_length=64)] | None = None
    auto_resize: AutoResizeSpec | None = None
    transformers: TransformersConfig | Literal["remove"] | None = None
    dc_cabling: DCCablingUpdates | None = None
    ac_cabling: ACCablingUpdates | None = None
    bifacial: BifacialUpdates | None = None
    ageing: AgeingLossSpec | None = None
    scene_conflict_policy: Literal["block", "keep_with_warning", "strip_module_layout"] | None = None


class EngineeringRevisionRequest(_StrictModel):
    source_project: StrictStr
    source_variant: StrictStr
    new_project: StrictStr
    new_variant: StrictStr
    objective: StrictStr
    year: StrictInt
    nominal_dc_power_kw: StrictNum
    power_source: StrictStr
    changes: EngineeringChanges
    inverter_limit: InverterLimit | None = None
    owner_settlement: OwnerSettlement | None = None
    roof_section: RoofSection | None = None
    sensitivity_authorization: Reference | None = None
    declarations: dict[StrictStr, Any] | None = None
    report_pages: list[StrictStr] | None = None
    load_manifest_name: StrictStr = ""
    availability: GridAvailabilityProfile | None = None
    compare_with_baseline: StrictBool = False
    baseline_csv_name: StrictStr | None = None
    economics: RepowerEconomicsSpec | None = None


class FeasibilityStudyRequest(_StrictModel):
    """One-shot end-to-end PV & PV+BESS feasibility study request."""

    study_name: Annotated[StrictStr, Field(min_length=1, max_length=100)]
    design: SingleDesignRequest | None = None
    house_run_manifest: StrictStr | None = None
    existing_csv: StrictStr | None = None
    existing_project: StrictStr | None = None
    existing_variant: StrictStr | None = None
    installed_dc_kw: StrictNum | None = None
    synthesize_components: list[FeasibilityInlineComponent] | None = None
    auto_tou_schedule: StrictBool = False
    bess_sizing: FeasibilityBessSizingConfig | None = None
    financial: EconomicsFinancialConfig | None = None
    tariff: EconomicsTariffConfig | None = None
    calendar: EconomicsCalendarConfig | None = None
    sensitivity: EconomicsSensitivityConfig | None = None
    report: FeasibilityReportConfig | None = None
    meter_comparison: dict[StrictStr, Any] | None = None
    meter_settlement: dict[StrictStr, Any] | None = None
    ageing_years: Annotated[list[Annotated[StrictInt, Field(ge=1, le=50)]], Field(min_length=2, max_length=20)] | None = None
    p50_p90: P50P90Spec | None = None
    thresholds: dict[StrictStr, StrictNum] | None = None
    provenance: dict[StrictStr, Any] | None = None
    selection_meta: dict[StrictStr, Any] | None = None
    pareto: dict[StrictStr, Any] | None = None
    tmy_synthesis: dict[StrictStr, Any] | None = None


@categorized_tool()
def pvsyst_suggest_sizing(
    pan_name: StrictStr,
    ond_name: StrictStr,
    target_dc_kw: StrictNum | None = None,
    voltage_standard: Literal["IEC", "UL"] = "IEC",
    min_ambient_c: StrictNum = -10.0,
    min_operating_c: StrictNum = 0.0,
    max_operating_c: StrictNum = 65.0,
    min_dc_ac_ratio: StrictNum = 0.85,
    max_dc_ac_ratio: StrictNum = 1.25,
    capacity_tolerance_pct: StrictNum = 8.0,
    beta_voc_pct_per_c: StrictNum | None = None,
    beta_vmp_pct_per_c: StrictNum | None = None,
    alpha_isc_pct_per_c: StrictNum | None = None,
    allow_asymmetric_mppt: StrictBool = True,
    wiring: WiringConstraints | None = None,
    catalog_selection: dict[StrictStr, Any] | None = None,
    pvc_name: StrictStr | None = None,
    pvc_orientation_tolerance_deg: StrictNum = 3.0,
    pvc_subset: Literal["fixed", "tracker"] | None = None,
) -> dict:
    """Read-only sizing assistant: derive recommended series/parallel/inverter counts and a drop-in
    capacity envelope from PAN/OND files, catalog selection, or a workspace .pvc 3D multi-orientation scene (pvc_name)."""
    if wiring is not None:
        if pvc_name is not None or catalog_selection is not None:
            raise ValueError("Uniform wiring constraints require one specified PAN/OND pair")
        from pvsyst_auto.engineering.wiring_search import solve_wiring
        return solve_wiring(variant_store(), pan_name=pan_name, ond_name=ond_name, target_dc_kw=target_dc_kw,
            wiring=wiring.model_dump(exclude_none=True), voltage_standard=voltage_standard,
            min_ambient_c=min_ambient_c, min_operating_c=min_operating_c, max_operating_c=max_operating_c,
            min_dc_ac_ratio=min_dc_ac_ratio, max_dc_ac_ratio=max_dc_ac_ratio, capacity_tolerance_pct=capacity_tolerance_pct,
            beta_voc_pct_per_c=beta_voc_pct_per_c, beta_vmp_pct_per_c=beta_vmp_pct_per_c, alpha_isc_pct_per_c=alpha_isc_pct_per_c)
    if pvc_name is not None:
        if catalog_selection is not None:
            raise ValueError("Provide either pvc_name or catalog_selection, not both")
        from pvsyst_auto.engineering.pvc_sizing import suggest_pvc_sizing
        return suggest_pvc_sizing(
            variant_store(),
            pan_name=pan_name,
            ond_name=ond_name,
            pvc_name=pvc_name,
            pvc_orientation_tolerance_deg=pvc_orientation_tolerance_deg,
            target_dc_kw=target_dc_kw,
            voltage_standard=voltage_standard,
            min_ambient_c=min_ambient_c,
            min_operating_c=min_operating_c,
            max_operating_c=max_operating_c,
            min_dc_ac_ratio=min_dc_ac_ratio,
            max_dc_ac_ratio=max_dc_ac_ratio,
            beta_voc_pct_per_c=beta_voc_pct_per_c,
            beta_vmp_pct_per_c=beta_vmp_pct_per_c,
            alpha_isc_pct_per_c=alpha_isc_pct_per_c,
            pvc_subset=pvc_subset,
        )
    if target_dc_kw is None:
        raise ValueError("target_dc_kw is required unless pvc_name is provided")
    if catalog_selection is not None:
        from pvsyst_auto.engineering.catalog_selection import select_pv_inverter_from_catalog
        from pvsyst_auto.project.paths import is_reparse_point, safe_filename, workspace_file

        cfg = dict(catalog_selection)
        allowed_keys = {
            "pan_name", "pan_component_id", "meteo_csv", "min_ambient_c", "cold_safety_margin_c",
            "min_operating_c", "max_operating_c", "ac_voltage_v", "phases", "orientation_count",
            "bifacial_current_gain_override", "albedo", "manufacturer", "verified_only",
            "scenario", "top_k", "fallback_to_workspace_generic",
        }
        unknown = sorted(set(cfg) - allowed_keys)
        if unknown:
            raise ValueError(f"Unknown catalog_selection parameter(s): {', '.join(unknown)}")
        ws = cli().workspace
        if cfg.get("meteo_csv") is not None:
            raw_m = str(cfg["meteo_csv"])
            safe_m = safe_filename(raw_m, ".csv")
            resolved_m = next(
                (p for folder in ("UserData", "Meteo", "Results") if (p := workspace_file(ws, folder, safe_m, ".csv")).is_file()),
                workspace_file(ws, "UserData", safe_m, ".csv"),
            )
            if is_reparse_point(resolved_m):
                raise ValueError("meteo_csv cannot be a symlink or reparse point")
            cfg["meteo_csv"] = resolved_m
        pan_id = str(cfg.pop("pan_name", cfg.pop("pan_component_id", pan_name)))
        store = variant_store()
        return select_pv_inverter_from_catalog(
            store,
            pan_name=pan_id,
            target_dc_kw=target_dc_kw,
            voltage_standard=voltage_standard,
            min_dc_ac_ratio=min_dc_ac_ratio,
            max_dc_ac_ratio=max_dc_ac_ratio,
            capacity_tolerance_pct=capacity_tolerance_pct,
            beta_voc_pct_per_c=beta_voc_pct_per_c,
            beta_vmp_pct_per_c=beta_vmp_pct_per_c,
            alpha_isc_pct_per_c=alpha_isc_pct_per_c,
            workspace_store=store if cfg.get("fallback_to_workspace_generic") else None,
            **cfg,
        )
    return resolve_lazy_attr(globals(), "suggest_sizing", "pvsyst_auto.engineering.sizing")(
        variant_store(),
        pan_name=pan_name,
        ond_name=ond_name,
        target_dc_kw=target_dc_kw,
        voltage_standard=voltage_standard,
        min_ambient_c=min_ambient_c,
        min_operating_c=min_operating_c,
        max_operating_c=max_operating_c,
        min_dc_ac_ratio=min_dc_ac_ratio,
        max_dc_ac_ratio=max_dc_ac_ratio,
        capacity_tolerance_pct=capacity_tolerance_pct,
        beta_voc_pct_per_c=beta_voc_pct_per_c,
        beta_vmp_pct_per_c=beta_vmp_pct_per_c,
        alpha_isc_pct_per_c=alpha_isc_pct_per_c,
        allow_asymmetric_mppt=allow_asymmetric_mppt,
    )


@categorized_tool()
def pvsyst_project_handoff(
    project: StrictStr,
    variant: StrictStr,
    declarations: dict[StrictStr, Any] | None = None,
) -> dict:
    """Read saved equipment, counts, orientation/circuit relationships, weather, load,
    and storage settings alongside caller declarations and missing inputs."""
    from pvsyst_auto.engineering.comparison import build_project_handoff

    return build_project_handoff(
        variant_store(),
        project=project,
        variant=variant,
        declarations=declarations,
    )


@categorized_tool()
def pvsyst_run_engineering_task(spec: EngineeringRevisionRequest, dry_run: StrictBool = True) -> dict:
    """Use to modify or repower an EXISTING project (swap PAN/OND, resize strings, AC/DC cabling, MV/HV transformers, AC storage, or A/B baseline delta; use pvsyst_simulate_design for greenfield plants).
    Applies an isolated revision in a new project and runs a full-year simulation."""
    from pvsyst_auto.workflows.revision import run_engineering_task

    return run_engineering_task(cli(), variant_store(), **spec.model_dump(exclude_none=True), dry_run=dry_run)


@categorized_tool()
def pvsyst_evaluate_economics(
    scenarios: list[EconomicsScenarioInput] | None = None,
    batch_summary_csv: StrictStr | None = None,
    ageing_batch_csv: StrictStr | None = None,
    financial: EconomicsFinancialConfig | None = None,
    tariff: EconomicsTariffConfig | None = None,
    sensitivity: EconomicsSensitivityConfig | None = None,
    monte_carlo: EconomicsMonteCarloConfig | None = None,
    p50_p90: P50P90Spec | None = None,
    rank_by: Literal[
        "npv", "irr", "equity_irr", "lcoe", "simple_payback_years",
        "discounted_payback_years", "year1_net_benefit",
    ] = "npv",
    include_cashflow_schedule: StrictBool = True,
    meter_settlement: MeterSettlement | None = None,
    calendar: EconomicsCalendarConfig | None = None,
) -> dict:
    """PV and PV+BESS financial evaluator: streams single or weighted multi-CSV hourly/sub-hourly
    SFI CSVs (or UserBatch summary CSVs) under fixed, TOU, or two-part demand-charge tariffs to
    compute LCOE, NPV, pre/post-tax project IRR, levered Equity IRR and DSCR (via optional VAT,
    CIT, loan financing, and staged OPEX tiers), payback, sensitivity sweeps, optional Rust-accelerated
    Monte-Carlo & Tornado risk distributions, and scenario rankings. Use meter_settlement with
    a tariff alone for monthly no-storage, solar-only charge and grid-enabled bill comparisons.
    Use calendar for exact commissioning-month phased tariffs, month-end discounting, break-even
    thresholds, and explicit compare_to marginal deltas."""
    from pvsyst_auto.engineering.economics import evaluate_economics

    return evaluate_economics(
        workspace=cli().workspace,
        scenarios=[s.model_dump(exclude_none=True) for s in scenarios] if scenarios is not None else None,
        batch_summary_csv=batch_summary_csv,
        ageing_batch_csv=ageing_batch_csv,
        financial=financial.model_dump(exclude_none=True) if financial is not None else None,
        tariff=tariff.model_dump(exclude_none=True) if tariff is not None else None,
        sensitivity=sensitivity.model_dump(exclude_none=True) if sensitivity is not None else None,
        monte_carlo=monte_carlo.model_dump(exclude_none=True) if monte_carlo is not None else None,
        p50_p90=p50_p90.model_dump(exclude_none=True) if p50_p90 is not None else None,
        rank_by=rank_by,
        include_cashflow_schedule=include_cashflow_schedule,
        meter_settlement=meter_settlement.model_dump(exclude_none=True) if meter_settlement else None,
        **({"calendar": calendar.model_dump(exclude_none=True)} if calendar is not None else {}),
    )


@categorized_tool(meta={"ui": {"resourceUri": "ui://pvsyst/preview/latest"}})
def pvsyst_generate_report(
    title: StrictStr,
    output_name: StrictStr,
    scenarios: Annotated[list[ReportScenarioInput], Field(min_length=1, max_length=20)],
    financial: EconomicsFinancialConfig | None = None,
    tariff: EconomicsTariffConfig | None = None,
    sensitivity: EconomicsSensitivityConfig | None = None,
    monte_carlo: EconomicsMonteCarloConfig | None = None,
    p50_p90: P50P90Spec | None = None,
    bess_optimization: dict[StrictStr, Any] | None = None,
    batch_summary_csv: StrictStr | None = None,
    ageing_batch_csv: StrictStr | None = None,
    layout_preview: dict[StrictStr, Any] | None = None,
    include_3d_layout: StrictBool = False,
    language: Literal["zh", "en"] = "zh",
    plotlyjs: Literal["cdn", "embed"] = "cdn",
    thresholds: dict[StrictStr, StrictNum] | None = None,
    overwrite: StrictBool = False,
    dry_run: StrictBool = False,
    excel_output_name: StrictStr | None = None,
    interactive_3d_name: StrictStr | None = None,
    provenance: dict[StrictStr, Any] | None = None,
    verification_gate: dict[StrictStr, Any] | None = None,
    electrical_bom: dict[StrictStr, Any] | None = None,
    sld_output_name: StrictStr | None = None,
    calendar: EconomicsCalendarConfig | None = None,
    house_run_manifest: StrictStr | None = None,
    meter_comparison: dict[StrictStr, Any] | None = None,
    meter_settlement: dict[StrictStr, Any] | None = None,
    sharding_summary: dict[StrictStr, Any] | None = None,
) -> dict:
    """Use to render an interactive bilingual Plotly HTML engineering report from finished CSVs (use pvsyst_export_engineering_delivery for a ZIP archive).
    Includes monthly yield/PR combo, loss waterfall, typical 24h PV/load/BESS/TOU profile, monthly peak demand shaving, 25-year cumulative cashflow, sensitivity tornado, optional BESS heatmap/Pareto, batch sweep curves, 2D/3D layout maps, diagnostics, print-ready CSS, and optional live-formula .xlsx workbook."""
    from pvsyst_auto.workflows.report import generate_report

    return generate_report(
        workspace=cli().workspace,
        store=variant_store(),
        title=title,
        output_name=output_name,
        scenarios=[s.model_dump(exclude_none=True) for s in scenarios],
        financial=financial.model_dump(exclude_none=True) if financial is not None else None,
        tariff=tariff.model_dump(exclude_none=True) if tariff is not None else None,
        sensitivity=sensitivity.model_dump(exclude_none=True) if sensitivity is not None else None,
        monte_carlo=monte_carlo.model_dump(exclude_none=True) if monte_carlo is not None else None,
        p50_p90=p50_p90.model_dump(exclude_none=True) if p50_p90 is not None else None,
        bess_optimization=bess_optimization,
        batch_summary_csv=batch_summary_csv,
        ageing_batch_csv=ageing_batch_csv,
        layout_preview=layout_preview,
        include_3d_layout=include_3d_layout,
        language=language,
        plotlyjs=plotlyjs,
        thresholds=thresholds,
        overwrite=overwrite,
        dry_run=dry_run,
        excel_output_name=excel_output_name,
        interactive_3d_name=interactive_3d_name,
        provenance=provenance,
        verification_gate=verification_gate,
        electrical_bom=electrical_bom,
        sld_output_name=sld_output_name,
        **({"calendar": calendar.model_dump(exclude_none=True)} if calendar is not None else {}),
        **({"house_run_manifest": house_run_manifest} if house_run_manifest is not None else {}),
        **({"meter_comparison": meter_comparison} if meter_comparison is not None else {}),
        **({"meter_settlement": meter_settlement} if meter_settlement is not None else {}),
        **({"sharding_summary": sharding_summary} if sharding_summary is not None else {}),
    )


@categorized_tool()
def pvsyst_export_engineering_delivery(
    manifest_name: StrictStr,
    output_name: StrictStr,
    dry_run: StrictBool = True,
    comparison_name: StrictStr = "",
    excel_name: StrictStr = "",
    preview_html_name: StrictStr = "",
    dxf_name: StrictStr = "",
    sld_name: StrictStr = "",
    engineering_audits: dict[StrictStr, Any] | None = None,
    native_handover: Annotated[StrictBool, Field(description="Open in PVsyst instead of Python replay.")] = False,
) -> dict:
    """ZIP a completed revision in Results. Default: exact replay with optional attachments. native_handover=True: one bound grid revision for PVsyst, no attachments or replay.json. Preview with dry_run."""
    from pvsyst_auto.workflows.revision import export_engineering_delivery

    return export_engineering_delivery(
        variant_store(),
        manifest_name=manifest_name,
        output_name=output_name,
        dry_run=dry_run,
        comparison_name=comparison_name,
        excel_name=excel_name,
        preview_html_name=preview_html_name,
        dxf_name=dxf_name,
        sld_name=sld_name,
        engineering_audits=engineering_audits,
        native_handover=native_handover,
    )


@categorized_tool()
def pvsyst_run_feasibility_study(
    spec: FeasibilityStudyRequest | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
    verbose: StrictBool = False,
    force_rerun: StrictBool = False,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
    ctx: Context | None = None,
) -> dict:
    """Use for a one-shot end-to-end C&I PV or PV+BESS feasibility study chaining synthesis, simulation/reuse, diagnostics, TOU/BESS sizing, economics, and Plotly HTML report.
    Defaults to dry_run=true; requires dry_run=false and confirm=true to write. Automatically resumes verified cached simulations unless force_rerun=true. Pass background=true with dry_run=false and confirm=true for long runs, then poll with job_id only."""
    if job_id is not None:
        if spec is not None or background or not dry_run or confirm or verbose or force_rerun:
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background feasibility study")
        from pvsyst_auto.workflows._study_jobs import poll_feasibility_job
        return poll_feasibility_job(cli().workspace, job_id=job_id)
    if spec is None:
        raise ValueError("Provide spec to preview/run a feasibility study, or job_id to poll an existing background job")
    from pvsyst_auto.workflows.progress import make_progress
    from pvsyst_auto.workflows.optimize import run_feasibility_study

    dumped = spec.model_dump(exclude_none=True)
    current = cli()
    store = variant_store()
    if background:
        if dry_run or not confirm:
            raise ValueError("background=true requires dry_run=false and confirm=true")
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._study_jobs import submit_feasibility_job
        return submit_feasibility_job(
            workspace=current.workspace,
            spec_dict=dumped,
            verbose=verbose,
            force_rerun=force_rerun,
            runtime=current_runtime.get(),
            runner=lambda: run_feasibility_study(
                current, store, spec=dumped, dry_run=False, confirm=True,
                verbose=verbose, force_rerun=force_rerun, progress=None,
            ),
        )
    return run_feasibility_study(
        current,
        store,
        spec=dumped,
        dry_run=dry_run,
        confirm=confirm,
        verbose=verbose,
        force_rerun=force_rerun,
        progress=make_progress(ctx),
    )


@categorized_tool()
def pvsyst_compare_design_options(
    spec: DesignOptionsRequest | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
    force_rerun: StrictBool = False,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
    ctx: Context | None = None,
) -> dict:
    """Use to compare greenfield PV mounting architectures (ground_sheds/tracker/dome or roof_flat_tilted/dome/flush including multi-elevation planes) under shared weather, grid limit, and budget.
    Simulates surviving designs (<= 12 candidates), applies evidence gating before selecting recommended_design, and optionally renders a Plotly HTML report. Pass background=true with dry_run=false and confirm=true for long runs, then poll with job_id only."""
    if job_id is not None:
        if spec is not None or background or not dry_run or confirm or force_rerun:
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background design comparison")
        from pvsyst_auto.workflows._selector_jobs import poll_selector_job
        return poll_selector_job(cli().workspace, job_id=job_id)
    if spec is None:
        raise ValueError("Provide spec to preview/run a design comparison, or job_id to poll an existing background job")
    from pvsyst_auto.workflows.progress import make_progress
    from pvsyst_auto.workflows.design_selector import compare_design_options

    dumped = spec.model_dump(exclude_none=True)
    current = cli()
    store = variant_store()
    if background:
        if dry_run or not confirm:
            raise ValueError("background=true requires dry_run=false and confirm=true")
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._selector_jobs import submit_selector_job
        return submit_selector_job(
            workspace=current.workspace,
            store=store,
            spec_dict=dumped,
            force_rerun=force_rerun,
            runtime=current_runtime.get(),
            runner=lambda progress_cb=None: compare_design_options(
                current, store, spec=dumped, dry_run=False, confirm=True,
                force_rerun=force_rerun, progress=progress_cb,
            ),
        )
    return compare_design_options(
        current,
        store,
        spec=dumped,
        dry_run=dry_run,
        confirm=confirm,
        force_rerun=force_rerun,
        progress=make_progress(ctx),
    )

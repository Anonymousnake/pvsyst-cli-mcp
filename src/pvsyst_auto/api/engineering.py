"""Engineering workflows MCP operations: sizing, brownfield revisions, economics, reporting, feasibility, and design comparison."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    _maybe_autoload_active_tools,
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
    StrictNum,
    TrackingControls,
    TransformersConfig,
    _StrictModel,
)
from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.api.schemas_repower import (
    ACCablingUpdates,
    AutoResizeSpec,
    ComponentSwapSpec,
    DCCablingUpdates,
    RepowerEconomicsSpec,
    SubarraySizingOverride,
)
_LAZY_EXPORTS = {
    "EngineeringBriefRequest": "pvsyst_auto.engineering.review",
    "review_engineering_brief": "pvsyst_auto.engineering.review",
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
    declarations: dict[StrictStr, Any] | None = None
    report_pages: list[StrictStr] | None = None
    load_manifest_name: StrictStr = ""
    availability: GridAvailabilityProfile | None = None
    compare_with_baseline: StrictBool = False
    baseline_csv_name: StrictStr | None = None
    economics: RepowerEconomicsSpec | None = None


class EngineeringScenario(_StrictModel):
    label: StrictStr
    project: StrictStr
    variant: StrictStr
    csv_name: StrictStr
    declared_changes: list[StrictStr]
    run_manifest_name: StrictStr = ""
    year: StrictInt | None = None
    nominal_dc_power_kw: StrictNum | None = None
    assumptions: list[StrictStr] | None = None


class EngineeringBlock(_StrictModel):
    id: Annotated[StrictStr, Field(min_length=1, max_length=100)]
    source_subarray_id: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    count: Annotated[StrictInt, Field(ge=1, le=100)]


class FeasibilityStudyRequest(_StrictModel):
    """One-shot end-to-end PV & PV+BESS feasibility study request."""

    study_name: Annotated[StrictStr, Field(min_length=1, max_length=100)]
    design: SingleDesignRequest | None = None
    existing_csv: StrictStr | None = None
    existing_project: StrictStr | None = None
    existing_variant: StrictStr | None = None
    installed_dc_kw: StrictNum | None = None
    synthesize_components: list[FeasibilityInlineComponent] | None = None
    auto_tou_schedule: StrictBool = False
    bess_sizing: FeasibilityBessSizingConfig | None = None
    financial: EconomicsFinancialConfig | None = None
    tariff: EconomicsTariffConfig | None = None
    sensitivity: EconomicsSensitivityConfig | None = None
    report: FeasibilityReportConfig | None = None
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
    target_dc_kw: StrictNum,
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
    catalog_selection: dict[StrictStr, Any] | None = None,
) -> dict:
    """Read-only sizing assistant: derive recommended series/parallel/inverter counts and a drop-in
    capacity envelope from readable PAN/OND files or catalog-driven inverter selection (requires engineering review)."""
    if catalog_selection is not None:
        from pvsyst_auto.catalog.mcp_bridge import _approved_mcp_catalog_root, resolve_mcp_catalog_dir
        from pvsyst_auto.catalog.store import CatalogStore
        from pvsyst_auto.engineering.catalog_selection import select_pv_inverter_from_catalog
        from pvsyst_auto.project.paths import safe_filename, workspace_file

        cfg = dict(catalog_selection)
        allowed_keys = {
            "catalog_dir", "pan_component_id", "meteo_csv", "min_ambient_c", "cold_safety_margin_c",
            "min_operating_c", "max_operating_c", "ac_voltage_v", "phases", "orientation_count",
            "bifacial_current_gain_override", "albedo", "manufacturer", "verified_only",
            "scenario", "top_k", "fallback_to_workspace_generic",
        }
        unknown = sorted(set(cfg) - allowed_keys)
        if unknown:
            raise ValueError(f"Unknown catalog_selection parameter(s): {', '.join(unknown)}")
        ws = cli().workspace
        approved_root = _approved_mcp_catalog_root(ws)
        resolved_cat = resolve_mcp_catalog_dir(ws, cfg.pop("catalog_dir", None))
        cat_store = CatalogStore(resolved_cat, allowed_root=approved_root)
        if cfg.get("meteo_csv") is not None:
            from pvsyst_auto.catalog.store import assert_no_reparse_ancestors
            raw_m = str(cfg["meteo_csv"])
            safe_m = safe_filename(raw_m, ".csv")
            resolved_m = next(
                (p for folder in ("UserData", "Meteo", "Results") if (p := workspace_file(ws, folder, safe_m, ".csv")).is_file()),
                workspace_file(ws, "UserData", safe_m, ".csv"),
            )
            assert_no_reparse_ancestors(resolved_m, label="meteo_csv")
            cfg["meteo_csv"] = resolved_m
        pan_id = str(cfg.pop("pan_component_id", pan_name))
        return select_pv_inverter_from_catalog(
            cat_store,
            pan_component_id=pan_id,
            target_dc_kw=target_dc_kw,
            voltage_standard=voltage_standard,
            min_dc_ac_ratio=min_dc_ac_ratio,
            max_dc_ac_ratio=max_dc_ac_ratio,
            capacity_tolerance_pct=capacity_tolerance_pct,
            beta_voc_pct_per_c=beta_voc_pct_per_c,
            beta_vmp_pct_per_c=beta_vmp_pct_per_c,
            alpha_isc_pct_per_c=alpha_isc_pct_per_c,
            workspace_store=variant_store() if cfg.get("fallback_to_workspace_generic") else None,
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
def pvsyst_prepare_block_project(
    source_project: StrictStr,
    source_variant: StrictStr,
    new_project: StrictStr,
    blocks: Annotated[list[EngineeringBlock], Field(min_length=1, max_length=100)],
    dry_run: StrictBool = True,
) -> dict:
    """Assemble a new project by repeating fixed subarray blocks from a template project
    by integer counts (1..100 total blocks covering every source subarray)."""
    from pvsyst_auto.workflows.simulation import prepare_block_project

    return prepare_block_project(
        variant_store(),
        source_project=source_project,
        source_variant=source_variant,
        new_project=new_project,
        blocks=[block.model_dump() for block in blocks],
        dry_run=dry_run,
    )


@categorized_tool()
def pvsyst_review_engineering_brief(brief: EngineeringBriefRequest) -> dict:
    """Check structured feasibility claims (module/inverter counts, strings, block schedules,
    and required PAN/OND/weather filenames) for internal consistency and missing inputs."""
    return resolve_lazy_attr(globals(), "review_engineering_brief", "pvsyst_auto.engineering.review")(brief)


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
def pvsyst_compare_engineering_scenarios(
    objective: StrictStr,
    scenarios: list[EngineeringScenario],
    output_name: StrictStr,
    dry_run: StrictBool = True,
) -> dict:
    """Compare two or three completed simulation runs against a baseline scenario and write
    JSON, CSV, and Markdown comparison reports under workspace/Results."""
    from pvsyst_auto.engineering.comparison import compare_engineering_scenarios

    return compare_engineering_scenarios(
        variant_store(),
        objective=objective,
        scenarios=[scenario.model_dump(exclude_none=True) for scenario in scenarios],
        output_name=output_name,
        dry_run=dry_run,
    )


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
) -> dict:
    """PV and PV+BESS financial evaluator: streams single or weighted multi-CSV hourly/sub-hourly
    SFI CSVs (or UserBatch summary CSVs) under fixed, TOU, or two-part demand-charge tariffs to
    compute LCOE, NPV, pre/post-tax project IRR, levered Equity IRR and DSCR (via optional VAT,
    CIT, loan financing, and staged OPEX tiers), payback, sensitivity sweeps, optional Rust-accelerated
    Monte-Carlo & Tornado risk distributions, and scenario rankings."""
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
) -> dict:
    """Bundle a completed engineering run (and optional comparison/Excel/3D HTML preview/DXF layout/SLD schematic/pre-construction audits) with its PRJ/VC,
    result CSV/PDF, and Markdown handoff summary into a ZIP archive under workspace/Results."""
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
    )


@categorized_tool()
def pvsyst_run_feasibility_study(
    spec: FeasibilityStudyRequest,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
) -> dict:
    """Use for a one-shot end-to-end C&I PV or PV+BESS feasibility study chaining synthesis, simulation/reuse, diagnostics, TOU/BESS sizing, economics, and Plotly HTML report (use pvsyst_compare_design_options to select among PV mounting architectures).
    Defaults to dry_run=true; requires dry_run=false and confirm=true to write."""
    from pvsyst_auto.workflows.optimize import run_feasibility_study

    dumped = spec.model_dump(exclude_none=True)
    if isinstance((dumped.get("bess_sizing") or {}).get("catalog_bess"), dict):
        from pvsyst_auto.catalog.mcp_bridge import _approved_mcp_catalog_root, resolve_mcp_catalog_dir
        ws = cli().workspace
        cb = dict(dumped["bess_sizing"]["catalog_bess"])
        if "_allowed_root" in cb:
            raise ValueError("Unknown catalog_bess parameter(s): _allowed_root")
        cb["catalog_dir"] = str(resolve_mcp_catalog_dir(ws, cb.get("catalog_dir")))
        cb["_allowed_root"] = str(_approved_mcp_catalog_root(ws))
        dumped["bess_sizing"] = {**dumped["bess_sizing"], "catalog_bess": cb}
    return run_feasibility_study(
        cli(),
        variant_store(),
        spec=dumped,
        dry_run=dry_run,
        confirm=confirm,
    )


@categorized_tool()
def pvsyst_compare_design_options(
    spec: DesignOptionsRequest,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
) -> dict:
    """Use to compare greenfield PV mounting architectures (ground_sheds vs ground_tracker vs ground_dome) on the same site under shared weather, grid limit, and budget (use pvsyst_simulate_design for one chosen architecture).
    Simulates surviving designs (<= 12 candidates), ranks LCOE/NPV/IRR/yield with differentiated CAPEX/OPEX, and optionally renders a Plotly HTML report. Defaults to dry_run=true; requires dry_run=false and confirm=true to write."""
    from pvsyst_auto.workflows.design_selector import compare_design_options

    return compare_design_options(
        cli(),
        variant_store(),
        spec=spec.model_dump(exclude_none=True),
        dry_run=dry_run,
        confirm=confirm,
    )


_TOOLS_READY = True
_maybe_autoload_active_tools()

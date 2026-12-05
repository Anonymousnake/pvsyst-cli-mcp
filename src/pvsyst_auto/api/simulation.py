"""Simulation orchestration MCP operations; weather, storage, results, and engineering live in sibling api modules."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    _maybe_autoload_active_tools,
    categorized_tool,
    cli,
    components,
    optional_path,
    resolve_lazy_attr,
    simulation_csv_path,
    variant_store,
    workspace_path,
)
from pvsyst_auto.api.schemas import (
    BessSizingParams,
    BessVerifyConfig,
    ConstantNativeLoad,
    DailyNativeLoad,
    EconomicsFinancialConfig,
    EconomicsTariffConfig,
    HourlyCsvBessLoad,
    HouseTaskRequest,
    SingleDesignRequest,
    SourceDeclarationRequest,
    SourceTextRequest,
    SourcedDesignGoals,
    SourcedHouseTaskRequest,
    StrictNum,
    _StrictModel,
)
from pvsyst_auto.native.cli import VAR_GROUPS, build_sfi

_LAZY_EXPORTS = {
    "sourced_component": "pvsyst_auto.components.editor",
    "poll_batch_sweep_job": "pvsyst_auto.workflows.batch",
    "run_batch_sweep": "pvsyst_auto.workflows.batch",
    "optimize_bess_sizing": "pvsyst_auto.workflows.bess_optimize",
    "simulate_design": "pvsyst_auto.workflows.design",
    "optimize_variant": "pvsyst_auto.workflows.optimize",
    "prepare_sourced_design": "pvsyst_auto.workflows.sourced_design",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class BatchSweepRequest(_StrictModel):
    """Parametric PVsyst UserBatch sweep specification (Cartesian grid or explicit scenarios)."""

    project: StrictStr
    variant: StrictStr
    sweep_name: StrictStr
    grid: dict[StrictStr, list[Any]] | None = None
    scenarios: list[dict[StrictStr, Any]] | None = None
    result_variables: list[StrictStr] | None = None
    sort_by: StrictStr = "E_Grid"
    sort_descending: StrictBool = True
    export_hourly: StrictBool = False
    log_level: StrictInt | None = 3
    allow_window_creation: StrictBool | None = None
    use_cache: StrictBool = False
    surrogate_top_k: Annotated[StrictInt, Field(ge=1, le=50)] | None = None
    surrogate_mode: Literal["rbf", "physics_bvh"] = "rbf"


@categorized_tool()
def pvsyst_build_sfi(filename: str, variables: str = "all_common", time_step: str = "hour") -> dict:
    """Create a new export definition (.SFI) in workspace/Models from a preset group
    (energy, inverter_losses, all_common, shading, soiling, grid_limit, grid_storage, bifacial)
    or comma-separated vi* variables, with time_step='hour' (default), 'subhour', 'day', or 'month'."""
    with cli()._lock:
        target = workspace_path("Models", filename, ".sfi")
        names = (VAR_GROUPS[variables] if variables in VAR_GROUPS
                 else [part.strip() for part in variables.split(",")])
        build_sfi(target, list(names), time_step=time_step)
    return {"sfi": str(target), "variables": list(names), "time_step": time_step.strip().lower()}


@categorized_tool()
def pvsyst_run_batch_sweep(
    spec: BatchSweepRequest | None = None,
    dry_run: StrictBool = True,
    background: StrictBool | None = None,
    job_id: StrictStr | None = None,
) -> dict:
    """Use for parametric multi-variable PVsystCLI sweeps (tilt, pitch, albedo, soiling, MPPT, <=100 scenarios) on an existing project/variant (use pvsyst_optimize_bess_sizing for fast BESS capacity sweeps).
    When background is omitted, sweeps with >=4 scenarios automatically run in the background (poll with job_id) to avoid MCP timeouts; pass background=false to force synchronous execution."""
    if job_id is not None:
        if spec is not None:
            raise ValueError("Provide either job_id (to poll an existing background sweep) or spec, not both")
        return resolve_lazy_attr(globals(), "poll_batch_sweep_job", "pvsyst_auto.workflows.batch")(cli(), job_id)
    if spec is None:
        raise ValueError("Provide spec to start/preview a batch sweep, or job_id to poll a running background sweep")
    return resolve_lazy_attr(globals(), "run_batch_sweep", "pvsyst_auto.workflows.batch")(
        cli(),
        project=spec.project,
        variant=spec.variant,
        sweep_name=spec.sweep_name,
        grid=spec.grid,
        scenarios=spec.scenarios,
        result_variables=spec.result_variables,
        sort_by=spec.sort_by,
        sort_descending=spec.sort_descending,
        export_hourly=spec.export_hourly,
        dry_run=dry_run,
        background=background,
        log_level=spec.log_level,
        allow_window_creation=spec.allow_window_creation,
        use_cache=spec.use_cache,
        surrogate_top_k=spec.surrogate_top_k,
        surrogate_mode=spec.surrogate_mode,
    )

@categorized_tool()
def pvsyst_optimize_variant(
        project: StrictStr, variant: StrictStr, csv_name: StrictStr,
        max_iterations: Annotated[StrictInt, Field(ge=1, le=5)] = 2,
        allow_resize: StrictBool = True,
        min_ambient_c: StrictNum = -10.0,
        max_operating_c: StrictNum = 65.0,
        thresholds: dict[StrictStr, StrictNum] | None = None,
        sfi_name: StrictStr | None = None,
        time_step: Literal["hour", "subhour"] = "hour",
        allow_window_creation: StrictBool | None = None,
        dry_run: StrictBool = True,
        confirm: StrictBool = False) -> dict:
    """Use after pvsyst_diagnose_results to automatically clone, patch, and re-simulate an existing variant to resolve anomalies (use pvsyst_run_engineering_task for deliberate design revisions/repowering).
    Default dry_run=true returns deterministic remediation actions and diffs; dry_run=false with confirm=true clones sequential variants up to max_iterations (1..5)."""
    return resolve_lazy_attr(globals(), "optimize_variant", "pvsyst_auto.workflows.optimize")(
        cli(), variant_store(),
        project=project, variant=variant, csv_name=csv_name,
        max_iterations=max_iterations, allow_resize=allow_resize,
        min_ambient_c=min_ambient_c, max_operating_c=max_operating_c,
        thresholds=thresholds, sfi_name=sfi_name, time_step=time_step,
        allow_window_creation=allow_window_creation,
        dry_run=dry_run, confirm=confirm,
    )


@categorized_tool()
def pvsyst_optimize_bess_sizing(
        baseline_csv: StrictStr,
        installed_dc_kw: StrictNum,
        bess_kwh_values: Annotated[list[StrictNum], Field(min_length=1, max_length=20)],
        pcs_kw_values: Annotated[list[StrictNum], Field(min_length=1, max_length=15)],
        tariff: EconomicsTariffConfig,
        financial: EconomicsFinancialConfig,
        strategies: list[Literal["self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving", "spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"]] | None = None,
        load_profile: ConstantNativeLoad | DailyNativeLoad | HourlyCsvBessLoad | None = None,
        bess_params: BessSizingParams | None = None,
        pcs_capex_per_kw: StrictNum = 0.0,
        rank_by: Literal["npv", "irr", "lcoe", "simple_payback_years", "discounted_payback_years"] = "npv",
        verify_top_k: Annotated[StrictInt, Field(ge=0, le=5)] = 0,
        verify_config: BessVerifyConfig | None = None,
        catalog_bess: dict[StrictStr, Any] | None = None,
        dry_run: StrictBool = True,
        confirm: StrictBool = False) -> dict:
    """Use to optimize hybrid PV+BESS battery energy (kWh), PCS power (kW), and dispatch strategy economics (use pvsyst_run_batch_sweep for general PV physical sweeps).
    Stage 1 runs a pure-Python grid sweep with Pareto frontier and heatmap; optional Stage 2 (verify_top_k 1..5 with dry_run=false and confirm=true) runs PVsystCLI to reconcile exact KPIs."""
    current = cli()
    bounded_cb = None
    if catalog_bess is not None:
        from pvsyst_auto.catalog.mcp_bridge import _approved_mcp_catalog_root, resolve_mcp_catalog_dir
        bounded_cb = dict(catalog_bess)
        if "_allowed_root" in bounded_cb:
            raise ValueError("Unknown catalog_bess parameter(s): _allowed_root")
        bounded_cb["catalog_dir"] = str(resolve_mcp_catalog_dir(current.workspace, bounded_cb.get("catalog_dir")))
        bounded_cb["_allowed_root"] = str(_approved_mcp_catalog_root(current.workspace))
    return resolve_lazy_attr(globals(), "optimize_bess_sizing", "pvsyst_auto.workflows.bess_optimize")(
        workspace=current.workspace,
        cli=current,
        store=variant_store(),
        baseline_csv=baseline_csv,
        installed_dc_kw=installed_dc_kw,
        bess_kwh_values=bess_kwh_values,
        pcs_kw_values=pcs_kw_values,
        tariff=tariff.model_dump(exclude_none=True),
        financial=financial.model_dump(exclude_none=True),
        strategies=strategies,
        load_profile=load_profile.model_dump(exclude_none=True) if load_profile is not None else None,
        bess_params=bess_params.model_dump(exclude_none=True) if bess_params is not None else None,
        pcs_capex_per_kw=pcs_capex_per_kw,
        rank_by=rank_by,
        verify_top_k=verify_top_k,
        verify_config=verify_config.model_dump(exclude_none=True) if verify_config is not None else None,
        catalog_bess=bounded_cb,
        dry_run=dry_run,
        confirm=confirm,
    )


@categorized_tool()
def pvsyst_run_house_task(spec: HouseTaskRequest, dry_run: StrictBool = True,
                            confirm: StrictBool = False, resume: StrictBool = False,
                            retry_simulation: StrictBool = False) -> dict:
    """Use for 3D rooftop house PV modeling with custom roof planes and nearby shading obstacles (use pvsyst_simulate_design for greenfield flat/utility ground arrays).
    Builds a .pvc2 3D house scene, writes a native headless variant, binds orientations, and runs a full-year CLI simulation with checkpoint resume."""
    from pvsyst_auto.workflows.house import run_house_task
    store = variant_store()
    return run_house_task(store, store.components, cli(), request=spec.model_dump(exclude_none=True),
        dry_run=dry_run, confirm=confirm, resume=resume, retry_simulation=retry_simulation)

@categorized_tool()
def pvsyst_run_simulation(project: str, variant: str,
                          sfi_name: str = "", csv_name: str = "", pdf_name: str = "",
                          met_name: str = "", rvt_name: str = "",
                          params_name: str = "", batch_params_name: str = "",
                          batch_rvt_name: str = "", site_name: str = "",
                          synthetic_weather: StrictBool = False,
                          time_step: str = "", start_date: str = "", end_date: str = "",
                          report_language: str = "", report_pages: str = "",
                          recompute_shading: StrictBool | None = None,
                          log_level: StrictInt | None = None,
                          allow_window_creation: StrictBool | None = None) -> dict:
    """Use to run PVsystCLI.exe directly on an ALREADY PREPARED project/variant (use pvsyst_simulate_design for end-to-end greenfield synthesis + weather + simulation).
    Writes CSV/PDF outputs to Results or batch outputs to UserBatch/UserHourly."""
    current = cli()
    with current._lock:
        options = dict(
            sfi=optional_path("Models", sfi_name, ".sfi"),
            out_csv=simulation_csv_path(csv_name),
            report_pdf=optional_path("Results", pdf_name, ".pdf"),
            met=optional_path("Meteo", met_name, ".met"),
            rvt=optional_path("Models", rvt_name, ".rvt"),
            params=optional_path("UserData", params_name, ".dat"),
            batch_params=optional_path("UserBatch", batch_params_name, ".csv"),
            batch_rvt=optional_path("UserBatch", batch_rvt_name, ".rvt"),
            site=optional_path("Sites", site_name, ".sit"),
            synthetic_weather=synthetic_weather, time_step=time_step or None,
            start_date=start_date or None, end_date=end_date or None,
            report_language=report_language or None,
            report_pages=[p.strip() for p in report_pages.split(",")] if report_pages else None,
            recompute_shading=recompute_shading, log_level=log_level,
            allow_window_creation=allow_window_creation,
        )
        # Pure filename/path/date/output checks run before any license query or help launch.
        current.preflight_run_simulation(project, variant, **options)
        from pvsyst_auto.project.paths import read_pending_synthetic_bootstrap
        pending = read_pending_synthetic_bootstrap(current.workspace, project) if synthetic_weather else None
        should_rebind = bool(
            synthetic_weather and pending is not None and site_name
            and (not pending.get("site") or pending["site"].casefold() == site_name.casefold())
        )
        if should_rebind and not csv_name:
            raise ValueError(
                f"Finalizing pending synthetic project {project} requires csv_name so generated weather can be verified and rebound"
            )
        license_state = current.license_info(allow_window_creation=allow_window_creation)
        if license_state.get("status") == "TRIAL" and license_state.get("remaining_executions") == 0:
            raise ValueError("PVsystCLI reports no remaining trial executions")
        sim_result = current.run_simulation(project, variant, **options)
        if should_rebind and sim_result.get("csv"):
            from pvsyst_auto.project.synthesize import rebind_synthetic_meteo
            if not rebind_synthetic_meteo(variant_store(), project, site_name, Path(sim_result["csv"]), sim_result):
                sim_result["status"] = "needs_review"
        if sim_result.get("csv") and not options.get("batch_params"):
            from pvsyst_auto.engineering.diagnostics import compact_diagnostics_summary, diagnose_simulation_csv

            diag = None
            try:
                diag = diagnose_simulation_csv(
                    sim_result["csv"], store=variant_store(), project=project, variant=variant,
                )
            except (ValueError, OSError):
                try:
                    diag = diagnose_simulation_csv(sim_result["csv"])
                except (ValueError, OSError):
                    diag = None
            if diag is not None:
                sim_result["physical_diagnostics"] = compact_diagnostics_summary(diag)
                if diag.get("needs_review") or diag.get("status") == "blocked":
                    sim_result["status"] = "needs_review"
                else:
                    sim_result.setdefault("status", "completed")
        return sim_result

@categorized_tool()
def pvsyst_simulate_design(spec: SingleDesignRequest, dry_run: StrictBool = True,
                           verbose: StrictBool = False,
                           dxf_output_name: StrictStr | None = None,
                           sld_output_name: StrictStr | None = None,
                           apply_cabling_feedback: StrictBool = False,
                           cabling_options: dict[StrictStr, Any] | None = None) -> dict:
    """Use as the default end-to-end entry for ONE new greenfield project (fixed_unshaded_grid, ground_sheds, ground_tracker, ground_dome, or stand_alone off-grid; use pvsyst_compare_design_options to rank multiple architectures or pvsyst_run_house_task for 3D rooftop houses).
    Combines component lookup, zero-template synthesis, sizing, optional 3D terrain/bifacial/MV-HV transformers, weather acquisition/preparation, full-year simulation, and optional AutoCAD DXF/SLD export with 3D cabling-loss closed-loop re-simulation (apply_cabling_feedback=true)."""
    spec_dict = spec.model_dump(exclude_none=True)
    ws = cli().workspace
    if dxf_output_name is not None or sld_output_name is not None:
        from pvsyst_auto.workflows._cabling_feedback import preflight_design_cad_targets
        preflight_design_cad_targets(workspace=ws, dxf_output_name=dxf_output_name, sld_output_name=sld_output_name, dry_run=dry_run)
    res = resolve_lazy_attr(globals(), "simulate_design", "pvsyst_auto.workflows.design")(
        cli(), variant_store(), spec=spec_dict, dry_run=dry_run, verbose=verbose,
    )
    if res.get("status") not in ("blocked", "error", "failed") and (dxf_output_name or sld_output_name or apply_cabling_feedback):
        from pvsyst_auto.workflows._cabling_feedback import maybe_run_design_cad_and_cabling
        res.update(maybe_run_design_cad_and_cabling(
            cli=cli(), store=variant_store(), spec=spec_dict, result=res,
            dxf_output_name=dxf_output_name, sld_output_name=sld_output_name,
            apply_cabling_feedback=apply_cabling_feedback, cabling_options=cabling_options,
            resimulate=True, dry_run=dry_run,
        ))
    return res

@categorized_tool()
def pvsyst_prepare_sourced_design(pan_name: StrictStr, ond_name: StrictStr,
                                  sources: dict[str, SourceTextRequest],
                                  declarations: list[SourceDeclarationRequest],
                                  design: SourcedDesignGoals | None = None) -> dict:
    """Bind cited datasheet values and units against loose PAN/OND files to build
    an electrical_design envelope request."""
    selected = {}
    store = components()
    _sourced_component = resolve_lazy_attr(globals(), "sourced_component", "pvsyst_auto.components.editor")
    with store.lock:  # one lock for both reads: a concurrent workspace update cannot split them
        for kind, filename in (("PAN", pan_name), ("OND", ond_name)):
            field, message, payload = _sourced_component(store, kind, filename)
            if payload is None:
                return {"status": "blocked", "stage": "components",
                        "issues": [{"field": field, "message": message}], "warnings": [],
                        "electrical_design": None, "capacity": None, "envelope": None,
                        "missing_fields": [], "needs_review": False, "provenance": []}
            selected[kind] = payload
    label = (f"{selected['PAN']['manufacturer']} {selected['PAN']['model']} / "
             f"{selected['OND']['manufacturer']} {selected['OND']['model']}")
    return resolve_lazy_attr(globals(), "prepare_sourced_design", "pvsyst_auto.workflows.sourced_design")(
        selected["PAN"]["electrical"], selected["OND"]["electrical"], manufacturer_model=label,
        sources={key: entry.model_dump(exclude_none=True) for key, entry in sources.items()},
        declarations=[entry.model_dump(exclude_none=True) for entry in declarations],
        design=design.model_dump(exclude_none=True) if design is not None else None)

@categorized_tool()
def pvsyst_run_sourced_house_task(spec: SourcedHouseTaskRequest, dry_run: StrictBool = True,
        confirm: StrictBool = False, resume: StrictBool = False, retry_simulation: StrictBool = False,
        accept_source_review: StrictBool = False) -> dict:
    """Bind cited datasheet inputs, prepare a source project (or reuse an existing source via
    prepare_mode='preserve_source_hardware'), and run the 3D house simulation pipeline."""
    from pvsyst_auto.workflows.house import is_preserve_request, run_sourced_house_task
    current = cli()
    store = variant_store()
    with store.lock:
        request = spec.model_dump(exclude_none=True, exclude={"sources", "declarations", "goals"})
        # Branch before the loose-component/global sourced binding: preserve reuses the existing
        # source hardware and never needs a single loose PAN/OND file or a fabricated envelope.
        if is_preserve_request(request):
            return run_sourced_house_task(store, store.components, current, request=request,
                dry_run=dry_run, confirm=confirm, resume=resume, retry_simulation=retry_simulation,
                accept_source_review=accept_source_review)
        goals = spec.goals.model_dump(exclude_none=True) if spec.goals is not None else {}
        if (spec.design.target_dc_kw is not None and "target_dc_kw" not in goals
                and not any(entry.field == "target_dc_kw" for entry in spec.declarations)):
            goals["target_dc_kw"] = spec.design.target_dc_kw
        binding = pvsyst_prepare_sourced_design(
            pan_name=spec.design.module.file_name or "", ond_name=spec.design.inverter.file_name or "",
            sources=spec.sources, declarations=spec.declarations, design=SourcedDesignGoals(**goals))
        return run_sourced_house_task(store, store.components, current, request=request, binding=binding,
            dry_run=dry_run, confirm=confirm, resume=resume, retry_simulation=retry_simulation,
            accept_source_review=accept_source_review)


_TOOLS_READY = True
_maybe_autoload_active_tools()

_COMPAT_EXPORTS = {
    **{
        k: "engineering"
        for k in (
            "EngineeringBriefRequest",
            "EngineeringChanges",
            "EngineeringRevisionRequest",
            "EngineeringScenario",
            "EngineeringBlock",
            "FeasibilityStudyRequest",
            "pvsyst_suggest_sizing",
            "pvsyst_prepare_block_project",
            "pvsyst_review_engineering_brief",
            "pvsyst_project_handoff",
            "pvsyst_run_engineering_task",
            "pvsyst_compare_engineering_scenarios",
            "pvsyst_evaluate_economics",
            "pvsyst_generate_report",
            "pvsyst_export_engineering_delivery",
            "pvsyst_run_feasibility_study",
            "pvsyst_compare_design_options",
        )
    },
    **{
        k: "weather"
        for k in (
            "pvsyst_inspect_weather_csv",
            "pvsyst_prepare_weather",
            "pvsyst_resolve_location",
            "pvsyst_acquire_weather",
            "pvsyst_review_weather",
            "pvsyst_build_monthly_weather",
            "pvsyst_create_site",
            "pvsyst_convert_meteo",
        )
    },
    **{
        k: "storage"
        for k in (
            "pvsyst_prepare_load_profile",
            "pvsyst_create_native_load_variant",
            "pvsyst_create_grid_storage_variant",
            "pvsyst_create_grid_storage_system",
            "pvsyst_plan_tou_storage_schedule",
        )
    },
    **{
        k: "results"
        for k in (
            "pvsyst_read_results",
            "pvsyst_read_rows",
            "pvsyst_read_batch_results",
            "pvsyst_diagnose_results",
        )
    },
    **{
        k: "schemas"
        for k in (
            "AgeingLossSpec",
            "BatteryPackDesign",
            "BifacialUpdates",
            "EconomicsScenarioInput",
            "EconomicsSensitivityConfig",
            "EconomicsTouPeriod",
            "FeasibilityBessSizingConfig",
            "FeasibilityInlineComponent",
            "FeasibilityReportConfig",
            "GridAvailabilityProfile",
            "GridStorageDesign",
            "GridStorageUpdates",
            "LossRequest",
            "NativeLoadRequest",
            "P50P90Spec",
            "ReportScenarioInput",
            "TrackingControls",
            "TransformersConfig",
        )
    },
    "DesignOptionsRequest": "schemas_design",
    **{
        k: "schemas_repower"
        for k in (
            "ACCablingUpdates",
            "AutoResizeSpec",
            "ComponentSwapSpec",
            "DCCablingUpdates",
            "RepowerEconomicsSpec",
            "SubarrayComponentOverride",
            "SubarraySizingOverride",
        )
    },
}


__all__ = sorted(
    {
        "BatchSweepRequest",
        "BessSizingParams",
        "BessVerifyConfig",
        "ConstantNativeLoad",
        "DailyNativeLoad",
        "EconomicsFinancialConfig",
        "EconomicsTariffConfig",
        "HouseTaskRequest",
        "SingleDesignRequest",
        "SourceDeclarationRequest",
        "SourceTextRequest",
        "SourcedDesignGoals",
        "SourcedHouseTaskRequest",
        "StrictNum",
        "pvsyst_build_sfi",
        "pvsyst_optimize_bess_sizing",
        "pvsyst_optimize_variant",
        "pvsyst_prepare_sourced_design",
        "pvsyst_run_batch_sweep",
        "pvsyst_run_house_task",
        "pvsyst_run_simulation",
        "pvsyst_run_sourced_house_task",
        "pvsyst_simulate_design",
    }
    | set(_COMPAT_EXPORTS)
)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_COMPAT_EXPORTS))


def __getattr__(name: str):
    if target := _COMPAT_EXPORTS.get(name):
        from importlib import import_module

        mod = import_module(f"pvsyst_auto.api.{target}")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

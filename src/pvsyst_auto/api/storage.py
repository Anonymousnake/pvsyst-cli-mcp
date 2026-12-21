"""Loads, AC-coupled grid storage, and hybrid BESS sizing MCP operations."""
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
    BatteryPackDesign,
    BessSizingParams,
    BessVerifyConfig,
    ConstantNativeLoad,
    DailyNativeLoad,
    EconomicsCalendarConfig,
    EconomicsFinancialConfig,
    EconomicsTariffConfig,
    GridAvailabilityProfile,
    GridStorageDesign,
    HourlyCsvBessLoad,
    StrictNum,
)

_LAZY_EXPORTS = {
    "prepare_load_profile": "pvsyst_auto.energy.profiles",
    "create_grid_storage_system": "pvsyst_auto.energy.system",
    "optimize_bess_sizing": "pvsyst_auto.workflows.bess_optimize",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@categorized_tool()
def pvsyst_prepare_load_profile(
    csv_name: StrictStr,
    year: StrictInt,
    output_name: StrictStr,
    utc_offset_hours: StrictInt,
    time_basis: Literal["local_standard_interval_start"],
    date_format: Literal["iso", "pvsyst_dot", "pvsyst_slash"] = "iso",
    date_column: StrictStr = "Date",
    load_column: StrictStr = "P Load",
    dry_run: StrictBool = True,
) -> dict:
    """Validate a complete 8760/8784-hour load CSV in workspace/UserData and emit a
    normalized kW CSV in UserHourlyParams plus a provenance manifest in Results."""
    return resolve_lazy_attr(globals(), "prepare_load_profile", "pvsyst_auto.energy.profiles")(
        cli(),
        csv_name=csv_name,
        year=year,
        output_name=output_name,
        utc_offset_hours=utc_offset_hours,
        time_basis=time_basis,
        date_format=date_format,
        date_column=date_column,
        load_column=load_column,
        dry_run=dry_run,
    )


@categorized_tool()
def pvsyst_create_grid_storage_system(
    project: StrictStr,
    source_variant: StrictStr,
    new_variant: StrictStr,
    battery: BatteryPackDesign,
    storage: GridStorageDesign,
    load_manifest_name: StrictStr | None = None,
    dry_run: StrictBool = True,
    availability: GridAvailabilityProfile | None = None,
    allow_grid_export: StrictBool | None = None,
) -> dict:
    """Use to configure centralized AC-coupled battery storage (SelfConsumption, WeakGrid, PeakShaving, or PowerShift) on a PV-only variant (use pvsyst_optimize_bess_sizing for automated sizing sweeps).
    Selects workspace or builtin battery pack hardware, SOC/power/efficiency parameters, optional 48-slot schedules or grid limit, and optional hourly load."""
    return resolve_lazy_attr(globals(), "create_grid_storage_system", "pvsyst_auto.energy.system")(
        variant_store(),
        project=project,
        source_variant=source_variant,
        new_variant=new_variant,
        battery=battery.model_dump(exclude_none=True),
        storage=storage.model_dump(exclude_none=True),
        load_manifest_name=load_manifest_name,
        dry_run=dry_run,
        availability=availability.model_dump(exclude_none=True) if availability else None,
        allow_grid_export=allow_grid_export,
    )


@categorized_tool()
def pvsyst_optimize_bess_sizing(
    baseline_csv: StrictStr | None = None,
    installed_dc_kw: StrictNum | None = None,
    bess_kwh_values: Annotated[list[StrictNum], Field(min_length=1, max_length=20)] | None = None,
    pcs_kw_values: Annotated[list[StrictNum], Field(min_length=1, max_length=15)] | None = None,
    tariff: EconomicsTariffConfig | None = None,
    financial: EconomicsFinancialConfig | None = None,
    calendar: EconomicsCalendarConfig | None = None,
    strategies: list[Literal["self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving", "spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"]] | None = None,
    load_profile: ConstantNativeLoad | DailyNativeLoad | HourlyCsvBessLoad | None = None,
    bess_params: BessSizingParams | None = None,
    pcs_capex_per_kw: StrictNum = 0.0,
    rank_by: Literal["npv", "irr", "lcoe", "simple_payback_years", "discounted_payback_years"] = "npv",
    verify_top_k: Annotated[StrictInt, Field(ge=0, le=5)] = 0,
    verify_config: BessVerifyConfig | None = None,
    catalog_bess: dict[StrictStr, Any] | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
    verbose: StrictBool = False,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
    ctx: Context | None = None,
) -> dict:
    """Use to optimize hybrid PV+BESS battery energy (kWh), PCS power (kW), and dispatch strategy economics (use pvsyst_run_batch_sweep for general PV physical sweeps).
    Stage 1 runs a Rust-accelerated grid sweep with Pareto frontier and heatmap; optional Stage 2 (verify_top_k 1..5 with dry_run=false and confirm=true) checks native results. Use recommendation.selected and scope for decisions. best is screening only. Pass background=true for long sweeps/native verification, then poll with job_id only."""
    if job_id is not None:
        if any(x is not None for x in (baseline_csv, installed_dc_kw, bess_kwh_values, pcs_kw_values, tariff, financial, calendar, strategies, load_profile, bess_params, verify_config, catalog_bess)) or background or confirm or verbose or verify_top_k != 0 or not dry_run or pcs_capex_per_kw != 0.0 or rank_by != "npv":
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background BESS sizing job")
        from pvsyst_auto.workflows._study_jobs import poll_bess_job
        return poll_bess_job(cli().workspace, job_id=job_id)
    missing = [name for name, val in (
        ("baseline_csv", baseline_csv), ("installed_dc_kw", installed_dc_kw),
        ("bess_kwh_values", bess_kwh_values), ("pcs_kw_values", pcs_kw_values),
        ("financial", financial),
    ) if val is None]
    if tariff is None and calendar is None:
        missing.append("tariff")
    if missing:
        raise ValueError("Provide required BESS sizing parameter(s) or job_id to poll: " + ", ".join(missing))
    from pvsyst_auto.workflows.progress import make_progress
    prog = make_progress(ctx)
    current = cli()
    store = variant_store()
    call_kwargs = dict(
        workspace=current.workspace,
        cli=current,
        store=store,
        baseline_csv=baseline_csv,
        installed_dc_kw=installed_dc_kw,
        bess_kwh_values=bess_kwh_values,
        pcs_kw_values=pcs_kw_values,
        tariff=tariff.model_dump(exclude_none=True) if tariff is not None else None,
        financial=financial.model_dump(exclude_none=True),
        calendar=calendar.model_dump(exclude_none=True) if calendar is not None else None,
        strategies=strategies,
        load_profile=load_profile.model_dump(exclude_none=True) if load_profile is not None else None,
        bess_params=bess_params.model_dump(exclude_none=True) if bess_params is not None else None,
        pcs_capex_per_kw=pcs_capex_per_kw,
        rank_by=rank_by,
        verify_top_k=verify_top_k,
        verify_config=verify_config.model_dump(exclude_none=True) if verify_config is not None else None,
        catalog_bess=dict(catalog_bess) if catalog_bess is not None else None,
        dry_run=dry_run,
        confirm=confirm,
        verbose=verbose,
    )
    if background:
        if verify_top_k > 0 and (dry_run or not confirm):
            raise ValueError("background=true with verify_top_k > 0 requires dry_run=false and confirm=true")
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._study_jobs import submit_bess_job
        opt_fn = resolve_lazy_attr(globals(), "optimize_bess_sizing", "pvsyst_auto.workflows.bess_optimize")
        req_payload = {k: v for k, v in call_kwargs.items() if k not in ("workspace", "cli", "store")}
        return submit_bess_job(
            workspace=current.workspace,
            request_payload=req_payload,
            runtime=current_runtime.get(),
            runner=lambda: opt_fn(**call_kwargs),
        )
    prog.report(0, 2, f"Running BESS sizing sweep on {baseline_csv} (verify_top_k={verify_top_k})")
    res = resolve_lazy_attr(globals(), "optimize_bess_sizing", "pvsyst_auto.workflows.bess_optimize")(**call_kwargs)
    prog.report(2, 2, f"BESS sizing finished ({res.get('evaluated_count', 0)} candidates evaluated)")
    return res

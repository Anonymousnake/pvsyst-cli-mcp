"""Loads and AC-coupled grid storage MCP operations."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    _maybe_autoload_active_tools,
    categorized_tool,
    cli,
    resolve_lazy_attr,
    variant_store,
)
from pvsyst_auto.api.schemas import (
    BatteryPackDesign,
    EconomicsTouPeriod,
    GridAvailabilityProfile,
    GridStorageDesign,
    GridStorageUpdates,
    NativeLoadRequest,
    StrictNum,
)

_LAZY_EXPORTS = {
    "prepare_load_profile": "pvsyst_auto.energy.profiles",
    "create_grid_storage_variant": "pvsyst_auto.energy.storage",
    "plan_tou_storage_schedule": "pvsyst_auto.energy.storage",
    "create_grid_storage_system": "pvsyst_auto.energy.system",
    "create_native_load_variant": "pvsyst_auto.native.load",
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
def pvsyst_create_native_load_variant(
    project: StrictStr,
    source_variant: StrictStr,
    new_variant: StrictStr,
    load: NativeLoadRequest,
    dry_run: StrictBool = True,
    variant_name: StrictStr | None = None,
    add_utf8_bom: StrictBool = False,
) -> dict:
    """Create a PV-only self-consumption variant with constant, monthly, daily, household, probability, or hourly manifest load (use pvsyst_create_grid_storage_system to add AC battery storage)."""
    return resolve_lazy_attr(globals(), "create_native_load_variant", "pvsyst_auto.native.load")(
        variant_store(),
        project=project,
        source_variant=source_variant,
        new_variant=new_variant,
        load=load.model_dump(),
        dry_run=dry_run,
        variant_name=variant_name,
        add_utf8_bom=add_utf8_bom,
    )


@categorized_tool()
def pvsyst_create_grid_storage_variant(
    project: StrictStr,
    source_variant: StrictStr,
    new_variant: StrictStr,
    updates: GridStorageUpdates,
    dry_run: StrictBool = True,
    availability: GridAvailabilityProfile | None = None,
    allow_grid_export: StrictBool | None = None,
) -> dict:
    """Modify SOC thresholds, AC charge/discharge limits, or schedules on a variant that already has pvGridStorage (use pvsyst_create_grid_storage_system on PV-only variants)."""
    return resolve_lazy_attr(globals(), "create_grid_storage_variant", "pvsyst_auto.energy.storage")(
        variant_store(),
        project=project,
        source_variant=source_variant,
        new_variant=new_variant,
        updates=updates.model_dump(exclude_none=True),
        dry_run=dry_run,
        availability=availability.model_dump(exclude_none=True) if availability else None,
        allow_grid_export=allow_grid_export,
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
        battery=battery.model_dump(),
        storage=storage.model_dump(exclude_none=True),
        load_manifest_name=load_manifest_name,
        dry_run=dry_run,
        availability=availability.model_dump(exclude_none=True) if availability else None,
        allow_grid_export=allow_grid_export,
    )


@categorized_tool()
def pvsyst_plan_tou_storage_schedule(
    tou_schedule: Annotated[list[EconomicsTouPeriod], Field(min_length=1, max_length=48)],
    charge_power_kw: StrictNum,
    discharge_power_kw: StrictNum | None = None,
    usable_energy_kwh: StrictNum | None = None,
    cycles_per_day: Annotated[StrictInt, Field(ge=1, le=2)] = 2,
    round_trip_efficiency: StrictNum = 0.88,
    min_spread: StrictNum = 0.05,
    month: Annotated[StrictInt, Field(ge=1, le=12)] = 7,
    day_type: Literal["all", "weekday", "weekend"] = "weekday",
    charging_strategy: Literal["spec_charg_power", "pv_prod_fraction"] = "spec_charg_power",
    default_import_rate: StrictNum = 0.0,
    default_export_rate: StrictNum = 0.0,
) -> dict:
    """Deterministically convert a time-of-use (TOU) tariff schedule into PVsyst PowerShift 48-slot
    half-hourly charge/discharge schedules (1 or 2 cycles/day) and a drop-in storage_updates dict."""
    return resolve_lazy_attr(globals(), "plan_tou_storage_schedule", "pvsyst_auto.energy.storage")(
        tou_schedule=[p.model_dump(exclude_none=True) for p in tou_schedule],
        charge_power_kw=charge_power_kw,
        discharge_power_kw=discharge_power_kw,
        usable_energy_kwh=usable_energy_kwh,
        cycles_per_day=cycles_per_day,
        round_trip_efficiency=round_trip_efficiency,
        min_spread=min_spread,
        month=month,
        day_type=day_type,
        charging_strategy=charging_strategy,
        default_import_rate=default_import_rate,
        default_export_rate=default_export_rate,
    )


_TOOLS_READY = True
_maybe_autoload_active_tools()

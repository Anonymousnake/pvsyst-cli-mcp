"""Weather MCP operations: location geocoding, remote download, CSV prep, and SIT/MET creation."""
from __future__ import annotations

from typing import Literal

from pydantic import StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    _maybe_autoload_active_tools,
    categorized_tool,
    cli,
    resolve_lazy_attr,
    workspace_path,
)
from mcp.server.mcpserver.exceptions import ToolError
from pvsyst_auto.api.schemas import StrictNum
from pvsyst_auto.native.cli import build_monthly_weather_csv

_LAZY_EXPORTS = {
    "download_weather": "pvsyst_auto.weather.acquisition",
    "search_locations": "pvsyst_auto.weather.acquisition",
    "inspect_weather_csv": "pvsyst_auto.weather.preparation",
    "prepare_weather": "pvsyst_auto.weather.preparation",
    "review_weather": "pvsyst_auto.weather.review",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@categorized_tool()
def pvsyst_inspect_weather_csv(
    csv_name: str,
    expected_year: StrictInt | None = None,
    step_minutes: StrictInt | None = None,
) -> dict:
    """Validate a PVsyst standard hourly or sub-hourly (5/10/15/30/60 min) weather CSV in
    workspace/Meteo (headers, explicit units, full-year calendar including leap day, and monthly summaries)."""
    try:
        return resolve_lazy_attr(globals(), "inspect_weather_csv", "pvsyst_auto.weather.preparation")(
            workspace_path("Meteo", csv_name, ".csv"),
            expected_year,
            step_minutes=step_minutes,
        )
    except (ValueError, OSError) as exc:
        raise ToolError(str(exc)) from None


@categorized_tool()
def pvsyst_prepare_weather(
    csv_name: StrictStr = "",
    year: StrictInt | None = None,
    sit_name: StrictStr = "",
    met_name: StrictStr = "",
    country_code: StrictStr = "",
    time_basis: StrictStr = "",
    step_minutes: StrictInt | None = None,
    dry_run: StrictBool = True,
) -> dict:
    """Use when you already have a local hourly or sub-hourly CSV in workspace/Meteo to convert into SIT/MET (use pvsyst_acquire_weather for remote Open-Meteo/PVGIS/NASA downloads).
    Convert a validated full-year hourly or sub-hourly (5/10/15/30/60 min) weather CSV into
    new SIT and MET files and write a provenance manifest under workspace/Results."""
    return resolve_lazy_attr(globals(), "prepare_weather", "pvsyst_auto.weather.preparation")(
        cli(),
        csv_name=csv_name,
        year=year,
        sit_name=sit_name,
        met_name=met_name,
        country_code=country_code,
        time_basis=time_basis,
        step_minutes=step_minutes,
        dry_run=dry_run,
    )


@categorized_tool()
def pvsyst_resolve_location(query: StrictStr, country_code: StrictStr = "") -> dict:
    """Query Open-Meteo geocoding for a place name (2..100 chars) and return candidates
    with location_id, coordinates, ISO alpha-2 country code, and IANA timezone."""
    return resolve_lazy_attr(globals(), "search_locations", "pvsyst_auto.weather.acquisition")(query, country_code)


@categorized_tool()
def pvsyst_acquire_weather(
    csv_name: StrictStr = "",
    year: StrictInt | None = None,
    location_id: StrictInt | None = None,
    latitude: StrictNum | None = None,
    longitude: StrictNum | None = None,
    site_name: StrictStr = "",
    country_code: StrictStr = "",
    altitude: StrictNum | None = None,
    timezone_name: StrictStr = "",
    temperature_method: StrictStr = "endpoint_mean",
    provider: Literal["open_meteo_era5", "pvgis_tmy", "nasa_power"] = "open_meteo_era5",
    strict_dhi: StrictBool = False,
    prepare: StrictBool = False,
    sit_name: StrictStr = "",
    met_name: StrictStr = "",
    dry_run: StrictBool = True,
) -> dict:
    """Use to download remote ERA5/PVGIS/NASA weather (set prepare=true to emit SIT/MET in one step; use pvsyst_prepare_weather for pre-staged CSVs).
    Download a full-year hourly weather dataset from Open-Meteo ERA5, PVGIS v5.3 TMY, or
    NASA POWER aligned to local winter standard time, saving raw JSON, CSV, and manifest.
    By default, small twilight satellite inversion excess (0 < GHI < 30 W/m2 and DHI - GHI <= 15 W/m2)
    is clamped to DHI = GHI with a manifest warning; pass strict_dhi=true to reject instead."""
    current = cli()
    with current._lock:
        acquired = resolve_lazy_attr(globals(), "download_weather", "pvsyst_auto.weather.acquisition")(
            current.workspace,
            csv_name=csv_name,
            year=year,
            location_id=location_id,
            latitude=latitude,
            longitude=longitude,
            site_name=site_name,
            country_code=country_code,
            altitude=altitude,
            timezone_name=timezone_name,
            temperature_method=temperature_method,
            provider=provider,
            strict_dhi=strict_dhi,
            dry_run=dry_run,
        )
    if prepare:
        stem = (csv_name[:-4] if csv_name.lower().endswith(".csv") else csv_name) or "AcquiredWeather"
        target_sit = sit_name or f"{stem}.SIT"
        target_met = met_name or f"{stem}.MET"
        effective_country = country_code or ((acquired.get("location") or {}).get("country_code") or "")
        effective_year = acquired.get("year")
        if dry_run:
            acquired["preparation_plan"] = {
                "sit_name": target_sit,
                "met_name": target_met,
                "year": effective_year,
                "country_code": effective_country,
                "time_basis": "local_standard_interval_start",
            }
        elif acquired.get("status") == "prepared":
            acquired["preparation"] = resolve_lazy_attr(globals(), "prepare_weather", "pvsyst_auto.weather.preparation")(
                current,
                csv_name=csv_name,
                year=effective_year,
                sit_name=target_sit,
                met_name=target_met,
                country_code=effective_country,
                time_basis="local_standard_interval_start",
                dry_run=False,
            )
            if acquired["preparation"]["status"] != "prepared":
                acquired.update(status=acquired["preparation"]["status"], stage="preparation")
    return acquired


@categorized_tool()
def pvsyst_review_weather(
    csv_name: StrictStr,
    native_csv_name: StrictStr,
    year: StrictInt,
    acquisition_manifest_name: StrictStr = "",
    weather_manifest_name: StrictStr = "",
) -> dict:
    """Compare a prepared hourly weather CSV in Meteo against exported simulation hourly
    values in Results and inspect the associated SIT/MET header metadata."""
    return resolve_lazy_attr(globals(), "review_weather", "pvsyst_auto.weather.review")(
        cli().workspace,
        csv_name=csv_name,
        native_csv_name=native_csv_name,
        year=year,
        acquisition_manifest_name=acquisition_manifest_name,
        weather_manifest_name=weather_manifest_name,
    )


@categorized_tool()
def pvsyst_build_monthly_weather(
    filename: str,
    global_h: list[StrictNum],
    temperature: list[StrictNum],
    diffuse_h: list[StrictNum] | None = None,
    wind_velocity: list[StrictNum] | None = None,
) -> dict:
    """Create the 14-row monthly weather CSV for create-site in workspace/Meteo."""
    with cli()._lock:
        target = workspace_path("Meteo", filename, ".csv")
        build_monthly_weather_csv(target, global_h, temperature, diffuse_h, wind_velocity)
    return {"weather_csv": str(target)}


@categorized_tool()
def pvsyst_create_site(
    site_name: str,
    latitude: StrictNum,
    longitude: StrictNum,
    weather_csv_name: str,
    sit_name: str,
    altitude: StrictNum | None = None,
    timezone: StrictNum | None = None,
    country_code: str = "",
    region: Literal[
        "", "africa", "antarctica", "asia", "australia",
        "europe", "north_america", "pacific", "south_america",
    ] = "",
    source: str = "",
    albedo: StrictNum | None = None,
    log_level: StrictInt | None = None,
) -> dict:
    """Use CLI create-site to create a NEW SIT in workspace/Sites (8.1+).
    Stage or generate monthly weather CSV in workspace/Meteo. Allowed region values:
    africa, antarctica, asia, australia, europe, north_america, pacific, south_america (lowercase).
    If altitude, timezone or country are omitted, the CLI may query an external service."""
    weather = workspace_path("Meteo", weather_csv_name, ".csv")
    target = workspace_path("Sites", sit_name, ".sit")
    output = cli().create_site(
        site_name, latitude, longitude, weather, target,
        altitude=altitude, timezone=timezone, country_code=country_code,
        region=region, source=source, albedo=albedo, log_level=log_level,
    )
    return {"site": str(output)}


@categorized_tool()
def pvsyst_convert_meteo(
    csv_name: str,
    mef_name: str,
    sit_name: str,
    met_name: str,
    timeshift: StrictInt = 0,
    log_level: StrictInt | None = None,
) -> dict:
    """Convert a staged CSV + MEF in Meteo and SIT in Sites to a NEW MET."""
    source = workspace_path("Meteo", csv_name, ".csv")
    mef = workspace_path("Meteo", mef_name, ".mef")
    sit = workspace_path("Sites", sit_name, ".sit")
    target = workspace_path("Meteo", met_name, ".met")
    return {"met": str(cli().convert_meteo(source, mef, sit, target, timeshift, log_level=log_level))}


_TOOLS_READY = True
_maybe_autoload_active_tools()

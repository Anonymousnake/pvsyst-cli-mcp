"""Weather MCP operations: location geocoding, remote download, and CSV-to-SIT/MET prep."""
from __future__ import annotations

from pathlib import PureWindowsPath
from typing import Literal

from pydantic import StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    categorized_tool,
    cli,
    resolve_lazy_attr,
)
from pvsyst_auto.api.schemas import StrictNum
from pvsyst_auto.contracts.weather import MonthlyGhiTarget, WeatherSourceFormat

_LAZY_EXPORTS = {
    "download_weather": "pvsyst_auto.weather.acquisition",
    "search_locations": "pvsyst_auto.weather.acquisition",
    "prepare_weather": "pvsyst_auto.weather.preparation",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
    source_format: WeatherSourceFormat | None = None,
    monthly_ghi_target: MonthlyGhiTarget | None = None,
) -> dict:
    """Use when you already have a local hourly or sub-hourly CSV in workspace/Meteo to convert into SIT/MET (use pvsyst_acquire_weather for remote Open-Meteo/PVGIS/NASA downloads).
    Convert a validated full-year hourly or sub-hourly (5/10/15/30/60 min) weather CSV into
    new SIT and MET files and write a provenance manifest under workspace/Results.
    For station CSVs, supply source_format with the station dictionary, units, fixed offsets and interval label.
    Optional monthly_ghi_target scales hourly GHI and DHI proportionally per calendar month to match 12 measured target kWh/m2 totals while keeping source files immutable.
    An optional feb29_csv_name supplies only missing local leap-day rows in the same station format."""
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
        **({"source_format": source_format} if source_format is not None else {}),
        **({"monthly_ghi_target": monthly_ghi_target} if monthly_ghi_target is not None else {}),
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
    """Use to download remote ERA5/PVGIS/NASA weather (set prepare=true to emit SIT/MET in one step).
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
            manifest_name = PureWindowsPath(target_met).stem + "_weather.json"
            acquired["weather_manifest_name"] = manifest_name
            acquired["preparation_plan"] = {
                "weather_manifest_name": manifest_name,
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
            manifest = (acquired["preparation"].get("artifacts") or {}).get("manifest")
            if manifest and acquired["preparation"]["status"] in ("prepared", "needs_review"):
                name = PureWindowsPath(manifest).name
                acquired["weather_manifest_name"] = name
                if isinstance(acquired.get("artifacts"), dict):
                    acquired["artifacts"]["weather_manifest"] = name
    return acquired

"""Weather MCP operations: location geocoding, remote download, and CSV-to-SIT/MET prep."""
from __future__ import annotations

from math import isfinite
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
    wind_column: dict[StrictStr, StrictStr] | None = None,
    monthly_ghi_target: MonthlyGhiTarget | None = None,
) -> dict:
    """Use when you already have a local hourly or sub-hourly CSV in workspace/Meteo to convert into SIT/MET (use pvsyst_acquire_weather for remote Open-Meteo/PVGIS/NASA downloads).
    Convert a validated full-year hourly or sub-hourly (5/10/15/30/60 min) weather CSV into
    new SIT and MET files (country_code: ISO alpha-2 e.g. US, IN, AU) and write a provenance manifest under workspace/Results.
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
        **({"wind_column": wind_column} if wind_column is not None else {}),
        **({"monthly_ghi_target": monthly_ghi_target} if monthly_ghi_target is not None else {}),
    )


@categorized_tool()
def pvsyst_resolve_location(query: StrictStr, country_code: StrictStr = "") -> dict:
    """Query Open-Meteo geocoding for a place name (2..100 chars) and return candidates
    with location_id, coordinates, ISO alpha-2 country code, and IANA timezone."""
    return resolve_lazy_attr(globals(), "search_locations", "pvsyst_auto.weather.acquisition")(query, country_code)


def _compact_preparation(prepared: dict) -> dict:
    """Summarize bulky evidence in the reply, not in the persisted preparation manifest."""
    result = dict(prepared)
    for key in ("inspection", "verification"):
        if not isinstance(prepared.get(key), dict):
            continue
        report = result[key] = dict(prepared[key])
        for table in ("months", "monthly"):
            rows = report.get(table)
            if not isinstance(rows, list):
                continue
            del report[table]
            report["monthly_row_count"] = len(rows)
            if key == "inspection" and table == "months" and report.get("valid") is True and len(rows) == 12:
                # These are integrated monthly irradiation totals, not monthly means.
                for variable in ("GHI", "DHI"):
                    totals = [
                        entry.get("observed_kwh_m2")
                        if isinstance(row, dict) and isinstance((entry := row.get(variable)), dict)
                        else None
                        for row in rows
                    ]
                    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in totals):
                        total = sum(totals)
                        if isfinite(total):
                            report.setdefault("annual_" + variable.lower() + "_kwh_m2", total)
                tamb_pairs = [
                    (entry.get("finite_samples"), entry.get("observed_mean_degC"))
                    for row in rows
                    if isinstance(row, dict) and isinstance((entry := row.get("Tamb")), dict)
                ]
                if len(tamb_pairs) == 12 and all(
                    isinstance(n, int) and not isinstance(n, bool) and n > 0
                    and isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)
                    for n, v in tamb_pairs
                ):
                    weighted_mean = sum(n * v for n, v in tamb_pairs) / sum(n for n, _ in tamb_pairs)
                    if isfinite(weighted_mean):
                        report.setdefault("annual_mean_tamb_c", round(weighted_mean, 3) + 0.0)
            result["details_omitted"] = True
    met = prepared.get("met_declarations")
    if isinstance(met, dict) and any(section in met for section in ("root", "site")):
        summary = result["met_declarations"] = dict(met)
        count = 0
        for section in ("root", "site"):
            for values in summary.pop(section, {}).values():
                count += len(values)
        summary["met_declaration_count"] = count
        result["details_omitted"] = True
    elif isinstance(met, list):
        result.pop("met_declarations")
        result.update(met_declaration_count=len(met), details_omitted=True)
    for key in ("site_creation", "conversion"):
        if isinstance(prepared.get(key), dict):
            command = result[key] = dict(prepared[key])
            for field in ("diagnostics", "stdout", "stderr"):
                if isinstance(command.get(field), str):
                    command[field + "_line_count"] = len(command.pop(field).splitlines())
                    result["details_omitted"] = True
    return result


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
    verbose: StrictBool = False,
) -> dict:
    """Download full-year hourly Open-Meteo ERA5, PVGIS v5.3 TMY or NASA POWER weather in local
    standard time (raw JSON, CSV, manifest; country_code: ISO alpha-2 e.g. US, IN, AU). Set
    prepare=true for SIT/MET; verbose=true for full evidence. Twilight excess (0<GHI<30, DHI-GHI<=15
    W/m2) clamps to GHI with a warning; strict_dhi=true rejects it."""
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
            if not verbose:
                acquired["preparation"] = _compact_preparation(acquired["preparation"])
    return acquired

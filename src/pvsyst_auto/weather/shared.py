"""Prepare a single weather reference for all comparisons or project shards."""
from pathlib import Path
from typing import Any
from pydantic import ValidationError
from pvsyst_auto.contracts.weather import MonthlyGhiTarget
from pvsyst_auto.weather._station_request import station_format
from pvsyst_auto.weather.acquisition import download_weather
from pvsyst_auto.weather.preparation import prepare_weather

REMOTE_WEATHER_MODES = ("open_meteo", "pvgis_tmy", "nasa_power")

def monthly_target_kwargs(weather: dict[str, Any]) -> dict[str, Any]:
    """Validate before any acquisition or reuse; omit unset kwargs for older callers."""
    value = weather.get("monthly_ghi_target")
    if value is None:
        return {}
    if weather.get("mode") not in ("csv", *REMOTE_WEATHER_MODES):
        raise ValueError("weather.monthly_ghi_target only applies to csv, open_meteo, pvgis_tmy "
                         "or nasa_power; it cannot rewrite an already-bound .MET or synthetic weather")
    try:
        target = MonthlyGhiTarget.model_validate(value)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        field = ".".join(map(str, error["loc"]))
        raise ValueError(f"weather.monthly_ghi_target{'.' + field if field else ''}: {error['msg']}") from exc
    if not target.source.strip():
        raise ValueError("weather.monthly_ghi_target.source cannot be blank")
    return {"monthly_ghi_target": target.model_dump(exclude_unset=True)}


def prepare_shared_weather(
    cli, *, acquire=download_weather, prepare=prepare_weather, project_prefix: str, year: int, weather: dict[str, Any], allow_window_creation: bool | None = None
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Prepare weather once for all surviving candidates and return existing weather reference."""
    prepare_options = monthly_target_kwargs(weather)
    mapping = station_format(weather)
    if mapping is not None:
        prepare_options.update(source_format=mapping, step_minutes=60)
    mode = weather["mode"]
    if mode in ("existing", "synthetic_from_site"):
        return dict(weather), [], {"mode": mode, "reused": True}
    warnings: list[str] = []
    sit_name = weather.get("sit_name") or f"{project_prefix}_shared.SIT"
    met_name = weather.get("met_name") or f"{project_prefix}_shared.MET"
    country_code = weather.get("country_code") or ""
    artifacts: dict[str, Any] = {"sit_name": sit_name, "met_name": met_name}
    if mode in REMOTE_WEATHER_MODES:
        suffix = "openmeteo" if mode == "open_meteo" else mode
        csv_name = weather.get("csv_name") or f"{project_prefix}_{suffix}.csv"
        dl_kwargs: dict[str, Any] = dict(
            csv_name=csv_name, year=year, location_id=weather.get("location_id"),
            latitude=weather.get("latitude"), longitude=weather.get("longitude"),
            site_name=weather.get("site_label") or "", altitude=weather.get("altitude"),
            country_code=country_code, timezone_name=weather.get("timezone_name") or "",
            temperature_method=weather.get("temperature_method") or "endpoint_mean",
            strict_dhi=bool(weather.get("strict_dhi", False)), dry_run=False,
        )
        if mode != "open_meteo":
            dl_kwargs["provider"] = {"nasa_power": "nasa_power", "pvgis": "pvgis", "nrel_psm": "nrel_psm"}.get(mode, mode)
        dl = acquire(cli.workspace, **dl_kwargs)
        if dl.get("status") not in ("downloaded", "prepared", "ready", "needs_review"):
            raise ValueError("Shared weather acquisition failed: " + str(dl.get("issues")))
        csv_name = (dl.get("created_files", {}).get("csv") or {}).get("name") or csv_name
        acq_place = dl.get("location") or dl.get("site") or {}
        if not country_code and isinstance(acq_place, dict) and acq_place.get("country_code"):
            country_code = str(acq_place["country_code"])
        artifacts["download"] = dl.get("artifacts")
        warnings.extend(dl.get("warnings") or ())
    else:
        csv_name = weather["csv_name"]
    prep = prepare(
        cli, csv_name=csv_name, year=year, sit_name=sit_name, met_name=met_name,
        country_code=country_code,
        time_basis=weather.get("time_basis") or "local_standard_interval_start",
        dry_run=False, allow_window_creation=allow_window_creation, **prepare_options,
    )
    if prep.get("status") not in ("prepared", "created", "ready", "needs_review"):
        raise ValueError("Shared weather preparation failed: " + str(prep.get("issues")))
    warnings.extend(prep.get("warnings") or ())
    artifacts["prepare"] = prep.get("artifacts")
    if prep.get("monthly_ghi_calibration") is not None:
        artifacts["monthly_ghi_calibration"] = prep["monthly_ghi_calibration"]
    manifest_path = (prep.get("artifacts") or {}).get("manifest")
    existing_ref: dict[str, Any] = {"mode": "existing", "sit_name": sit_name, "met_name": met_name}
    if manifest_path:
        existing_ref["weather_manifest_name"] = Path(str(manifest_path)).name
    if weather.get("fetch_horizon") is not None:
        existing_ref["fetch_horizon"] = bool(weather["fetch_horizon"])
    return existing_ref, warnings, artifacts

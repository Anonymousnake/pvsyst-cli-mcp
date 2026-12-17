"""Resolve only the site, weather and source evidence used by a native simulation."""
import json
from pathlib import Path

from pvsyst_auto.project.paths import project_path, workspace_file
from pvsyst_auto.results import fingerprint
from pvsyst_auto.weather._met_calendar import has_explicit_year, validate_direct_run_met_dates
from pvsyst_auto.weather.preparation import load_weather_manifest
from pvsyst_auto.weather._native_validation import native_load_blockers


def reject_known_bad_met(workspace, met_name):
    """Match the standard preparation record to the actual MET before applying a known load rejection."""
    name = f"{Path(met_name).stem}_weather.json"
    if len(name) > 255:
        return
    manifest = workspace_file(workspace, "Results", name, ".json")
    if not manifest.is_file() or manifest.stat().st_size > 256 * 1024:
        return
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError):
        return  # An unrelated, unreadable JSON file establishes no binding.
    created = data.get("created_files") if isinstance(data, dict) else None
    item = created.get("met") if isinstance(created, dict) else None
    if not isinstance(item, dict) or str(item.get("name")).casefold() != met_name.casefold():
        return
    conversion = data.get("conversion")
    if not isinstance(conversion, dict):
        return
    warnings = conversion.get("warnings")
    if not isinstance(warnings, list) or not isinstance(conversion.get("diagnostics"), str):
        return
    blockers = native_load_blockers({"warnings": [w for w in warnings if isinstance(w, str)],
                                     "diagnostics": conversion["diagnostics"]})
    if blockers and item.get("sha256") == fingerprint(workspace_file(workspace, "Meteo", met_name, ".MET")):
        raise ValueError(f"{name} identifies a native MET load error for {met_name}: " + " ".join(blockers))


def check_run_weather(workspace, project, variant, met_name, *, start_date=None, end_date=None):
    """An explicit CLI override always takes precedence over the saved variant."""
    if not met_name:
        from pvsyst_auto.project.variants import VariantStore

        path = project_path(workspace, project, variant)
        data = VariantStore._read(path)
        try:
            lines = data.decode("utf-8-sig").splitlines()
            saved = VariantStore._embedded_reference(lines, "PVObject_MeteoSimul=pvMeteo", "End of PVObject pvMeteo")
            if not saved or not workspace_file(workspace, "Meteo", saved, ".MET").is_file():
                return
        except ValueError:
            # Native-only formats may not expose a readable, unique weather reference.
            return
        met_name = saved
    reject_known_bad_met(workspace, met_name)
    if has_explicit_year(start_date) or has_explicit_year(end_date):
        met_path = workspace_file(workspace, "Meteo", met_name, ".MET")
        validate_direct_run_met_dates(met_path, met_name, start_date=start_date, end_date=end_date)


def check_existing_weather(workspace, year, site_name, met_name, manifest, *, check_manifest):
    reject_known_bad_met(workspace, met_name)
    if manifest and check_manifest:
        # A fallback seed is a write. Validate existing evidence before the seed can be created.
        load_weather_manifest(workspace, manifest, year, site_name, met_name)


def collect_simulation_weather_assets(
    workspace: Path,
    *,
    site_name: str,
    met_name: str,
    year: int,
    synthetic_weather: bool,
    weather_manifest_name: str,
    assets: dict,
    result: dict,
    issue,
    inspect_calendar,
) -> tuple[dict | None, list]:
    """Resolve and fingerprint workspace SIT/MET inputs and optional weather manifest."""
    weather_targets = (
        (("site_name", "Sites", site_name, ".SIT"),)
        if synthetic_weather
        else (("site_name", "Sites", site_name, ".SIT"), ("met_name", "Meteo", met_name, ".MET"))
    )
    for field, folder, name, extension in weather_targets:
        try:
            path = workspace_file(workspace, folder, name, extension)
            if not path.is_file():
                raise FileNotFoundError(f"Required {folder} file is missing: {name}")
            assets[field] = {"path": str(path), "sha256": fingerprint(path)}
            if field == "met_name":
                if not weather_manifest_name:
                    reject_known_bad_met(workspace, name)
                calendar = inspect_calendar(path, year)
                result["meteo_calendar"] = calendar
                for message in calendar["issues"]:
                    issue(field, message)
                result["warnings"].extend(calendar["warnings"])
        except (ValueError, OSError) as exc:
            issue(field, exc)
    weather_report = None
    weather_warnings: list = []
    if weather_manifest_name:
        try:
            weather_assets, weather_report, weather_warnings = load_weather_manifest(
                workspace, weather_manifest_name, year, site_name, met_name)
            assets.update(weather_assets)
            if station := weather_report.get("station_source"):
                result["weather_provenance"] = {"station_format": station["format"], "quality_counts": station["quality_counts"],
                                                "quality_mask_used_to_remove_intervals": False}
            result["warnings"].extend(weather_warnings)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            issue("weather_manifest_name", exc)
    return weather_report, weather_warnings


def native_cli_weather_inputs(assets: dict, *, synthetic_weather: bool, weather_report: object) -> dict:
    """Build native CLI site/meteo kwargs matching the prepared simulation assets."""
    if synthetic_weather:
        return {"site": Path(assets["site_name"]["path"]), "synthetic_weather": True}
    if weather_report is not None:
        return {"site": Path(assets["site_name"]["path"]), "met": Path(assets["met_name"]["path"])}
    return {}

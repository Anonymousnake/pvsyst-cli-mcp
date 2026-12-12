"""Check project and seed output names for conflicts before any write."""
from pathlib import Path

from pvsyst_auto.project.paths import project_entries, project_name, workspace_file

REMOTE_WEATHER_MODES = ("open_meteo", "pvgis_tmy", "nasa_power")
_RAW_SUFFIX_FOR_MODE = {"open_meteo": "_openmeteo_raw.json", "pvgis_tmy": "_pvgis_tmy_raw.json", "nasa_power": "_nasapower_raw.json"}


def _output_targets(cli, store, spec, weather, sit_name, met_name, csv_name, *, prepare_only=False):
    """Every name the flow could create, checked before the first write of any phase."""
    issues, targets = [], {}
    new_project, year = spec["new_project"], spec["year"]
    stem = Path(new_project).stem
    try:
        if any(store._belongs_to_project(path, new_project) for path in project_entries(store._root())):
            issues.append({"field": "new_project", "message": "Working project files already exist; choose a new project filename"})
    except (ValueError, OSError, AttributeError) as exc: issues.append({"field": "new_project", "message": str(exc)})
    try:
        if prepare_only: targets["project_manifest"] = workspace_file(cli.workspace, "Results", f"{stem}_prepare_{year}.json", ".json")
        else:
            prefix = f"{stem}_annual_{year}"
            targets.update({"annual_csv": workspace_file(cli.workspace, "Results", prefix + ".csv", ".csv"),
                "annual_pdf": workspace_file(cli.workspace, "Results", prefix + ".pdf", ".pdf"),
                "annual_manifest": workspace_file(cli.workspace, "Results", prefix + ".json", ".json"),
                "annual_sfi": workspace_file(cli.workspace, "Models", prefix + ".SFI", ".SFI")})
        if weather["mode"] in ("csv", *REMOTE_WEATHER_MODES):
            met_stem = Path(met_name).stem
            targets.update({"sit": workspace_file(cli.workspace, "Sites", sit_name, ".SIT"),
                "met": workspace_file(cli.workspace, "Meteo", met_name, ".MET"),
                "weather_import_csv": workspace_file(cli.workspace, "Meteo", f"{met_stem}_import.csv", ".csv"),
                "weather_monthly_csv": workspace_file(cli.workspace, "Meteo", f"{met_stem}_monthly.csv", ".csv"),
                "weather_mef": workspace_file(cli.workspace, "Meteo", f"{met_stem}.MEF", ".MEF"),
                "weather_manifest": workspace_file(cli.workspace, "Results", f"{met_stem}_weather.json", ".json")})
        if weather["mode"] in REMOTE_WEATHER_MODES:
            csv_stem = Path(csv_name).stem
            targets.update({"source_csv": workspace_file(cli.workspace, "Meteo", csv_name, ".csv"),
                "provider_raw": workspace_file(cli.workspace, "Meteo", f"{csv_stem}{_RAW_SUFFIX_FOR_MODE[weather['mode']]}", ".json"),
                "acquisition_manifest": workspace_file(cli.workspace, "Results", f"{csv_stem}_acquisition.json", ".json")})
    except (ValueError, OSError) as exc:
        issues.append({"field": "outputs", "message": str(exc)})
        return issues, {}
    seen = {}
    for label, path in targets.items():
        key = str(path).casefold()
        if key in seen:
            issues.append({"field": label, "message": f"Two planned outputs resolve to the same file: {path.name} (also planned as {seen[key]}); choose distinct names"})
        else: seen[key] = label
        if path.exists(): issues.append({"field": label, "message": "Destination already exists: " + path.name})
    return issues, targets


def _seed_conflicts(cli, store, seed_project, targets, stem):
    """New-only, filename and name checks for the derived seed template, before anything is written."""
    issues = []
    try:
        project_name(seed_project)
    except ValueError:
        issues.append({"field": "seed", "message": f"new_project stem {stem!r} derives a seed filename of {len(seed_project)} characters, beyond the 180-character project filename limit; supply a shorter new_project name instead of truncating the derived name"})
    try:
        if any(store._belongs_to_project(path, seed_project) for path in project_entries(store._root())):
            issues.append({"field": "seed", "message": "The derived seed project already exists; a seed template is created new-only"})
    except (ValueError, OSError, AttributeError) as exc: issues.append({"field": "seed", "message": str(exc)})
    name = Path(seed_project).name.casefold()
    for label, path in targets.items():
        if path.name.casefold() == name:
            issues.append({"field": "seed", "message": f"The derived seed name {Path(seed_project).name} collides with the planned {label} file {path.name}; choose another new_project name"})
    return issues

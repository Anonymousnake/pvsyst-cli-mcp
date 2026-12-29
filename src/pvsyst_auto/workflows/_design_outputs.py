"""Check project and seed output names for conflicts before any write."""
from __future__ import annotations

import json
from pathlib import Path

from pvsyst_auto.contracts.jobs import JobTargetSet
from pvsyst_auto.project.paths import project_entries, project_name, project_path, safe_filename, workspace_file
from pvsyst_auto.weather.shared import REMOTE_WEATHER_MODES
from pvsyst_auto.workflows._handover_files import delivery_filename
from pvsyst_auto.workflows._job_targets import _family_prefixes, _targets, receipt_name
from pvsyst_auto.workflows._sim_job_store import workspace_root

_RAW_SUFFIX_FOR_MODE = {"open_meteo": "_openmeteo_raw.json", "pvgis_tmy": "_pvgis_tmy_raw.json", "nasa_power": "_nasapower_raw.json"}



def _output_names(stem, year, mode, sit_name, met_name, csv_name, *, prepare_only=False):
    """Name the annual or preparation outputs without inspecting the workspace."""
    if prepare_only:
        targets = {"project_manifest": ("Results", f"{stem}_prepare_{year}.json", ".json")}
    else:
        prefix = f"{stem}_annual_{year}"
        targets = {
            "annual_csv": ("Results", prefix + ".csv", ".csv"),
            "annual_pdf": ("Results", prefix + ".pdf", ".pdf"),
            "annual_manifest": ("Results", prefix + ".json", ".json"),
            "annual_sfi": ("Models", prefix + ".SFI", ".SFI"),
        }
    if mode in ("csv", *REMOTE_WEATHER_MODES):
        met_stem = Path(met_name).stem
        targets.update({
            "sit": ("Sites", sit_name, ".SIT"),
            "met": ("Meteo", met_name, ".MET"),
            "weather_import_csv": ("Meteo", f"{met_stem}_import.csv", ".csv"),
            "weather_monthly_csv": ("Meteo", f"{met_stem}_monthly.csv", ".csv"),
            "weather_mef": ("Meteo", f"{met_stem}.MEF", ".MEF"),
            "weather_manifest": ("Results", f"{met_stem}_weather.json", ".json"),
        })
    if mode in REMOTE_WEATHER_MODES:
        csv_stem = Path(csv_name).stem
        targets.update({
            "source_csv": ("Meteo", csv_name, ".csv"),
            "provider_raw": ("Meteo", f"{csv_stem}{_RAW_SUFFIX_FOR_MODE[mode]}", ".json"),
            "acquisition_manifest": ("Results", f"{csv_stem}_acquisition.json", ".json"),
        })
    return targets


def _reservation_file(root: Path, folder: str, name: str, suffix: str) -> Path:
    # Keep the lexical name until _targets has checked all reparse points.
    return root / folder / safe_filename(name, suffix)


def design_job_targets(workspace: Path, spec_dict: dict, extras: dict) -> JobTargetSet:
    """Enumerate owned paths without running design discovery or native code."""
    sources = spec_dict.get("design_sources") or {}
    layout = spec_dict.get("ground_layout") or {}
    if spec_dict.get("iteration") is not None:
        return JobTargetSet((), unsupported_reason="Background design does not support iteration")
    if spec_dict.get("zones") is not None:
        return JobTargetSet((), unsupported_reason="Background design does not support zones")
    if (spec_dict.get("variant_policy") == "independent"
            and len(layout.get("sub_orientations") or ()) > 8):
        return JobTargetSet((), unsupported_reason="Background design does not support sharding")
    if sources.get("inspect_only"):
        return JobTargetSet((), unsupported_reason="Background design does not support design_sources.inspect_only")
    if not spec_dict.get("new_project"):
        return JobTargetSet((), unsupported_reason="Background design requires an explicit new_project")

    root = workspace_root(workspace)
    scope = spec_dict.get("scope", "fixed_unshaded_grid")
    project = project_name(spec_dict["new_project"])
    stem = Path(project).stem
    year = spec_dict.get("year")
    weather = spec_dict.get("weather") or {}
    mode = weather.get("mode", "existing")
    sit_name = weather.get("sit_name") or f"{stem}.SIT"
    met_name = weather.get("met_name") or f"{stem}.MET"
    provider = "openmeteo" if mode == "open_meteo" else mode
    csv_name = weather.get("csv_name") or f"{stem}_{provider}.csv"
    sensitivity = spec_dict.get("sensitivity")
    feedback = bool(extras.get("apply_cabling_feedback"))
    variants = ("VC0", "VC1", "VC2") if feedback or sensitivity is not None else ("VC0", "VC1")
    paths, families = [], []

    def reserve_project(name):
        paths.extend(project_path(root, name, variant) for variant in (None, *variants))

    def reserve_named(names):
        paths.extend(_reservation_file(root, *name) for name in names)

    def reserve_annual(project_stem, weather_mode="existing", site="", met="", csv=""):
        paths.append(root / 'Results' / receipt_name(project_stem + '.PRJ'))
        names = _output_names(project_stem, year, weather_mode, site, met, csv)
        if year is None:
            # A source-backed design can supply its year during input resolution.
            families.extend(root / folder / f"{project_stem}_annual_" for folder in ("Models", "Results"))
            names = {label: name for label, name in names.items() if not label.startswith("annual_")}
        reserve_named(names.values())

    reserve_project(project)
    if spec_dict.get("variant"):
        paths.append(project_path(root, project, spec_dict["variant"]))
    seed = f"{stem}_template.PRJ"
    if scope == "fixed_unshaded_grid" and not spec_dict.get("subarrays") and len(seed) <= 180:
        # Discovery may synthesize a seed when no eligible template is found.
        for variant in (None, "VC0"):
            paths.append(project_path(root, seed, variant))
    if scope == "stand_alone":
        reserve_named((
            ("Models", f"{stem}_standalone.SFI", ".SFI"),
            ("Results", f"{stem}_VC0_standalone.csv", ".csv"),
            ("Results", f"{stem}_VC0_standalone.pdf", ".pdf"),
        ))
        genset = (spec_dict.get("standalone") or {}).get("genset_spec")
        if genset is not None:
            reserve_named((("ComposPV/Gensets", genset.get("file_name") or f"{stem}_BackupGen.GEN", ".GEN"),))
    else:
        reserve_annual(stem, mode, sit_name, met_name, csv_name)
    if mode == "csv" and weather.get("csv_name"):
        reserve_named((("Meteo", weather["csv_name"], ".csv"),))
    if sources and scope != "stand_alone" and mode in ("existing", "csv", *REMOTE_WEATHER_MODES):
        # Source facts can bind weather filenames, and binding a CSV may select
        # preparation rather than existing weather. Reserve unknown families
        # without expanding or parsing attachments on the submitting thread.
        if mode == "existing":
            names = _output_names(stem, year, "csv", sit_name, met_name, csv_name)
            reserve_named(name for label, name in names.items() if not label.startswith("annual_"))
        if not weather.get("sit_name"):
            families.append("Sites/")
        if not weather.get("met_name"):
            families.extend(("Meteo/", "Results/"))
        elif not weather.get("csv_name"):
            families.append("Meteo/")

    if sensitivity is not None:
        # Trial indices are stable even when earlier trials are skipped.
        for index, _ in enumerate(sensitivity.get("trials") or (), 1):
            trial = f"{stem}_s{index:02d}"
            reserve_project(trial + ".PRJ")
            reserve_annual(trial)
    if feedback:
        # AC and per-subarray DC feedback pick the first free VC slot at runtime.
        families.extend((root / "Projects" / f"{stem}.VC", root / "Results" / f"{stem}_VC"))
        reserve_named(("Results", f"{stem}_{variant}_cabling_fb.csv", ".csv") for variant in variants)

    for key, suffix in (("preview_html_name", ".html"), ("dxf_output_name", ".dxf"),
                        ("sld_output_name", ".svg")):
        name = extras.get(key)
        if name is not None:
            if key == "sld_output_name" and Path(name).suffix.lower() in {".dxf", ".html"}:
                suffix = Path(name).suffix.lower()
            reserve_named((("Results", name, suffix),))
    if spec_dict.get("delivery_zip") is not None:
        reserve_named((("Results", delivery_filename(spec_dict["delivery_zip"], ".zip"), ".zip"),))
    return JobTargetSet(tuple(_targets(root, paths)), tuple(_family_prefixes(root, families)))


def house_target(store, project, resume):
    from ._run_receipt import load_receipt
    if workspace_file(store.workspace, 'Results', receipt_name(project), '.json').exists():
        if not resume:
            raise ValueError('House run receipt already exists')
        load_receipt(store, manifest_name=receipt_name(project))
        return True
    path = workspace_file(store.workspace, 'Results', Path(project).stem + '_house_task.json', '.json')
    return not resume or not path.exists() or json.loads(path.read_bytes()).get('phase') != 'completed'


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
        names = _output_names(stem, year, weather["mode"], sit_name, met_name, csv_name,
                              prepare_only=prepare_only)
        if not prepare_only and spec.get("scope") != "stand_alone":
            names["receipt"] = ("Results", receipt_name(new_project), ".json")
        targets = {label: workspace_file(cli.workspace, *name) for label, name in names.items()}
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
    targets.pop("receipt", None)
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

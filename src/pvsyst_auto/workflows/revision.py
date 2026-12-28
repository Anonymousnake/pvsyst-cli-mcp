"""Revise an existing native design and bind its annual outputs to the run inputs."""
from __future__ import annotations
import calendar
from copy import copy
import csv
import json
import math
from pathlib import Path
import subprocess
from pvsyst_auto.contracts.outcomes import RepowerResult
from pvsyst_auto.native.cli import PVsystError, VAR_GROUPS, build_sfi, iter_result_csv, result_units
from pvsyst_auto.pvobject import objects
from pvsyst_auto.engineering.comparison import build_project_handoff, roof_handoff_matches
from pvsyst_auto.project.paths import project_name, safe_filename, variant_id, workspace_file, write_json
from pvsyst_auto.results import annual_summary, fingerprint, verify_native_csv_context, verify_pdf_header
from pvsyst_auto.project.tracking import create_tracking_variant
from pvsyst_auto.scene.reader import shading_state
from pvsyst_auto.weather.preparation import inspect_met_calendar
from pvsyst_auto.energy.storage import create_grid_storage_variant
from pvsyst_auto.workflows.revision_storage import prepare_storage_revision, read_storage_year
from pvsyst_auto.workflows.repower import (
    _plan_repower,
    _preflight_revision,
    build_baseline_comparison,
    check_baseline_csv_binding,
    _run_repower,
    should_use_repower_pipeline,
)
from pvsyst_auto.workflows.repower_baseline import _collect_source_assets, preflight_repower_economics
from pvsyst_auto.workflows._roof_section import bind_revision_limits, preflight_revision_constraints, verify_revision_roof
from pvsyst_auto.workflows import _revision_geometry as geometry
from pvsyst_auto.workflows._native_revision_inputs import check_sfi_columns, require_completed_dispatch, sfi_definition
from pvsyst_auto.workflows._revision_delivery import export_engineering_delivery
from pvsyst_auto.workflows._physical_checks import record_inverter_check
from pvsyst_auto.workflows._design_grid_limit import revision_terminal, terminal_controls, verify_saved_limit
from pvsyst_auto.workflows._house_assets import inventory_for_record, model_references, verify_inventory
from pvsyst_auto.validation import CLI_TRACKING_BUILDS
ASSET_FOLDERS = {"Sites": (".SIT",), "Meteo": (".MET",), "ComposPV/PVmodules": (".PAN",),
                 "ComposPV/Inverters": (".OND",), "ComposPV/Batteries": (".BTR",),
                 "UserData": (".csv", ".pvc2"), "UserHourlyParams": (".csv",),
                 "Models": (".SFI",), "Results": (".json",)}
COMPONENT_KINDS = {"ComposPV/PVmodules": "PAN", "ComposPV/Inverters": "OND", "ComposPV/Batteries": "BTR"}
def _asset_extension(folder, name):
    extensions = ASSET_FOLDERS.get(folder)
    if extensions is None: raise ValueError("Unsupported run input location")
    if not isinstance(name, str): raise ValueError("Run input asset name must be a filename")
    extension = Path(name).suffix
    for item in extensions:
        if item.casefold() == extension.casefold():
            return item
    raise ValueError(f"Unsupported {folder} asset extension: {name}")
def _asset_path(store, asset):
    folder, name, library = asset["folder"], asset["name"], asset["library"]
    if library not in ("workspace", "builtin"): raise ValueError("Unsupported run input location")
    extension = _asset_extension(folder, name)
    safe_filename(name, extension)
    if folder in COMPONENT_KINDS:
        kind = COMPONENT_KINDS[folder]
        if library == "builtin" and store.components._path(kind, name).exists():
            raise ValueError("A workspace component now shadows the run input: " + name)
        return store.components._path(kind, name, library)
    if library != "workspace": raise ValueError("Non-component run inputs must be workspace assets")
    return workspace_file(store.workspace, folder, name, extension)
def _check_assets(store, record):
    definition = record.get("output_definition")
    if definition and definition.get("supplied"):
        path = workspace_file(store.workspace, "Models", definition["name"], ".SFI")
        if fingerprint(path) != definition["sha256"]:
            raise ValueError("The supplied SFI changed since the tilt revision preflight")
    assets = record.get("input_assets")
    if not isinstance(assets, dict) or not {"site", "meteo"} <= set(assets): raise ValueError("Run input asset record is incomplete")
    is_house = record.get("operation") == "engineering_house"
    for label, asset in assets.items():
        if is_house and label in ("PAN", "OND"): continue  # verified by the case-normalized inventory instead
        if fingerprint(_asset_path(store, asset)) != asset["sha256"]: raise ValueError("A bound run input has changed: " + asset["name"])
    if is_house:
        refs = model_references(store._read(store._path(record["working_project"], record["working_variant"])))
        inventory = inventory_for_record(store.components, record, refs)
        verify_inventory(store.components, inventory, refs)
        for kind in ("PAN", "OND"):
            if kind in assets and not any(a.key()[:2] == (kind, assets[kind]["name"].casefold())
                and a.sha256 == assets[kind]["sha256"] and a.library == assets[kind]["library"] for a in inventory.by_kind(kind)):
                raise ValueError(f"Legacy {kind} input conflicts with the house component inventory")
        return inventory
    for reference in record.get("database_references", []):
        kind, name = reference["kind"], reference["name"]
        if kind not in ("PAN", "OND", "BTR"): raise ValueError("Unsupported database reference")
        safe_filename(name, "." + kind)
        libraries = ("workspace", "builtin") if store.components.builtin else ("workspace",)
        if any(store.components._path(kind, name, library).exists() for library in libraries):
            raise ValueError("A loose component now shadows an uninspected database reference: " + name)
def _result_path(store, record, kind):
    extension = {"csv": ".csv", "pdf": ".pdf"}[kind]
    value = record["artifacts"][kind]
    if not isinstance(value, str): raise ValueError("Run artifact path must be a string")
    path = workspace_file(store.workspace, "Results", Path(value).name, extension)
    if Path(value).resolve() != path: raise ValueError("Run artifact is outside the workspace Results directory")
    return path
def run_output_kinds(record):
    if record["operation"] != "engineering_house": return ("csv", "pdf")
    return ("csv",) if record["request"].get("report_pdf") is False else ("csv", "pdf")
def _check_house_run(store, record, path, project, variant):
    from pvsyst_auto.workflows.house import verify_house_receipt

    request, plan, runs = record["request"], record["plan"], record["runs"]
    year = record["year"]
    if (type(record.get("schema")) is not int or record["schema"] != 1
            or record.get("phase") != "completed" or not isinstance(request, dict)
            or type(year) is not int or not 1969 <= year <= 2068
            or request.get("new_project") != project or request.get("year") != year
            or variant_id(record["variant"]) != variant
            or not isinstance(runs, list) or not 1 <= len(runs) <= 99
            or any(not isinstance(run, dict) for run in runs)):
        raise ValueError("Require a completed house checkpoint for this project, variant and year")
    verify_house_receipt(store.workspace, record)
    stem = Path(project).stem
    expected = {"manifest": workspace_file(store.workspace, "Results", stem + "_house_task.json", ".json"),
                "scene": workspace_file(store.workspace, "UserData", stem + "_house.pvc2", ".pvc2"),
                "sfi": workspace_file(store.workspace, "Models", stem + "_house.SFI", ".SFI"),
                "native_variant": store._path(project, variant)}
    if expected["manifest"] != path: raise ValueError("House manifest name does not identify its project task")
    for kind, target in expected.items():
        if Path(record["artifacts"][kind]).resolve() != target: raise ValueError("House artifact does not match its controlled project path: " + kind)
    assets, guards = record["input_assets"], record["guards"]
    for label, key, folder in (("site", "site", "Sites"), ("meteo", "met", "Meteo")):
        if (assets[label].get("folder") != folder or assets[label].get("library") != "workspace"
                or str(assets[label].get("name", "")).casefold() != plan[key].casefold()
                or assets[label].get("sha256") != guards[key]):
            raise ValueError("House weather input binding differs from its prepared native context")
    for kind in ("scene", "sfi"):
        if (kind not in assets or assets[kind].get("library") != "workspace"
                or _asset_path(store, assets[kind]) != expected[kind]
                or assets[kind]["sha256"] != guards[kind]):
            raise ValueError("House scene/SFI input binding is incomplete or misidentified")
    selected = Path(project).stem + "." + variant
    handoff = record["input_handoff"]
    if (guards["native_variant"] != record["working_files"][selected]
            or not roof_handoff_matches(store, record)
            or guards["working_project"] != record["working_files"][project]
            or handoff["input_snapshot"].get("project_file") != project
            or handoff["input_snapshot"].get("variant_file") != selected
            or handoff["input_snapshot"].get("variant_sha256") != guards["native_variant"]):
        raise ValueError("House runtime handoff does not match its guarded native saved variant")
    imported = record["native_import"]
    if (not isinstance(imported, dict) or imported.get("status") != "native_variant_created"
            or imported.get("stored_geometry_verified") is not True
            or not isinstance(imported.get("verification"), dict)
            or variant_id(imported["variant"]) != variant
            or Path(imported["file"]).resolve() != expected["native_variant"]):
        raise ValueError("House checkpoint lacks a verified native save for this variant")
    sim_year = record.get("simulated_year") or year
    if type(sim_year) is not int or (sim_year != year and not (sim_year == 1990 and record["metrics"].get("requested_year") == year)):
        raise ValueError("House simulated_year disagrees with the recorded request year")
    expected_rows = 8784 if calendar.isleap(sim_year) else 8760
    if (record.get("hourly_rows") != expected_rows or record["metrics"].get("rows") != expected_rows
            or record["metrics"].get("year") != sim_year or record["metrics"].get("complete_year") is not True):
        raise ValueError("House annual result evidence is incomplete or differs from the recorded CSV")
    expected_context = {"Project": project, "Simulation variant": selected, "Geographical Site": plan["site"], "Weather data": plan["met"]}
    context = record.get("native_context")
    if (not isinstance(context, dict) or set(context) != set(expected_context)
            or any(not isinstance(context[key], str) or context[key].casefold() != value.casefold() for key, value in expected_context.items())):
        raise ValueError("House native context does not identify its bound project, variant and weather")
    if not isinstance(record.get("changes"), list) or any(not isinstance(item, dict) for item in record["changes"]):
        raise ValueError("House engineering changes must be a recorded change list")
def load_engineering_run(store, manifest_name, *, project=None, variant=None, csv_name=None):
    """Read a completed run binding, refusing changed or misidentified inputs/outputs."""
    with store.lock:
        path = workspace_file(store.workspace, "Results", manifest_name, ".json")
        with path.open("rb") as stream:
            raw = stream.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024: raise ValueError("Engineering run manifest exceeds 32 MiB")
        record = json.loads(raw)
        try:
            if (not isinstance(record, dict) or record.get("operation") not in ("engineering_revision", "engineering_house")
                    or type(record.get("schema_version")) is not int or record["schema_version"] != 1
                    or record.get("stage") != "completed"
                    or record.get("status") not in ("completed", "needs_review")
                    or record.get("native_consumption_verified") is not True
                    or (record.get("operation") == "engineering_house" and record.get("phase") != "completed")):
                raise ValueError("Require a completed native engineering run binding")
            actual_project = project_name(record["working_project"])
            actual_variant = variant_id(record["working_variant"])
            if (project is not None and project_name(project).casefold() != actual_project.casefold()
                    or variant is not None and variant_id(variant) != actual_variant):
                raise ValueError("Run binding identifies a different project or variant")
            handoff = record["input_handoff"]
            if (handoff.get("project", "").casefold() != actual_project.casefold()
                    or handoff.get("variant") != actual_variant or handoff.get("status") == "blocked"):
                raise ValueError("Run input handoff identifies a different or unreadable design")
            if store.inspect_project(actual_project)["files"] != record["working_files"]:
                raise ValueError("The saved project has changed since this native run")
            if record.get("operation") == "engineering_house":
                _check_house_run(store, record, path, actual_project, actual_variant)
            else:
                _verify_geometry(store, record, loading=True)
            inventory = _check_assets(store, record)
            if inventory is not None:
                record.setdefault("component_inventory", inventory.to_manifest_dict())
            for kind in run_output_kinds(record):
                target = _result_path(store, record, kind)
                if kind == "csv" and csv_name is not None and target.name.casefold() != csv_name.casefold():
                    raise ValueError("Run binding identifies a different result CSV")
                if fingerprint(target) != record["result_files"][kind]: raise ValueError("A bound native output has changed: " + target.name)
                if kind == 'csv':
                    record_inverter_check(record, target, record.get('simulated_year') or record.get('year'), loading=True,
                                          store=store, project=actual_project, variant=actual_variant)
            manifest_path = workspace_file(store.workspace, "Results", Path(record["artifacts"]["manifest"]).name, ".json")
            if manifest_path != path or Path(record["artifacts"]["manifest"]).resolve() != path:
                raise ValueError("Run manifest identifies a different manifest file")
            if path.read_bytes() != raw: raise ValueError("Run binding changed while it was read")
        except (KeyError, TypeError, AttributeError) as exc: raise ValueError("Incomplete engineering run binding") from exc
        return record
def _context(path, project, variant, site, meteo):
    expected = {"Project": project, "Simulation variant": Path(project).stem + "." + variant, "Geographical Site": site, "Weather data": meteo}
    return verify_native_csv_context(path, expected, mismatch_message="Native output identifies a different project/variant/site/weather")


def _verify_geometry(store, record, *, loading=False):
    if (record.get("scope") == geometry.SCOPE or "ground_geometry_check" in record
            or "ground_geometry_check" in record["input_handoff"] or "planes" in record.get("roof_section_check", {})):
        geometry.verify_geometry(store, record, loading=loading)
    else:
        verify_revision_roof(store, record, loading=loading)

def _supplied_sfi(store, declarations, generic):
    name = declarations.get("sfi_name")
    path = workspace_file(store.workspace, "Models", name, ".SFI")
    definition = sfi_definition(store._read(path), name)
    if declarations.get("sfi_sha256", definition["sha256"]) != definition["sha256"]:
        raise ValueError("Supplied SFI differs from declarations.sfi_sha256; restore the checked delivery file")
    required = {"viE_Grid", "viEArray", "viGlobInc", "viIL_Pmax", "viPR", "viEOutInv"}
    missing = sorted(required.difference(definition["variables"]))
    if definition["time_step"] != "hour" or missing:
        raise ValueError(f"Tilt-only annual revision requires the original hourly SFI with {sorted(required)}; missing {missing}")
    return path, {**definition, "generic_reference": generic, "supplied": True}


def run_engineering_task(cli, store, *, source_project, source_variant, new_project, new_variant,
                         objective, year, nominal_dc_power_kw, power_source, changes,
                         declarations=None, report_pages=None, dry_run=True,
                         load_manifest_name="", availability=None,
                         compare_with_baseline=False, baseline_csv_name=None, economics=None,
                         roof_section=None, sensitivity_authorization=None, inverter_limit=None, owner_settlement=None) -> RepowerResult:
    """Run one isolated revision. changes.tilt is absolute by default.

    For +2 degrees on each slope use changes={"tilt": 2} and
    declarations={"tilt_mode": "per_slope_increment"}. Supply complete
    declarations.roof_sections keyed by native NoOrient (e.g. "1", "2"), or
    cite sensitivity_authorization for a study without construction clearance.
    Installed example: Plant.PRJ/VC0 -> TiltStudy.PRJ/VC1. Set declarations
    tilt_planes=[1, 2], sfi_name="Plant.SFI", sfi_sha256=<checked handover hash>.
    Native ground rows use saved geometry. Do not supply templates or wiring.
    """
    record = {"operation": "engineering_revision", "schema_version": 1, "status": "blocked",
              "stage": "preflight", "dry_run": dry_run, "native_consumption_verified": False,
              "issues": [], "warnings": [], "changes": [], "metrics": None, "artifacts": {}}
    controlled = isinstance(declarations, dict) and bool(geometry.CONTROLLED.intersection(declarations))
    if controlled:
        record.update(safe_to_correct=True, native_dispatched=False)
    with store.lock:
        try:
            if controlled and (not isinstance(changes, dict) or set(changes) != {"tilt"}
                               or compare_with_baseline and not baseline_csv_name):
                raise ValueError("Use only changes.tilt for an installed revision, without template, wiring or "
                                 "other changes. Supply a bound baseline CSV instead of generating another SFI.")
            snapshot = _preflight_revision(
                store, source_project, source_variant, new_project, new_variant, objective, year,
                nominal_dc_power_kw, power_source, changes, declarations, report_pages, dry_run,
                compare_with_baseline, baseline_csv_name, economics,
            )
            (source_project, source_variant, new_project, new_variant, original,
             source_handoff, parameters, lines, blocks) = snapshot
            storage_mode = any(block.object_type == "pvGridStorage" for block in blocks)
            if storage_mode and compare_with_baseline:
                raise ValueError("compare_with_baseline is not supported for pvGridStorage revisions")
            if not storage_mode and (any(block.object_type == "pvLoad" for block in blocks)
                                     or load_manifest_name or availability is not None or "storage" in changes):
                raise ValueError("Load/profile declarations require an existing native AC storage system")
            state = shading_state(lines)
            fixed_geometry = geometry.geometry_requested(changes, declarations or {}, blocks)
            if not storage_mode and not fixed_geometry and should_use_repower_pipeline(parameters, state, changes):
                return _run_repower(
                    cli, store, snapshot,
                    source_project=source_project, source_variant=source_variant,
                    new_project=new_project, new_variant=new_variant,
                    objective=objective, year=year,
                    nominal_dc_power_kw=nominal_dc_power_kw, power_source=power_source,
                    changes=changes, declarations=declarations, report_pages=report_pages,
                    dry_run=dry_run, compare_with_baseline=compare_with_baseline,
                    baseline_csv_name=baseline_csv_name, economics=economics,
                    roof_section=roof_section, sensitivity_authorization=sensitivity_authorization,
                    inverter_limit=inverter_limit, owner_settlement=owner_settlement,
                )
            if fixed_geometry:
                if storage_mode:
                    raise ValueError("Existing AC storage revisions accept storage updates only.")
                bind_revision_limits(record, blocks, inverter_limit, owner_settlement)
                candidate = geometry.prepare_geometry(store, record, lines, blocks, state, changes, source_handoff,
                                                      roof_section, sensitivity_authorization)
                terminal = record.get("inverter_terminal")
            else:
                preflight_revision_constraints(record, parameters, changes, roof_section=roof_section,
                                               source_handoff=source_handoff, blocks=blocks,
                                               sensitivity_authorization=sensitivity_authorization,
                                               inverter_limit=inverter_limit, owner_settlement=owner_settlement)
                if len(parameters["subarrays"]) != 1 or len(parameters["orientations"]) != 1:
                    raise ValueError("Revision supports one completely checked Grid subarray and orientation")
                if set(changes) & {"tilt", "azimuth", "tracking"}:
                    store._require_no_geometry(lines)
                terminal = revision_terminal(store, lines, parameters, record)
            root = next(block for block in blocks if not block.path)
            if not storage_mode and root.one("PRCorrTemp")[1] != "False": raise ValueError("Standard annual grid PR requires PRCorrTemp=False")
            array = parameters["subarrays"][0]
            orientation = parameters["orientations"][0]
            tracking_mode = orientation["values"].get("FieldType") == "UnlimTracking"
            storage_preparation = None
            component_cache = {}
            if fixed_geometry:
                preview = _plan_repower(store, lines, parameters, {}, float(nominal_dc_power_kw), component_cache,
                                        source_project=source_project)
                record["warnings"].extend(preview["warnings"])
                subarrays = preview["subarrays"]
            elif storage_mode:
                if set(changes) != {"storage"} or orientation["values"].get("FieldType") != "FixedPlane":
                    raise ValueError("Existing AC storage revisions accept explicit storage updates only on a fixed plane")
                storage_preparation = prepare_storage_revision(store, source_project, source_variant,
                    new_variant, changes["storage"], load_manifest_name, year, availability=availability)
                if storage_preparation["status"] != "ready": raise ValueError("Storage preparation: " + str(storage_preparation["issues"]))
                preview = storage_preparation["preview"]
                before, after = storage_preparation["before"], storage_preparation["after"]
                record["changes"] = [{"field": "storage." + key, "before": before.get(key), "after": value}
                                     for key, value in after.items() if before.get(key) != value]
                record["scope"] = "existing_native_ac_storage"
                record["load_binding"] = {"manifest_name": load_manifest_name, "year": year,
                    "time_basis": storage_preparation["time_basis"], "utc_offset_hours": storage_preparation["utc_offset_hours"],
                    "rows": len(storage_preparation["load_values"]), "embedded_snapshot_matches": True,
                    "normalized_csv_name": Path(storage_preparation["load_record"]["artifacts"]["csv"]).name,
                    "source_csv_name": storage_preparation["load_record"]["source"]["name"]}
                record["warnings"].extend(storage_preparation["warnings"])
            elif tracking_mode:
                if set(changes) != {"tracking"}: raise ValueError("UnlimTracking revisions require explicit tracking controls only")
                preview = create_tracking_variant(store, project=source_project, source_variant=source_variant,
                                                   new_variant=new_variant, tracking=changes["tracking"], dry_run=True)
                if preview["status"] != "ready" or preview.get("field_type") != "UnlimTracking":
                    raise ValueError("Tracking revision is outside the verified template: " + str(preview["issues"]))
                record["changes"] = [{"field": "orientations." + field, "before": orientation["values"].get(field), "after": value}
                    for field, value in preview["tracking"].items()
                    if orientation["values"].get(field) != value]
            else:
                if orientation["values"].get("FieldType") != "FixedPlane" or "tracking" in changes:
                    raise ValueError("Require a fixed plane or the supported existing UnlimTracking template")
                angles = {native: changes[key] for key, native in (("tilt", "FieldTilt"), ("azimuth", "FieldAzim")) if key in changes}
                losses = changes.get("losses", {})
                if not isinstance(losses, dict) or set(losses) - {"LIDLoss", "PMismMPP", "ModuleQualityLoss", "UFactor"}:
                    raise ValueError("Unsupported loss changes")
                subarray_losses = {key: value for key, value in losses.items() if key != "UFactor"}
                main_losses = {"UFactor": losses["UFactor"]} if "UFactor" in losses else {}
                preview = (store.update_parameters(source_project, source_variant, parameters["sha256"],
                    array["id"], orientation["id"], orientation_updates=angles or None,
                    subarray_updates=subarray_losses or None, main_array_updates=main_losses or None, dry_run=True)
                    if angles or losses else {"status": "ready", "mode": "preserve_saved_design"})
                for field, value in angles.items():
                    if orientation["values"].get(field) != f"{value:.3f}":
                        record["changes"].append({"field": "orientations." + field,
                            "before": orientation["values"].get(field), "after": f"{value:.3f}"})
                for field, value in losses.items():
                    owner = parameters["main_array"]["values"] if field == "UFactor" else array["values"]
                    before = ({key: owner.get(key) for key in ("PQualityModU", "PQualityModI")} if field == "ModuleQualityLoss" else owner.get(field))
                    record["changes"].append({"field": ("main_array." if field == "UFactor" else "subarrays.") + field,
                                              "before": before, "after": f"{value:.3f}"})
            if not fixed_geometry:
                refs = store.inspect(source_project, source_variant)["subarrays"][0]["references"]
                if len(refs["PAN"]) != 1 or len(refs["OND"]) != 1:
                    raise ValueError("Require one explicit PAN and OND reference")
                subarrays = [{"target_pan": refs["PAN"][0], "target_ond": refs["OND"][0]}]
            assets, database, _ = _collect_source_assets(store, original, source_project, source_variant, subarrays, component_cache)
            if not fixed_geometry:
                assets = {label.partition(":")[0]: asset for label, asset in assets.items()}
            record["input_assets"], record["database_references"] = assets, database
            if storage_preparation is not None:
                assets.update(storage_preparation["input_assets"])
                record["database_references"].extend(storage_preparation["database_references"])
            calendar = inspect_met_calendar(_asset_path(store, assets["meteo"]), year)
            if calendar["issues"]: raise ValueError("Weather calendar: " + "; ".join(calendar["issues"]))
            record["warnings"].extend(calendar["warnings"])
            if storage_mode and calendar.get("coverage") == "generic_reference" and year != 1990:
                raise ValueError("Native AC storage revision requires a MET calendar matching the declared load/year (generic 1990 reference MET cannot be aligned with a different request year)")
            is_generic_ref = (not storage_mode) and calendar.get("coverage") == "generic_reference"
            expected_sim_year = 1990 if is_generic_ref else year
            if storage_preparation is not None:
                site_blocks = objects(_asset_path(store, assets["site"]).read_text(encoding="utf-8-sig"))
                sites = [block for block in site_blocks if block.object_type == "pvSite" and not block.path]
                if len(sites) != 1 or float(sites[0].one("TimeZone")[1]) != storage_preparation["utc_offset_hours"]:
                    raise ValueError("Storage site standard UTC offset differs from the declared hourly load")
            prefix = f"{Path(new_project).stem}_engineering_{year}"
            paths = {kind: workspace_file(store.workspace, folder, prefix + extension, extension)
                     for kind, folder, extension in (("manifest", "Results", ".json"), ("csv", "Results", ".csv"),
                                                     ("pdf", "Results", ".pdf"), ("sfi", "Models", ".SFI"))}
            supplied = bool({"sfi_name", "sfi_sha256"}.intersection(declarations or {}))
            if supplied:
                paths["sfi"], record["output_definition"] = _supplied_sfi(store, declarations, is_generic_ref)
            if any(path.exists() for kind, path in paths.items() if not supplied or kind != "sfi"):
                raise FileExistsError("An engineering output already exists; choose a new project name")
            for option in ("input-sfi-file", "start-date", "end-date", "time-step", "site", "input-met-file"): cli._require("run-simulation", option)
            license_state = cli.license_info()
            needed_runs = 2 if (compare_with_baseline and not baseline_csv_name and not storage_mode) else 1
            if license_state.get("status") == "TRIAL" and (license_state.get("remaining_executions") or 0) < needed_runs:
                raise ValueError(f"PVsystCLI trial requires {needed_runs} remaining execution(s)")
            version = cli.version()
            if baseline_csv_name:
                b_check = check_baseline_csv_binding(
                    store, baseline_csv_name,
                    source_project=source_project, source_variant=source_variant,
                    site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                )
                try:
                    annual_summary(b_check["csv_path"], expected_sim_year, float(nominal_dc_power_kw))
                except csv.Error as exc:
                    raise ValueError(f"Malformed baseline CSV '{baseline_csv_name}': {exc}") from exc
                if b_check["warning"]:
                    record["warnings"].append(b_check["warning"])
            elif compare_with_baseline and not storage_mode:
                stem = Path(new_project).stem
                if any(p.exists() for p in (
                    workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf"),
                )):
                    raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")
            if economics is not None:
                preflight_repower_economics(store.workspace, economics, float(nominal_dc_power_kw), float(nominal_dc_power_kw))
            if tracking_mode and version not in CLI_TRACKING_BUILDS:
                raise ValueError("Tracking revision requires a verified PVsystCLI build: " + ", ".join(CLI_TRACKING_BUILDS))
            record.update(status="ready", source_project=source_project, source_variant=source_variant,
                          working_project=new_project, working_variant=new_variant, year=year,
                          objective=objective, nominal_dc_power_kw=nominal_dc_power_kw, power_source=power_source,
                          requested_changes=changes, economic_assumptions=economics, source_handoff=source_handoff,
                          source_files=original["files"], configuration_preview=preview,
                          artifacts={kind: str(path) for kind, path in paths.items()},
                          cli_version=version, license=license_state, report_pages=report_pages)
            if storage_mode: record.update(load_manifest_name=load_manifest_name, availability=availability)
            if record["database_references"]: record["warnings"].append("Inherited native database model contents are uninspected.")
        except (ValueError, OSError, KeyError, TypeError, PVsystError, subprocess.TimeoutExpired) as exc:
            record["issues"].append(str(exc))
            return record
        if dry_run: return record
        def save(stage=None, first=False):
            if stage: record.update(status="running", stage=stage)
            write_json(paths["manifest"], record, first=first)
        manifest_owned = False
        try:
            save("clone", first=True)
            manifest_owned = True
            if store.inspect_project(source_project)["files"] != original["files"]: raise ValueError("Source changed after preflight")
            _check_assets(store, record)
            store.clone_project(source_project, new_project)
            save("revision")
            if fixed_geometry:
                cloned = store.clone(new_project, source_variant, new_variant)
                edited = geometry.write_geometry(store, cloned, candidate)
            elif storage_mode:
                if changes["storage"] or availability is not None:
                    edited = create_grid_storage_variant(store, project=new_project, source_variant=source_variant,
                        new_variant=new_variant, updates=changes["storage"], availability=availability, dry_run=False)
                    if edited["status"] != "created": raise ValueError("Storage revision failed: " + str(edited["issues"]))
                else: edited = store.clone(new_project, source_variant, new_variant)
            elif tracking_mode:
                edited = create_tracking_variant(store, project=new_project, source_variant=source_variant,
                    new_variant=new_variant, tracking=changes["tracking"], dry_run=False)
                if edited["status"] != "created": raise ValueError("Tracking revision failed: " + str(edited["issues"]))
            else:
                cloned = store.clone(new_project, source_variant, new_variant)
                edited = (store.update_parameters(new_project, new_variant, cloned["sha256"], array["id"], orientation["id"],
                    orientation_updates=angles or None, subarray_updates=subarray_losses or None,
                    main_array_updates=main_losses or None) if angles or losses else cloned)
                if terminal:
                    control = store.update_parameters(new_project, new_variant, edited["sha256"], array["id"],
                        orientation["id"], power_controls_updates=terminal_controls(terminal))
                    edited = {**edited, "sha256": control["sha256"], "terminal_control": control}
            record["revision"] = edited
            if store.validate_structure(new_project, new_variant)["valid"] is not True:
                raise ValueError("Revised design failed native structure checks")
            record["working_files"] = store.inspect_project(new_project)["files"]
            record["input_handoff"] = build_project_handoff(store, project=new_project, variant=new_variant, declarations=declarations)
            if record["input_handoff"]["status"] == "blocked": raise ValueError("Revised input handoff is blocked")
            _verify_geometry(store, record)
            verify_saved_limit(store, new_project, new_variant, terminal)
            save("simulation")
            _check_assets(store, record)
            if supplied:
                variables = record["output_definition"]["variables"]
            else:
                variables = list(VAR_GROUPS["grid_storage" if storage_mode else "all_common"])
                if tracking_mode or state.get("mode") == "active": variables.append("viGlobShd")
                if not storage_mode:
                    variables.extend(name for name in ('viTArray', 'viEOutInv') if name not in variables)
                elif record.get('inverter_limit') and 'viEOutInv' not in variables:
                    variables.append('viEOutInv')
                build_sfi(paths["sfi"], variables)
                record["output_definition"] = {"name": paths["sfi"].name, "sha256": fingerprint(paths["sfi"]),
                                               "generic_reference": is_generic_ref, "variables": variables, "time_step": "hour"}
            if controlled:
                if getattr(cli, "max_transient_retries", 0):
                    cli = copy(cli)
                    cli.max_transient_retries = 0
                record.update(safe_to_correct=False, native_dispatched=True)
                save()
            run = cli.run_simulation(new_project, new_variant, sfi=paths["sfi"], out_csv=paths["csv"],
                report_pdf=paths["pdf"], site=_asset_path(store, assets["site"]), met=_asset_path(store, assets["meteo"]),
                time_step="hour", start_date=None if is_generic_ref else f"{year}.01.01",
                end_date=None if is_generic_ref else f"{year}.12.31",
                report_language="en", report_pages=report_pages, log_level=3)
            record["run"] = run
            if controlled:
                require_completed_dispatch(run)
            save("results")
            if supplied:
                _check_assets(store, record)
                units = result_units(paths["csv"], strict=True)
                check_sfi_columns(record["output_definition"], units)
                record["output_definition"].update(columns=list(units), units=units)
            _verify_geometry(store, record)
            verify_saved_limit(store, new_project, new_variant, terminal)
            record["native_context"] = _context(paths["csv"], new_project, new_variant, assets["site"]["name"], assets["meteo"]["name"])
            if storage_mode:
                record.update(read_storage_year(paths["csv"], paths["pdf"], year,
                    storage_preparation["load_record"], storage_preparation["load_values"], storage_preparation["after"]))
                record["metrics"]["sha256"] = fingerprint(paths["csv"])
            else:
                record["metrics"] = annual_summary(paths["csv"], expected_sim_year, nominal_dc_power_kw)
                if is_generic_ref and expected_sim_year != year:
                    record["metrics"]["requested_year"] = year
                    record["simulated_year"] = expected_sim_year
            count = 0
            for headers, row in iter_result_csv(paths["csv"], strict=True):
                if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in row[1:]):
                    raise ValueError("Native output contains missing or nonfinite numeric data")
                count += 1
            if tracking_mode and result_units(paths["csv"], strict=True).get("GlobShd") != "W/m\u00b2":
                raise ValueError("Tracking output lacks native GlobShd in W/m2")
            verify_pdf_header(paths["pdf"])
            record["result_files"] = {"csv": record["metrics"]["sha256"], "pdf": fingerprint(paths["pdf"])}
            record_inverter_check(record, paths['csv'], expected_sim_year, store=store, project=new_project, variant=new_variant)
            record["warnings"].extend(run.get("warnings", []))
            record["warnings"].extend(record["metrics"].get("diagnostic_flags", []))
            record["warnings"].extend(record.get("storage_output", {}).get("review_items", []))
            if compare_with_baseline and not storage_mode:
                save("baseline_comparison")
                record["baseline_vs_revised"] = build_baseline_comparison(
                    cli, store,
                    source_project=source_project, source_variant=source_variant,
                    new_project=new_project, new_variant=new_variant,
                    year=year, site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                    baseline_dc_kw=float(nominal_dc_power_kw), revised_dc_kw=float(nominal_dc_power_kw),
                    revised_metrics={**record["metrics"], "csv_path": str(paths["csv"])},
                    baseline_csv_name=baseline_csv_name, economics=economics, variables=variables,
                    baseline_inputs_verified=(not any(r["kind"] in ("PAN", "OND") for r in record["database_references"])),
                    generic_reference=is_generic_ref,
                )
                for w in record["baseline_vs_revised"].get("warnings", []):
                    if w not in record["warnings"]:
                        record["warnings"].append(w)
            unverified_base = (
                bool(compare_with_baseline and not storage_mode)
                and record.get("baseline_vs_revised", {}).get("source", {}).get("historical_input_binding_verified") is False
            )
            record.update(stage="completed", native_consumption_verified=True, hourly_rows=count, numeric_columns=headers[1:])
            review = (record.get("recommendation_withheld") or record.get("sensitivity_authorization") or record["database_references"]
                      or run.get("warnings") or calendar["warnings"]
                      or record["metrics"].get("diagnostic_flags") or record.get("storage_output", {}).get("review_items")
                      or source_handoff.get("review_items")
                      or source_handoff.get("missing_items")
                      or unverified_base or record.get("baseline_vs_revised", {}).get("warnings"))
            record["status"] = "needs_review" if review else "completed"
        except (ValueError, OSError, KeyError, TypeError, PVsystError, subprocess.TimeoutExpired) as exc:
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(str(exc))[-12000:])
        except BaseException as exc:
            # An unanticipated error still leaves a terminal manifest, never "running"; it then propagates.
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(f"{type(exc).__name__}: {exc}")[-12000:])
            if manifest_owned:
                try:
                    save()
                except Exception as save_error:
                    raise exc from save_error
            raise
        try:
            record["source_preserved"] = store.inspect_project(source_project)["files"] == original["files"]
            if not record["source_preserved"]:
                record.update(status="failed", native_consumption_verified=False, error="Source changed during the engineering task")
        except (ValueError, OSError, KeyError, TypeError) as exc: record.update(status="failed", native_consumption_verified=False, error=str(exc))
        record["recovery"] = "Retain the isolated project and outputs for review; no automatic retry, overwrite, deletion or rollback. Use a new project name for a new execution."
        if manifest_owned: save()
        return record

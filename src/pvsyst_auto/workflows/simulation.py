"""One bounded template-to-annual-results workflow, reusing guarded file editors."""
from __future__ import annotations

from pvsyst_auto.contracts.requests import TemplateRun

import math
import re
import subprocess
from pathlib import Path

from pvsyst_auto.native.cli import PVsystError, VAR_GROUPS, build_sfi, validate_report_pages, iter_result_csv, result_units
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.diagnostics import compact_diagnostics_summary, diagnose_simulation_csv
from pvsyst_auto.engineering.sizing import plan_capacity
from pvsyst_auto.project.circuit import circuit_nodes, inventory as grid_inventory
from pvsyst_auto.project.paths import project_path, variant_id, workspace_file, workspace_state_dir, write_json
from pvsyst_auto.pvobject import ASSIGNMENT, direct_fields, one, pan_validation_fields, root_block
from pvsyst_auto.weather.preparation import compare_native_weather, inspect_met_calendar
from pvsyst_auto.workflows._design_evidence import bind_design_evidence
from ._design_grid_limit import bound_limit, clone_with_limit, observe_limit, stage_limit, verify_saved_limit
from pvsyst_auto.workflows._simulation_weather import collect_simulation_weather_assets, native_cli_weather_inputs
from pvsyst_auto.results import (
    annual_summary, fingerprint, resolve_csv_calendar_year, verify_native_csv_context, verify_pdf_header,
)
from pvsyst_auto.project.synthesize import rebind_synthetic_meteo
from pvsyst_auto.project.temperatures import design_limits, read_project_limits, with_limits
from pvsyst_auto.project.tracking import create_tracking_variant
from pvsyst_auto.validation import CLI_TRACKING_BUILDS, NATIVE_TEXT_OR_SEED, SEED_LABEL


from pvsyst_auto.workflows import _simulation_helpers


def verify_and_read_simulation_results(*args, **kwargs):
    # Keep legacy monkeypatch points on this module effective after extraction.
    for name in (
        "fingerprint", "verify_native_csv_context", "resolve_csv_calendar_year", "annual_summary",
        "compare_native_weather", "compact_diagnostics_summary", "diagnose_simulation_csv", "verify_pdf_header",
    ):
        setattr(_simulation_helpers, name, globals()[name])
    return _simulation_helpers.verify_and_read_simulation_results(*args, **kwargs)


def _record_exported_columns(result, columns):
    # Preserve native header order, not the requested SFI set or a metrics whitelist.
    names = list(columns)
    receipt = {"exported_columns": names[:128]}
    if len(names) > 128:
        receipt["exported_column_count"] = len(names)
    result.update(receipt)
    result["metrics"].update(receipt)


def record_workflow_failure(result, cli, exc, save):
    return _simulation_helpers.record_workflow_failure(result, cli, exc, save)

def simulate_template(cli, store, **kwargs):
    """Run an annual template simulation under a single workspace lock."""
    if {"prepare_only", "preparation_context", "allow_window_creation"} & kwargs.keys():
        raise TypeError("Preparation-only options require prepare_template")
    with store.lock:
        return _simulate_template(cli, store, TemplateRun(**kwargs))


def prepare_template(cli, store, **kwargs):
    """Stop before annual execution and leave a prepared project."""
    with store.lock:
        return _simulate_template(cli, store, TemplateRun(**kwargs, prepare_only=True))


def _simulate_template(cli, store, cfg: TemplateRun):
    variant = cfg.variant
    tracking_variant = cfg.tracking_variant
    tracking_mode = cfg.tracking is not None
    request = dict(template_project=cfg.template_project, variant=variant, new_project=cfg.new_project,
                   pan_name=cfg.pan_name, ond_name=cfg.ond_name, site_name=cfg.site_name, met_name=cfg.met_name,
                   tilt=cfg.tilt, year=cfg.year)
    if cfg.synthetic_weather:
        request.pop("met_name", None)
        request["synthetic_weather"] = True
    if cfg.weather_manifest_name:
        request["weather_manifest_name"] = cfg.weather_manifest_name
    if cfg.capacity is not None:
        request["capacity"] = ({k: str(v) if isinstance(v, float) and not math.isfinite(v) else v
                                for k, v in cfg.capacity.items()} if isinstance(cfg.capacity, dict) else cfg.capacity)
    if isinstance(cfg.tilt, float) and not math.isfinite(cfg.tilt):
        request["tilt"] = str(cfg.tilt)
    if cfg.azimuth is not None:
        request["azimuth"] = cfg.azimuth if not isinstance(cfg.azimuth, float) or math.isfinite(cfg.azimuth) else str(cfg.azimuth)
    if cfg.losses is not None:
        request["losses"] = (
            {
                key: str(value) if isinstance(value, float) and not math.isfinite(value) else value
                for key, value in cfg.losses.items()
            }
            if isinstance(cfg.losses, dict)
            else cfg.losses
        )
    result = {"status": "blocked", "stage": "preflight", "dry_run": cfg.dry_run,
              "request": request, "issues": [], "warnings": [], "transactions": [], "recovery": [],
              "metrics": None, "artifacts": {}, "template_preserved": None}

    if cfg.prepare_only:
        result.update(operation="prepare_project", prepared=False, simulated=False,
                      native_consumption_verified=False, preparation_context=cfg.preparation_context or {})

    def issue(field, message):
        result["issues"].append({"field": field, "message": str(message)})

    if tracking_mode:
        request.pop("tilt")
        request.update(tracking=({key: str(value) if isinstance(value, float) and not math.isfinite(value) else value
                                  for key, value in cfg.tracking.items()} if isinstance(cfg.tracking, dict) else cfg.tracking),
                       tracking_variant=tracking_variant,
                       nominal_dc_power_kw=(str(cfg.nominal_dc_power_kw) if isinstance(cfg.nominal_dc_power_kw, float)
                                            and not math.isfinite(cfg.nominal_dc_power_kw) else cfg.nominal_dc_power_kw),
                       tracking_power_source=cfg.tracking_power_source)
        result.update(scope="existing_unlim_tracking_grid", native_consumption_verified=False,
                      component_resolution="native_database_uninspected", review_required=True)
        if (isinstance(cfg.nominal_dc_power_kw, bool) or not isinstance(cfg.nominal_dc_power_kw, (int, float))
                or not math.isfinite(cfg.nominal_dc_power_kw) or cfg.nominal_dc_power_kw <= 0):
            issue("nominal_dc_power_kw", "Tracking flow requires explicit positive finite nameplate kWp, cross-checked with native PR after the run")
        if not isinstance(cfg.tracking_power_source, str) or not cfg.tracking_power_source.strip() or not cfg.tracking_power_source.isprintable():
            issue("tracking_power_source", "Declare the nameplate power source; no database model or nameplate is inferred")
        if cfg.prepare_only or any(value is not None for value in (cfg.tilt, cfg.azimuth, cfg.capacity, cfg.losses, cfg.horizon, cfg.p50_p90)):
            issue("tracking", "Tracking flow preserves source equipment/counts/losses and forbids fixed angles, capacity/loss edits, horizon/p50_p90, or preparation-only mode")
    elif tracking_variant or cfg.nominal_dc_power_kw is not None or cfg.tracking_power_source:
        issue("tracking", "Tracking-only variant/power/source inputs require explicit tracking controls")

    for field, value in request.items():
        if value is None or value == "":
            issue(field, "Required input is missing")
    if cfg.report_pages is not None:
        request["report_pages"] = cfg.report_pages
        try:
            validate_report_pages(cfg.report_pages)
        except ValueError as exc:
            issue("report_pages", exc)
    if type(cfg.dry_run) is not bool:
        issue("dry_run", "Use a strict boolean")
    if cfg.year is not None and (type(cfg.year) is not int or not 1969 <= cfg.year <= 2068):
        issue("year", "Use an integer year in 1969..2068; native SFI dates contain two-digit years")
    if cfg.tilt is not None and (isinstance(cfg.tilt, bool) or not isinstance(cfg.tilt, (int, float))
                             or not math.isfinite(cfg.tilt) or not 0 <= cfg.tilt <= 90):
        issue("tilt", "Use a finite numeric tilt in 0..90 degrees")
    if cfg.azimuth is not None and (isinstance(cfg.azimuth, bool) or not isinstance(cfg.azimuth, (int, float))
                                or not math.isfinite(cfg.azimuth) or not -180 <= cfg.azimuth <= 180):
        issue("azimuth", "Use finite PVsyst azimuth in -180..180 degrees, zero facing the equator (south in the Northern Hemisphere, north in the Southern Hemisphere), west positive")
    from pvsyst_auto.workflows._dc_wiring import verify_dc_wiring_resistance
    from pvsyst_auto.workflows._design_losses import (
        apply_design_losses_to_vc0_text, apply_template_dc_wiring_loss,
        build_loss_baseline_disclosure, normalize_design_losses,
    )
    parsed_losses, loss_issues = normalize_design_losses(cfg.losses, allow_extended=True)
    for field, msg in loss_issues:
        issue(field, msg)
    subarray_losses, main_losses, ageing_cfg = parsed_losses["subarray_updates"], parsed_losses["main_array_updates"], parsed_losses["ageing"]
    soiling_cfg, unavail_cfg, dc_wiring_pct = parsed_losses["soiling"], parsed_losses["unavailability"], parsed_losses["dc_wiring_loss_pct"]
    dc_resistances = parsed_losses["dc_wiring"]
    p50_cfg = horizon_cfg = None
    if cfg.p50_p90 is not None:
        from pvsyst_auto.energy.p50_p90 import resolve_p50_p90_config
        try: p50_cfg = resolve_p50_p90_config(cfg.p50_p90)
        except ValueError as exc: issue("p50_p90", exc)
    if cfg.horizon is not None:
        if not isinstance(cfg.horizon, dict) or cfg.horizon.get("mode") not in ("points", "profile", "none"):
            issue("horizon", "horizon must be a normalized points/profile/none configuration")
        elif cfg.horizon.get("mode") == "points":
            from pvsyst_auto.weather.horizon import normalize_horizon_spec
            try: horizon_cfg = normalize_horizon_spec(cfg.horizon)
            except ValueError as exc: issue("horizon", exc)
        else:
            horizon_cfg = cfg.horizon
    if result["issues"]:
        return result
    angles = {"FieldTilt": cfg.tilt}
    if cfg.azimuth is not None:
        angles["FieldAzim"] = cfg.azimuth

    assets = {}
    components = {}

    def require_database_references():
        for kind, name in (("PAN", cfg.pan_name), ("OND", cfg.ond_name)):
            libraries = ("workspace", "builtin") if store.components.builtin else ("workspace",)
            if any(store.components._path(kind, name, library).exists() for library in libraries):
                raise ValueError("Tracking database-reference profile blocks a loose model/shadow: " + name)

    original = parameters = structure = None
    paths = {}
    try:
        grid_limit = bound_limit(cfg.design_evidence)
        project_path(cli.workspace, cfg.new_project)
        variant = variant_id(variant)
        original = store.inspect_project(cfg.template_project)
        if variant not in original["variants"]:
            raise ValueError(f"Template variant {variant} is missing")
        if any(store._belongs_to_project(p, cfg.new_project) for p in store._root().iterdir()):
            raise FileExistsError("Working project already exists; choose a new project filename")
        parameters = store.inspect_parameters(cfg.template_project, variant)
        structure = store.validate_structure(cfg.template_project, variant)
        if (structure["valid"] is not True or structure["system_type"] != "Grid"
                or len(parameters["subarrays"]) != 1 or len(parameters["orientations"]) != 1):
            raise ValueError("Require a completely checked single-subarray, single-plane grid template: "
                             + "; ".join(structure["issues"] + structure["unchecked_checks"]))
        data = store._read(store._path(cfg.template_project, variant))
        if grid_limit:
            if tracking_mode:
                raise ValueError("Tracking template clones cannot bind an export limit")
            source_data = data
            staged = stage_limit(store, source_data.decode("utf-8"), grid_limit)
        _, lines = store._text(data)
        child = next(i for i in range(1, len(lines)) if lines[i].strip().startswith("PVObject_"))
        corrected = store._field_indices(lines, (0, child), "PRCorrTemp")
        if len(corrected) != 1 or lines[corrected[0]].split("=", 1)[1].strip() != "False":
            raise ValueError("Template must explicitly declare PRCorrTemp=False for standard annual PR")
        array_id = parameters["subarrays"][0]["id"]
        orientation_id = parameters["orientations"][0]["id"]
        if tracking_mode:
            tracking_variant = variant_id(tracking_variant)
            preview = create_tracking_variant(store, project=cfg.template_project, source_variant=variant,
                                              new_variant=tracking_variant, tracking=cfg.tracking, dry_run=True)
            if preview["status"] != "ready" or preview.get("field_type") != "UnlimTracking":
                raise ValueError("Require the existing verified UnlimTracking template profile: " + "; ".join(preview["issues"]))
            references = store.inspect(cfg.template_project, variant)["subarrays"][0]["references"]
            if any(len(references[kind]) != 1 or references[kind][0].casefold() != name.casefold()
                   for kind, name in (("PAN", cfg.pan_name), ("OND", cfg.ond_name))):
                raise ValueError("Tracking flow must retain the exact source PAN/OND references")
            require_database_references()
            result["inherited_component_references"] = references
            effective_angles = preview["tracking"]
        else:
            preview = store.update_parameters(cfg.template_project, variant, parameters["sha256"],
                                              array_id, orientation_id, orientation_updates=angles,
                                              subarray_updates=subarray_losses or None,
                                              main_array_updates=main_losses or None, dry_run=True)
            effective_angles = angles
        result["configuration_preview"] = preview
        if ageing_cfg and ageing_cfg["enabled"]:
            age_payload = {k: v for k, v in ageing_cfg.items() if k != "enabled"}
            result["ageing_preview"] = store.update_parameters(
                cfg.template_project, variant, parameters["sha256"], array_id, orientation_id,
                ageing_updates=age_payload, dry_run=True,
            )
        if not tracking_mode and (soiling_cfg is not None or unavail_cfg is not None):
            result["extended_losses_preview"] = store.update_parameters(
                cfg.template_project, variant, parameters["sha256"], array_id, orientation_id,
                soiling_updates=soiling_cfg, system_unavailability_updates=unavail_cfg, dry_run=True,
            )
        if not tracking_mode and horizon_cfg is not None:
            hz_pay = {"mode": "none"} if horizon_cfg["mode"] == "none" else {
                "mode": "profile", "profile_name": horizon_cfg["profile_name"], "points": horizon_cfg["points"],
            }
            result["horizon_preview"] = store.update_parameters(
                cfg.template_project, variant, parameters["sha256"], array_id, orientation_id,
                horizon_updates=hz_pay, dry_run=True,
            )
        if not tracking_mode and p50_cfg is not None:
            result["p50_p90_preview"] = store.update_parameters(
                cfg.template_project, variant, parameters["sha256"], array_id, orientation_id,
                p50_p90_updates=p50_cfg["native"], dry_run=True,
            )
        result["configuration_summary"] = {
            "orientation": {**parameters["orientations"][0]["values"], **effective_angles},
            "requested_losses": cfg.losses or {},
            "template_subarray_fields": {key: value for key, value in parameters["subarrays"][0]["values"].items()
                                         if key in ("LIDLoss", "PMismMPP", "PQualityModU", "PQualityModI", "PQualityModP", "Flags")},
            "template_main_array_fields": parameters.get("main_array", {}).get("values", {})}
        result["template_files"] = original["files"]
        result["template_preserved"] = True
        result["structure"] = structure
    except (ValueError, OSError) as exc:
        issue("template", exc)

    for kind, name in (("PAN", cfg.pan_name), ("OND", cfg.ond_name)):
        if tracking_mode:
            continue
        try:
            library = "workspace"
            path = store.components._path(kind, name, library)
            if not path.is_file() and store.components.builtin:
                library = "builtin"
                path = store.components._path(kind, name, library)
            raw = store.components._read(path)
            info = store.components._inspect(kind, raw)
            store.components._require_valid(info, complete=True)
            components[kind] = info
            components[kind]["electrical"] = electrical_inventory(kind, raw.decode("utf-8-sig"))
            if kind == "PAN":
                components[kind]["physical_fields"] = pan_validation_fields(raw.decode("utf-8-sig"))
            assets[kind] = {"path": str(path), "sha256": info["sha256"], "library": library}
        except (ValueError, OSError) as exc:
            issue("pan_name" if kind == "PAN" else "ond_name", exc)
    weather_report, weather_warnings = collect_simulation_weather_assets(
        cli.workspace,
        site_name=cfg.site_name,
        met_name=cfg.met_name,
        year=cfg.year,
        synthetic_weather=cfg.synthetic_weather,
        weather_manifest_name=cfg.weather_manifest_name,
        assets=assets,
        result=result,
        issue=issue,
        inspect_calendar=inspect_met_calendar,
    )
    try:
        prefix = f"{Path(cfg.new_project).stem}_{'prepare' if cfg.prepare_only else 'annual'}_{cfg.year}"
        paths = {"manifest": workspace_file(cli.workspace, "Results", prefix + ".json", ".json")}
        if not cfg.prepare_only:
            paths.update(csv=workspace_file(cli.workspace, "Results", prefix + ".csv", ".csv"),
                         pdf=workspace_file(cli.workspace, "Results", prefix + ".pdf", ".pdf"),
                         sfi=workspace_file(cli.workspace, "Models", prefix + ".SFI", ".SFI"))
        if tracking_mode:
            paths.update(project=store._path(cfg.new_project), variant=store._path(cfg.new_project, tracking_variant))
        if any(path.exists() for path in paths.values()):
            raise FileExistsError("An output/SFI/manifest already exists; choose a new working project")
        result["artifacts"] = {key: str(path) for key, path in paths.items()}
        if tracking_mode:
            result["recovery"] = [{"action": "archive_isolated_tracking_task", "automatic": False,
                "project": cfg.new_project, "artifacts": dict(result["artifacts"]),
                "reason": "Original template is retained. Review/archive the new project, all its cloned variants and outputs before retrying under a new name; no automatic rollback/deletion or reuse of stale restore commands."}]
    except (ValueError, OSError) as exc:
        issue("outputs", exc)
    if not result["issues"]:
        try:
            if tracking_mode:
                nominal = cfg.nominal_dc_power_kw
            else:
                store._replace(data, {"PAN": cfg.pan_name, "OND": cfg.ond_name}, array_id)
                pan = components["PAN"]["physical_fields"]
                if float(pan["GRef"][0]) != 1000:
                    raise ValueError("Standard annual PR requires PAN GRef=1000 W/m2")
                count = structure["grid_circuit"]["subarrays"][0]["declared_module_count"]
                if cfg.capacity is not None:
                    plan = plan_capacity(store, lines, array_id, pan, components["OND"]["electrical"], cfg.capacity)
                    result["capacity_plan"] = plan
                    if plan["status"] != "ready":
                        result["issues"].extend(plan["issues"])
                        result["inputs"] = assets
                        return result
                    if plan.get("asymmetric_mppt"):
                        raise ValueError("Asymmetric MPPT plans are only supported for zero-template utility synthesis")
                    result["design_temperatures_c"] = design_limits(plan["design"])
                    with_limits(store._read(store._path(cfg.template_project)).decode("utf-8-sig"), result["design_temperatures_c"])
                    count = plan["module_count"]
                nominal = count * float(pan["PNom"][0]) / 1000
                preview_vc0, loss_preview = apply_design_losses_to_vc0_text(
                    "".join(lines), store=store, parsed_losses=parsed_losses, update_dc_flags=True,
                    pan_name_override=cfg.pan_name, capacity_plan=result.get("capacity_plan"),
                )
                if dc_preview := loss_preview.get("dc_wiring"):
                    result["dc_wiring_preview"] = dc_preview
                result["loss_baseline_disclosure"] = build_loss_baseline_disclosure(
                    vc0_text=preview_vc0, explicit_losses=cfg.losses, origin="inherited",
                    dc_wiring_readback=dc_preview if dc_resistances is not None else None,
                )
            if not math.isfinite(nominal) or nominal <= 0:
                raise ValueError("Template/module combination has invalid nominal DC power")
            result["nominal_dc_power_kw"] = nominal
            if not cfg.prepare_only:
                for option in ("input-sfi-file", "start-date", "end-date", "time-step"):
                    cli._require("run-simulation", option, allow_window_creation=cfg.allow_window_creation)
            license_state = cli.license_info(allow_window_creation=cfg.allow_window_creation)
            if (not cfg.prepare_only and license_state.get("status") == "TRIAL"
                    and license_state.get("remaining_executions") == 0):
                raise ValueError("PVsystCLI reports no remaining trial executions")
            result["license"] = license_state
            result["cli_version"] = cli.version(allow_window_creation=cfg.allow_window_creation)
            if tracking_mode and result["cli_version"] not in CLI_TRACKING_BUILDS:
                raise ValueError("Tracking flow requires a verified PVsystCLI build: "
                                 + ", ".join(CLI_TRACKING_BUILDS))
        except (ValueError, OSError, PVsystError, subprocess.TimeoutExpired) as exc:
            issue("simulation", cli._redact(str(exc)))
    result["inputs"] = assets
    bind_design_evidence(result, cfg.design_evidence, weather_report)
    if result["issues"]:
        return result
    result["status"] = "ready"
    result["stage"] = "preflight"
    if cfg.dry_run:
        return result

    manifest = paths["manifest"]

    def save(first=False):
        write_json(manifest, result, first=first)

    def stage(name):
        result.update(status="running", stage=name)
        save()

    def transaction(tool, response):
        result["transactions"].append({"tool": tool, "result": response})
        save()

    def check_inputs():
        if tracking_mode:
            require_database_references()
        for label, asset in assets.items():
            if label in ("PAN", "OND") and asset["library"] == "builtin":
                name = cfg.pan_name if label == "PAN" else cfg.ond_name
                if store.components._path(label, name).is_file():
                    raise ValueError("Workspace now shadows selected builtin component: " + name)
            if fingerprint(asset["path"]) != asset["sha256"]:
                raise ValueError("Input changed during job: " + asset["path"])

    save(first=True)
    try:
        stage("clone")
        if store.inspect_project(cfg.template_project)["files"] != original["files"]:
            raise ValueError("Template changed after preflight")
        check_inputs()
        cloned = (clone_with_limit(store, cfg, variant, original, staged, source_data) if grid_limit
                  else store.clone_project(cfg.template_project, cfg.new_project))
        transaction("clone_project", cloned)
        if not tracking_mode:
            state_dir = workspace_state_dir(store.workspace)
            backup_loc = str(state_dir / "variant-backups") if state_dir is not None else "Projects/.mcp-variant-backups"
            result["recovery"] = [{
                "action": "retain_isolated_project_for_review",
                "automatic": False,
                "project": cfg.new_project,
                "backup_dir": backup_loc,
                "artifacts": dict(result["artifacts"]),
                "reason": (
                    "Original template is retained untouched. Review/archive the isolated project, "
                    f"its {backup_loc} snapshots, and any outputs before retrying under a new project name."
                ),
            }]
        stage("sources")
        sources = store.update_project_sources(
            cfg.new_project, cfg.site_name, "" if cfg.synthetic_weather else cfg.met_name, cloned["files"],
            allow_synthetic_met=cfg.synthetic_weather, limits=result.get("design_temperatures_c"),
            cli_exe=getattr(cli, "cli", None) or getattr(cli, "exe", None),
        )
        transaction("update_project_sources", sources)
        if cfg.prepare_only and cfg.synthetic_weather and sources.get("meteo"):
            result["request"]["met_name"] = sources["meteo"]
            result["preparation_context"]["bootstrap_met"] = sources["meteo"]
        if not tracking_mode:
            stage("components")
            edited = store.update(cfg.new_project, variant, {"PAN": cfg.pan_name, "OND": cfg.ond_name},
                                  store.inspect(cfg.new_project, variant)["sha256"], array_id)
            transaction("update_variant_components", edited)
        if cfg.capacity is not None:
            stage("capacity")
            for updates in result["capacity_plan"]["steps"]:
                edited = store.update_parameters(cfg.new_project, variant, edited["sha256"], array_id, orientation_id,
                                                 subarray_updates=updates)
                transaction("update_variant_parameters", edited)
            actual = store.inspect_parameters(cfg.new_project, variant)["subarrays"][0]["values"]
            planned = result["capacity_plan"]
            if any(int(actual[key]) != planned[value] for key, value in (
                    ("NModSerie", "series_modules"), ("NStringCh", "string_count"), ("NInverter", "inverter_count"))):
                raise ValueError("Configured counts do not match the accepted capacity plan")
        if tracking_mode:
            stage("tracking")
            created = create_tracking_variant(store, project=cfg.new_project, source_variant=variant,
                                               new_variant=tracking_variant, tracking=cfg.tracking, dry_run=False)
            transaction("create_tracking_variant", created)
            if created["status"] != "created":
                raise ValueError("Tracking variant was not created: " + "; ".join(created["issues"]))
            variant = tracking_variant
            result["working_variant"] = variant
            result["warnings"].extend(created["warnings"])
        else:
            stage("parameters")
            edited = store.update_parameters(cfg.new_project, variant, edited["sha256"], array_id, orientation_id,
                                             orientation_updates=angles,
                                              subarray_updates=subarray_losses or None,
                                              main_array_updates=main_losses or None)
            transaction("update_variant_parameters", edited)
        if ageing_cfg is not None:
            stage("ageing")
            age_sha = edited["sha256"] if not tracking_mode else store.inspect(cfg.new_project, variant)["sha256"]
            if ageing_cfg["enabled"]:
                age_payload = {k: v for k, v in ageing_cfg.items() if k != "enabled"}
                edited = store.update_parameters(cfg.new_project, variant, age_sha, array_id, orientation_id,
                                                 ageing_updates=age_payload)
                transaction("update_variant_parameters", edited)
            elif (store.inspect_parameters(cfg.new_project, variant).get("ageing") or {}).get("enabled"):
                edited = store.update_parameters(cfg.new_project, variant, age_sha, array_id, orientation_id,
                                                 ageing_enabled=False)
                transaction("update_variant_parameters", edited)
        if not tracking_mode and (soiling_cfg is not None or unavail_cfg is not None):
            stage("extended_losses")
            edited = store.update_parameters(
                cfg.new_project, variant, edited["sha256"], array_id, orientation_id,
                soiling_updates=soiling_cfg, system_unavailability_updates=unavail_cfg,
            )
            transaction("update_variant_parameters", edited)
        if not tracking_mode and (dc_wiring_pct is not None or dc_resistances is not None):
            stage("dc_wiring")
            edited = apply_template_dc_wiring_loss(
                store, cfg.new_project, variant, edited["sha256"], dc_wiring_pct,
                resistances=dc_resistances, expected_dc_wiring=result["dc_wiring_preview"],
            )
            transaction("apply_template_dc_wiring_loss", edited)
        if not tracking_mode and horizon_cfg is not None:
            stage("horizon")
            hz_pay = {"mode": "none"} if horizon_cfg["mode"] == "none" else {
                "mode": "profile", "profile_name": horizon_cfg["profile_name"], "points": horizon_cfg["points"],
            }
            edited = store.update_parameters(cfg.new_project, variant, edited["sha256"], array_id, orientation_id, horizon_updates=hz_pay)
            transaction("update_variant_parameters", edited)
        if not tracking_mode and p50_cfg is not None:
            stage("p50_p90")
            edited = store.update_parameters(cfg.new_project, variant, edited["sha256"], array_id, orientation_id, p50_p90_updates=p50_cfg["native"])
            transaction("update_variant_parameters", edited)
        if cfg.capacity is not None:
            result["project_temperatures_c"] = read_project_limits(store, cfg.new_project, result["design_temperatures_c"])
        result["working_files"] = store.inspect_project(cfg.new_project)["files"]
        if not tracking_mode:
            _, final_lines = store._text(store._read(store._path(cfg.new_project, variant)))
            dc_readback = result["dc_wiring_preview"] if dc_resistances is not None else None
            if dc_readback is not None:
                verify_dc_wiring_resistance(final_lines, dc_readback)
            result["loss_baseline_disclosure"] = build_loss_baseline_disclosure(
                vc0_text="".join(final_lines), explicit_losses=cfg.losses, origin="inherited",
                dc_wiring_readback=dc_readback,
            )
            if cfg.design_evidence:
                cfg.design_evidence["unavailability"] = result["loss_baseline_disclosure"]["unavailability"]
        if not tracking_mode and cfg.capacity is not None and cfg.design_evidence:
            from pvsyst_auto.workflows._fixed_design import check_fixed_readback
            p = result["capacity_plan"]
            check_fixed_readback(store, cfg.new_project, variant, tilt=cfg.tilt, azimuth=cfg.azimuth, pan=cfg.pan_name, ond=cfg.ond_name,
                rows=[{"n_mod_serie": p["series_modules"], "n_string_ch": p["string_count"],
                       "n_inverter": p["inverter_count"], "n_inv_mppt": p["inverter_count"] * p["mppt_per_inverter"]}],
                losses=cfg.losses or {}, evidence=cfg.design_evidence)
        if store.validate_structure(cfg.new_project, variant)["valid"] is not True:
            raise ValueError("Configured working variant failed structural validation")
        if cfg.prepare_only:
            check_inputs()
            verify_saved_limit(store, cfg.new_project, variant, grid_limit)
            review = weather_warnings or result["preparation_context"].get("review_required", False)
            result.update(status="needs_review" if review else "prepared", stage="prepared",
                          prepared=True, working_project=cfg.new_project, working_variant=variant)
            result["artifacts"].update(project=str(store._path(cfg.new_project)),
                                       variant=str(store._path(cfg.new_project, variant)))
        else:
            stage("simulation")
            check_inputs()
            variables = list(VAR_GROUPS["all_common"])
            if tracking_mode:
                variables.append("viGlobShd")
            if weather_report is not None:
                variables.extend(["viDiffHor", "viT_Amb"])
            from pvsyst_auto.workflows._effects import effect_variables, record_effects
            effect_spec = {'scope':'ground_tracker' if tracking_mode else 'fixed_unshaded_grid','losses':cfg.losses or {}}
            build_sfi(paths["sfi"], effect_variables(variables,effect_spec))
            native_inputs = native_cli_weather_inputs(
                assets, synthetic_weather=cfg.synthetic_weather, weather_report=weather_report,
            )
            omit_dates = cfg.synthetic_weather or (result.get("meteo_calendar") or {}).get("coverage") == "generic_reference"
            verify_saved_limit(store, cfg.new_project, variant, grid_limit)
            run = cli.run_simulation(cfg.new_project, variant, sfi=paths["sfi"], out_csv=paths["csv"],
                                     report_pdf=paths["pdf"], time_step="hour",
                                     start_date=None if omit_dates else f"{cfg.year}.01.01",
                                     end_date=None if omit_dates else f"{cfg.year}.12.31",
                                     report_language=cfg.report_language, log_level=3,
                                     report_pages=cfg.report_pages, **native_inputs)
            result["run"] = run
            result["warnings"].extend(run.get("warnings", []))
            stage("results")

            native_columns = []

            def _validate_tracking():
                observe_limit(paths["csv"], grid_limit)
                if not tracking_mode:
                    native_columns.extend(result_units(paths["csv"], strict=True))
                    return
                rows = 0
                headers = []
                for headers, row in iter_result_csv(paths["csv"], strict=True):
                    if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in row[1:]):
                        raise ValueError("Native tracking output contains missing/nonfinite numeric data")
                    rows += 1
                units = result_units(paths["csv"], strict=True)
                if units.get("GlobShd") != "W/m\u00b2":
                    raise ValueError("Native UnlimTracking output lacks GlobShd in W/m2")
                native_columns.extend(headers[1:])
                result["tracking_output"] = {"hourly_rows": rows, "numeric_columns": headers[1:], "units": units}

            diag_needs_review = verify_and_read_simulation_results(
                result,
                store=store,
                project=cfg.new_project,
                variant=variant,
                site_name=cfg.site_name,
                met_name=cfg.met_name,
                year=cfg.year,
                nominal_dc_kw=nominal,
                csv_path=paths["csv"],
                pdf_path=paths["pdf"],
                assets=assets,
                synthetic_weather=cfg.synthetic_weather,
                weather_report=weather_report,
                validate_output=_validate_tracking,
            )
            _record_exported_columns(result, native_columns)
            diag_needs_review |= record_effects(result, paths["csv"], effect_spec)
            rebound_ok = True
            if cfg.synthetic_weather:
                rebound_ok = rebind_synthetic_meteo(
                    store, cfg.new_project, cfg.site_name, paths["csv"], result, bootstrap_met=sources.get("meteo") or "",
                )
                if grid_limit:
                    verify_saved_limit(store, cfg.new_project, variant, grid_limit)
                    result["working_files"] = store.inspect_project(cfg.new_project)["files"]
            if p50_cfg is not None and isinstance(result.get("metrics"), dict) and "grid_energy_kwh" in result["metrics"]:
                from pvsyst_auto.energy.p50_p90 import compute_p50_p90_yields
                p50_res = compute_p50_p90_yields(result["metrics"]["grid_energy_kwh"], p50_cfg, installed_dc_kw=nominal)
                result["p50_p90"] = p50_res
                result["metrics"]["p50_p90"] = p50_res
            flags = result["metrics"]["diagnostic_flags"]
            review = (tracking_mode or run.get("warnings") or flags or weather_warnings
                      or (cfg.design_evidence or {}).get("review_required")
                      or result.get("weather_comparison", {}).get("needs_review", False)
                      or diag_needs_review or not rebound_ok)
            result.update(status="needs_review" if review else "completed", stage="completed",
                          native_consumption_verified=(not cfg.synthetic_weather or rebound_ok))
    except BaseException as exc:
        if record_workflow_failure(result, cli, exc, save):
            raise
    try:
        result["template_preserved"] = store.inspect_project(cfg.template_project)["files"] == original["files"]
        if not result["template_preserved"]:
            result.update(status="failed", error="Template changed externally during the job")
        if store._path(cfg.new_project).is_file():
            result["working_files"] = store.inspect_project(cfg.new_project)["files"]
    except (ValueError, OSError, KeyError, TypeError) as exc:
        result.update(status="failed", error=cli._redact(str(exc)))
    if cfg.prepare_only and result["status"] == "failed":
        result["prepared"] = False
    if tracking_mode:
        result["native_consumption_verified"] = result["status"] in ("completed", "needs_review") and result["stage"] == "completed"
    save()
    return result



def _blocks_request(blocks):
    return _simulation_helpers._blocks_request(blocks)


def _owner_values(root):
    return _simulation_helpers._owner_values(root)


def _inspect_blocks(store, data):
    return _simulation_helpers._inspect_blocks(store, data)


def prepare_block_project(store, source_project, source_variant, new_project, blocks, dry_run=True):
    # Synchronize legacy monkeypatch points before delegating extracted logic.
    if globals()["_blocks_request"] is not _blocks_request:
        _simulation_helpers._blocks_request = globals()["_blocks_request"]
    if globals()["_owner_values"] is not _owner_values:
        _simulation_helpers._owner_values = globals()["_owner_values"]
    if globals()["_inspect_blocks"] is not _inspect_blocks:
        _simulation_helpers._inspect_blocks = globals()["_inspect_blocks"]
    return _simulation_helpers.prepare_block_project(store, source_project, source_variant, new_project, blocks, dry_run)

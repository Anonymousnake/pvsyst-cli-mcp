"""A bounded house delivery task, composing existing serializers and native entry points."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import subprocess

from pvsyst_auto.native.cli import VAR_GROUPS, build_sfi, iter_result_csv, result_units
from pvsyst_auto.workflows._physical_checks import observe_design, preflight_physical
from pvsyst_auto.workflows._design_grid_limit import stage_limit, terminal_request, verify_saved_limit
from pvsyst_auto.engineering.diagnostics import compact_diagnostics_summary, diagnose_simulation_csv
from pvsyst_auto.engineering.comparison import ROOF_DECLARATIONS, roof_declarations, roof_handoff_matches
from pvsyst_auto.results import annual_summary, fingerprint, verify_native_csv_context, verify_pdf_header
from pvsyst_auto.scene._surface_topology import SceneValidationError
from pvsyst_auto.scene.author import create_house_pv_scene, house_profile, obstacle_profiles
from pvsyst_auto.scene.reader import read_house_pv_scene
from pvsyst_auto.scene.native_records import _verify_new
from pvsyst_auto.modeling.diagnostics import ModelingDiagnostic
from pvsyst_auto.modeling.patch import (
    apply_ops_to_house_request,
    build_engineering_diff,
    diff_obstacles,
    validate_edit_payload,
)
from pvsyst_auto.project.paths import is_reparse_point, variant_id, workspace_file, write_json as _save
from pvsyst_auto.project._workspace_layout import inspect_layout, provision_services
from pvsyst_auto.workflows._effects import effect_variables, record_effects
from pvsyst_auto.workflows._house_assets import (
    compatibility_fields, inventory_for_record, model_references, verify_inventory,
)
from pvsyst_auto.workflows._house_preflight import (
    _WiringBlockedError, _check_request_surfaces, _house_audit, _load_house_weather_manifest,
    _manifest_section, _prepare, _verify_manifest_asset_digest, resolve_house_weather_inputs,
)
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.workflows.house_evidence import read_roof_variant

PHASES = ("initialized", "project_created", "scene_created", "prepared", "native_saved", "simulated", "completed")


class _PatchBlockedError(ValueError):
    """Structured refusal when a stateless semantic edit fails validation or digest checks."""

    def __init__(self, message, *, diagnostics, design_digest=None):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.design_digest = design_digest


def _normalize_house_request(req):
    """Strip legacy default scene_import_method='native' and wiring_mode='existing' so checkpoints compare equal."""
    if not isinstance(req, dict):
        return req
    out = req
    if "scene_import_method" in out and out.get("scene_import_method") in ("native", None):
        out = {k: v for k, v in out.items() if k != "scene_import_method"}
    if "wiring_mode" in out and out.get("wiring_mode") in ("existing", None):
        out = {k: v for k, v in out.items() if k != "wiring_mode"}
    if out.get("purpose") == "new_design":
        out = {k: v for k, v in out.items() if k != "purpose"}  # Compatible with pre-v0.89 checkpoints.
    if "weather_manifest_name" in out and out["weather_manifest_name"] is None:
        out = {k: v for k, v in out.items() if k != "weather_manifest_name"}
    if "declarations" in out:
        declared = roof_declarations(out["declarations"])
        out = {k: v for k, v in out.items() if k != "declarations"}
        if declared:
            out["declarations"] = declared
    return out


def _weather_receipt(store, name, plan, *, expected_year=None):
    """Bind a bounded weather record to the resolved files, including inherited source inputs."""
    path, data, info = _load_house_weather_manifest(
        store, name, expected_year=expected_year, reparse_check=is_reparse_point,
    )
    if info["met"].casefold() != plan["met"].casefold():
        raise ValueError(f"Weather manifest MET differs from house input {plan['met']}")
    if info["sit"] is not None and info["sit"].casefold() != plan["site"].casefold():
        raise ValueError(f"Weather manifest SIT differs from house input {plan['site']}")
    _verify_manifest_asset_digest(store, "met", plan["met"], info["met_asset"])
    _verify_manifest_asset_digest(store, "sit", plan["site"], info["sit_asset"])
    # prepare_weather stores the original CSV label in inspection.metadata rather than source.name.
    label = _manifest_section(_manifest_section(data, "inspection"), "metadata").get("#Data Source")
    provider = data.get("provider")
    if isinstance(provider, dict):
        provider = provider.get("name")
    source, kind = data.get("source"), data.get("source_type")
    if isinstance(source, dict):
        kind = kind or source.get("source_type")
        provider = provider or source.get("provider")
        source = source.get("source")
    if not isinstance(source, str):
        source = label or kind or provider
    if not all(value is None or isinstance(value, str) for value in (provider, source, kind)):
        raise ValueError("Weather manifest provider/source/source_type must be text")
    labels = " ".join(s.casefold() for s in (provider, source, label) if isinstance(s, str))
    if not provider and ("open-meteo" in labels or "open_meteo" in labels):
        provider = "open_meteo"
    if not kind and "era5" in labels:
        kind = "reanalysis_era5"
    return path, {"manifest_name": name, "met_name": plan["met"], "sit_name": plan["site"],
                  "provider": provider, "source": source, "source_type": kind, "year": data.get("year")}


def _public(record):
    public = {key: value for key, value in record.items() if key not in ("request", "guards")}
    artifacts = record.get("artifacts") or {}
    if record.get("phase") == "completed" and artifacts.get("native_variant") and artifacts.get("working_variant"):
        # The checkpoint still binds working_variant to the VC0 used for import.
        # Delivery can resolve that draft from the project name; expose distinct roles here.
        public["artifacts"] = dict(artifacts)
        public["artifacts"]["draft_variant"] = public["artifacts"].pop("working_variant")
    request = record.get("request", {})
    public["request_summary"] = {key: value for key, value in request.items()
                                 if key not in ("house", "layout", "module_geometry", "obstacles")}
    return public


def _hydrate(store, components, request):
    # The planner may resolve defaults internally; absent caller input must stay
    # absent when comparing old requests or forwarding the optional keyword.
    hydrated, summary = hydrate_house_auto_layout(store, components, request)
    if hydrated is not request and request.get("electrical_basis") is None:
        hydrated.pop("electrical_basis", None)
    return hydrated, summary


def verify_house_receipt(workspace, record):
    """Bind the returned native attempt to its controlled output names."""
    request, runs = record["request"], record["runs"]
    if not isinstance(runs, list) or not 1 <= len(runs) <= 99 or not isinstance(runs[-1], dict):
        raise ValueError("House simulation lacks a recorded attempt")
    attempt = runs[-1]
    native = attempt.get("native")
    if (attempt.get("status") != "returned" or type(attempt.get("number")) is not int
            or attempt["number"] != len(runs) or not isinstance(native, dict)
            or not isinstance(native.get("warnings"), list) or native.get("error")
            or native.get("returncode") or native.get("exit_code")):
        raise ValueError("House simulation lacks a successful native receipt")
    project = Path(request["new_project"]).stem
    stem = project + f"_house_run{len(runs):02d}"
    for kind in ("csv", "pdf"):
        name = None if kind == "pdf" and request.get("report_pdf") is False else f"{stem}.{kind}"
        target = str(workspace_file(workspace, "Results", name, "." + kind)) if name else None
        # Older adapters omit paths. An explicit path must agree with the actual attempt.
        if (attempt.get(kind) != name or native.get(kind, target) != target
                or (record["phase"] == "completed" and record["artifacts"].get(kind) != target)):
            raise ValueError("House simulation receipt disagrees with the requested output: " + kind)
    if record["phase"] == "completed" and record.get("operation") == "engineering_house":
        kinds = {"csv"} if request.get("report_pdf") is False else {"csv", "pdf"}
        guards = record.get("output_guards")
        if (not isinstance(guards, dict) or set(guards) != kinds or record.get("result_files") != guards
                or not isinstance(record.get("metrics"), dict) or record["metrics"].get("sha256") != guards["csv"]):
            raise ValueError("House result evidence differs from its recorded output guards")
        manifest = workspace_file(workspace, "Results", project + "_house_task.json", ".json")
        if record["artifacts"].get("manifest") != str(manifest):
            raise ValueError("House manifest name does not identify its project task")


def _annual(csv_path, pdf_path, request, plan, variant, *, require_pdf=True, generic_reference=False):
    expected = {"Project": request["new_project"], "Simulation variant": Path(request["new_project"]).stem + "." + variant,
                "Geographical Site": plan["site"], "Weather data": plan["met"]}
    context = verify_native_csv_context(
        csv_path,
        expected,
        mismatch_message="Native output does not identify the requested house project/variant/site/weather",
    )
    summary_year = 1990 if generic_reference else request["year"]
    metrics = annual_summary(csv_path, summary_year, plan["nominal_dc_kw"])
    if generic_reference and summary_year != request["year"]:
        metrics["requested_year"] = request["year"]
    units = result_units(csv_path, strict=True)
    if not units.get("GlobShd"):
        raise ValueError("Native house output lacks the requested GlobShd column/unit")
    columns = {"GlobShd": (units["GlobShd"], "irradiation_kwh_m2", 0.001)}
    if request.get("shading_mode") == "module_layout":
        columns["ShdElec"] = ("kW", "loss_kwh", 1.0)
    soiling = request.get("soiling")
    if soiling is not None and (any(soiling) if isinstance(soiling, list) else soiling > 0):
        columns["SlgLoss"] = (units.get("SlgLoss"), "loss_kwh_m2", 0.001)
    totals = dict.fromkeys(columns, 0.0)
    for column, (unit, _, _) in columns.items():
        permitted = ("kW",) if column == "ShdElec" else ("W/m²", "W/m2")
        if units.get(column) not in permitted:
            raise ValueError(f"Native house output lacks {column} with units {permitted}")
    rows = 0
    headers: list[str] = []
    for headers, row in iter_result_csv(csv_path, strict=True):
        if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in row[1:]):
            raise ValueError("Native house output contains missing/nonfinite numeric data")
        if rows == 0:
            indices = {column: headers.index(column) for column in columns}
        for column, index in indices.items():
            totals[column] += row[index]
        rows += 1
    if require_pdf:
        verify_pdf_header(pdf_path, message="Native house report is not a PDF")
    electrical = {}
    if request.get("shading_mode") == "module_layout":
        electrical = {"electrical_shading_output": {"column": "ShdElec", "unit": units["ShdElec"]}}
    diagnostics = compact_diagnostics_summary(diagnose_simulation_csv(csv_path))
    return {"metrics": metrics, "diagnostics": diagnostics, "native_context": context,
            "numeric_columns": len(headers) - 1, "exported_columns": [str(c) for c in headers[1:129]], **electrical,
            **({"simulated_year": summary_year} if generic_reference and summary_year != request["year"] else {}),
            "hourly_rows": rows, "shading_output": {"column": "GlobShd", "unit": units["GlobShd"]},
            "native_roof_hourly_outputs": {column: {"unit": unit, metric: round(totals[column] * scale, 6)}
                for column, (unit, metric, scale) in columns.items()}}


def _engineering_assets(paths, plan, guards):
    assets = {}
    for label, key, folder, library in (
            ("site", "site", "Sites", "workspace"), ("meteo", "met", "Meteo", "workspace"),
            ("scene", "scene", "UserData", "workspace"), ("sfi", "sfi", "Models", "workspace"),
            ("PAN", "pan", "ComposPV/PVmodules", plan["component_libraries"].get("PAN")),
            ("OND", "ond", "ComposPV/Inverters", plan["component_libraries"].get("OND"))):
        if key in paths:
            assets[label] = {"folder": folder, "name": paths[key].name,
                             "library": library, "sha256": guards[key]}
    return assets


def run_house_task(store, components, cli, *, request, dry_run=True, confirm=False,
                   resume=False, retry_simulation=False, simulation_preflight=None, verbose=False):
    """Deliver the house task, calling optional preflight only before a new attempt.

    The preflight callback returns an error message or None.
    """
    from pvsyst_auto._response_compact import compact_house_response
    result = {"status": "blocked", "stage": "preflight", "issues": [], "warnings": [],
              "artifacts": {}, "native_consumption_verified": False}
    paths = None
    record = None
    attempt = None
    write_enabled = False
    diagnostics = {}

    def response(state, **overrides):
        # Only the public copy may contain the audit, never the persisted record.
        public = {**_public(state), **diagnostics, **overrides}
        if isinstance(roof := state.get("roof_evidence"), dict):
            ledger = build_loss_provenance(request, purpose=request.get("purpose", "new_design"),
                                           flow="rooftop", metrics=state.get("metrics"))
            public["loss_provenance"] = ledger
            if verbose:  # The compact response carries the full receipt once, within the wire budget.
                public["roof_evidence"] = {**roof, "loss_provenance": ledger}
        return compact_house_response(public, verbose=verbose)

    with store.lock:
        try:
            if any(type(flag) is not bool for flag in (dry_run, confirm, resume, retry_simulation, verbose)):
                raise ValueError("Use strict booleans")
            import_method = request.get("scene_import_method") if isinstance(request, dict) else None
            if import_method is not None and import_method != "native":
                raise ValueError(
                    "Legacy Win32 GUI scene import ('gui') was removed in v0.6.0; "
                    "use scene_import_method='native' or omit it"
                )
            explicit_string_layout = isinstance(request, dict) and request.get("string_layout") is not None
            request = _normalize_house_request(request)
            if not preflight_physical(request, result, house=True):
                return response(result)
            if request.get("purpose", "new_design") not in ("new_design", "as_built"):
                raise ValueError("House purpose must be new_design or as_built")
            if "coordinate_frame" in request or "geometry_audit" in request:
                raise ValueError("coordinate_frame and geometry_audit are response-only fields")
            if request.get("auto_layout") is not None:
                _check_request_surfaces(request)  # before the planner rotates caller meshes
            request = resolve_house_weather_inputs(store, request, reparse_check=is_reparse_point)
            engineering_diff = None
            if isinstance(request, dict) and request.get("edit") is not None:
                if resume:
                    raise _PatchBlockedError(
                        "invalid_edit: edit cannot be combined with resume=true; start a new project or omit edit.",
                        diagnostics=[ModelingDiagnostic("physical_infeasible", "edit", "invalid_edit: edit cannot be combined with resume=true.").to_dict()],
                    )
                exp_digest, edit_ops, v_diags = validate_edit_payload(request["edit"])
                if v_diags:
                    raise _PatchBlockedError(v_diags[0].message, diagnostics=[d.to_dict() for d in v_diags])
                base_raw = {k: v for k, v in request.items() if k != "edit"}
                base_req, base_auto_summary = _hydrate(store, components, copy.deepcopy(base_raw))
                if base_req.get("wiring_mode") == "shade_aware_native" and base_raw.get("string_layout") is None:
                    base_req.pop("string_layout", None)
                _, base_plan = _prepare(store, components, base_req, auto_layout_summary=base_auto_summary)
                base_digest = base_plan["design_digest"]
                if exp_digest != base_digest:
                    stale = ModelingDiagnostic(
                        "physical_infeasible",
                        "edit.expected_design_digest",
                        f"stale_design_digest: expected {exp_digest!r}, actual base design_digest is {base_digest!r}.",
                    )
                    raise _PatchBlockedError(stale.message, diagnostics=[stale.to_dict()], design_digest=base_digest)
                patched_raw, a_diags = apply_ops_to_house_request(base_raw, edit_ops)
                if patched_raw is None or a_diags:
                    raise _PatchBlockedError(a_diags[0].message, diagnostics=[d.to_dict() for d in a_diags], design_digest=base_digest)
                before_house_snap = {
                    "design_digest": base_digest,
                    "dc_kw": round(float(base_plan["nominal_dc_kw"]), 3),
                    "module_count": int(base_plan["source"]["module_total"]),
                    "wiring_mode": base_plan.get("wiring_mode", "existing"),
                    "obstacle_count": int(base_plan["obstacle_count"]),
                }
                before_obs_specs = [o["spec"] for o in (base_plan.get("obstacles") or ())]
                edit_ops_indices = list(range(len(edit_ops)))
                request = _normalize_house_request(patched_raw)
                explicit_string_layout = request.get("string_layout") is not None
            else:
                before_house_snap = None
                before_obs_specs = []
                edit_ops_indices = []
            request, auto_layout_summary = _hydrate(store, components, request)
            if auto_layout_summary is not None and request.get("wiring_mode") == "shade_aware_native" and not explicit_string_layout:
                request.pop("string_layout", None)
            if not resume and request.get("allow_window_creation") is False:
                raise ValueError("House shading recomputation requires allow_window_creation=true or unset")
            # Any value except an explicit False keeps the original CSV+PDF contract
            # (absent/None/True). CSV-only runs still recompute shading.
            require_pdf = request.get("report_pdf") is not False
            guard_keys = {"csv", "pdf"} if require_pdf else {"csv"}
            inspect_layout(store.workspace)
            paths, plan = _prepare(store, components, request, resume=resume, auto_layout_summary=auto_layout_summary)
            if before_house_snap is not None:
                after_house_snap = {
                    "design_digest": plan["design_digest"],
                    "dc_kw": round(float(plan["nominal_dc_kw"]), 3),
                    "module_count": int(plan["source"]["module_total"]),
                    "wiring_mode": plan.get("wiring_mode", "existing"),
                    "obstacle_count": int(plan["obstacle_count"]),
                }
                after_obs_specs = [o["spec"] for o in (plan.get("obstacles") or ())]
                engineering_diff = build_engineering_diff(
                    before_house_snap,
                    after_house_snap,
                    ops_applied=edit_ops_indices,
                    obstacle_changes=diff_obstacles(before_obs_specs, after_obs_specs),
                )
            effective_string_layout = plan.pop("_effective_string_layout", None)
            synth_payload = plan.pop("_synthesized_files", None)
            roof_evidence = plan.pop("_roof_evidence", {})
            working_vc0 = plan.pop("_working_vc0", None)
            inventory = plan.pop("_component_inventory", None)
            refs = plan.pop("_component_refs", None)
            calendar = plan.get("meteo_calendar") or {"coverage": "unverified", "issues": [], "warnings": []}
            generic_reference = calendar["coverage"] == "generic_reference"
            if generic_reference and request["year"] == 1990:
                # Native inspection labels matching 1990 data "declared"; use the requested dates.
                generic_reference = False
            zero_template = synth_payload is not None
            terminal = terminal_request(request.get("inverter_limit"))
            if terminal:
                if zero_template:
                    synth_payload["vc0_text"] = stage_limit(store, synth_payload["vc0_text"], terminal)
                else:
                    if working_vc0 is None:
                        working_vc0 = store._read(paths["source_variant"]).decode("utf-8-sig")
                    working_vc0 = stage_limit(store, working_vc0, terminal)
            sources = {key: path for key, path in paths.items() if key in ("source_project", "source_variant", "site", "met", "pan", "ond")}
            weather_receipt = None
            if (wname := request.get("weather_manifest_name")) is not None:
                weather_path, weather_receipt = _weather_receipt(store, wname, plan, expected_year=request.get("year"))
                sources["weather_manifest"] = weather_path
            if resume:
                if paths["manifest"].stat().st_size > 32 * 1024 * 1024:
                    raise ValueError("House checkpoint exceeds 32MB")
                record = json.loads(paths["manifest"].read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("House checkpoint must contain an object")
                if record.get("schema") == 1 and record.get("phase") == "gui_closed":
                    record["phase"] = "native_saved"
                saved = _normalize_house_request(record.get("request"))
                if record.get("schema") == 1 and isinstance(saved, dict) and saved != request:
                    _check_request_surfaces(saved)  # diagnose a tampered mesh before refusing the mismatch
                if (record.get("schema") != 1 or saved != request
                        or record.get("phase") not in PHASES
                        or not isinstance(record.get("guards"), dict) or not isinstance(record.get("issues"), list)
                        or not isinstance(record.get("artifacts"), dict) or not isinstance(record.get("runs"), list)
                        or not isinstance(record.get("warnings"), list)
                        or len(record["runs"]) > 99 or any(not isinstance(run, dict) for run in record["runs"])):
                    raise ValueError("Checkpoint schema/request/phase differs; it is not a resumable task")
                inventory = inventory_for_record(components, record, refs)
                verified_assets = verify_inventory(components, inventory, refs)
                for kind in ("PAN", "OND"):
                    key = kind.lower()
                    if key in record["guards"]:
                        asset = next((asset for asset in inventory.by_kind(kind)
                                      if asset.sha256 == record["guards"][key]), None)
                        if asset is None:
                            raise ValueError(f"Checkpoint {kind} guard does not match its component inventory")
                        sources[key] = paths[key] = verified_assets[asset.key()[:2]]
                        plan["component_libraries"][kind] = asset.library
                    elif inventory.legacy_single_asset_compat or inventory.retrospective_evidence_incomplete:
                        sources.pop(key, None)
                        paths.pop(key, None)
                record["request"] = request
                simulated = PHASES.index(record["phase"]) >= PHASES.index("simulated")
                if not simulated and request.get("allow_window_creation") is False:
                    raise ValueError("House shading recomputation requires allow_window_creation=true or unset; start a new task with that policy")
                if simulated:
                    if (not record["runs"] or not isinstance(record.get("output_guards"), dict)
                            or set(record["output_guards"]) != guard_keys):
                        raise ValueError("Completed native checkpoint lacks its recorded run/output evidence")
                    verify_house_receipt(store.workspace, record)
                if "variant" in record:
                    paths["native_variant"] = store._path(request["new_project"], variant_id(record["variant"]))
            else:
                if retry_simulation:
                    raise ValueError("retry_simulation requires resume=true")
                if paths["manifest"].exists() or any(store._belongs_to_project(p, request["new_project"]) for p in store._root().iterdir()):
                    raise FileExistsError("Working project/checkpoint namespace already exists; use a new project or explicit resume")
                preview = create_house_pv_scene(store, components,
                    project=(request["new_project"] if zero_template else request["source_project"]),
                    variant=("VC0" if zero_template else request["source_variant"]),
                    output_name=plan["scene_name"], house=request["house"],
                    layout=request["layout"], module_geometry=request.get("module_geometry"), dry_run=True,
                    string_layout=effective_string_layout, obstacles=request.get("obstacles"),
                    source_variant_bytes=(synth_payload["vc0_text"].encode("utf-8") if zero_template else None))
                if preview["status"] != "ready":
                    return {**result, "scene_preflight": preview, "issues": preview["issues"]}
                if paths["sfi"].exists():
                    raise FileExistsError("House SFI already exists; choose a new working project")
                run_stem = Path(request["new_project"]).stem + "_house_run01"
                if any(workspace_file(store.workspace, "Results", run_stem + "." + ext, "." + ext).exists()
                       for ext in (("csv", "pdf") if require_pdf else ("csv",))):
                    raise FileExistsError("House first-run outputs already exist; choose a new working project")
                record = {"schema": 1, "request": request, "phase": "initialized", "status": "ready",
                          "issues": [], "warnings": [*preview["warnings"], *((auto_layout_summary or {}).get("warnings") or ())], "runs": [], "guards": {},
                          "native_consumption_verified": False,
                          **({"scene_summary": plan["scene_summary"]} if plan.get("scene_summary") is not None else {}),
                          **({"projection_reports": plan["projection_reports"]} if plan.get("projection_reports") is not None else {}),
                          **({"wiring_fidelity": plan["wiring_fidelity"]} if plan.get("wiring_fidelity") is not None else {}),
                          **({"wiring_summary": plan["wiring_summary"]} if plan.get("wiring_summary") is not None else {}),
                          **({"auto_layout_summary": auto_layout_summary} if auto_layout_summary is not None else {}),
                          "artifacts": {key: str(paths[key]) for key in ("manifest", "working_project", "working_variant", "scene", "sfi")},
                          "plan": plan, "geometry": preview["geometry"]}
                record["guards"] = {key: fingerprint(path) for key, path in sources.items()}
            if dry_run or verbose:
                diagnostics = _house_audit(request, plan, auto_layout_summary, verbose=verbose)
            if inventory is not None:
                record["component_inventory"] = inventory.to_manifest_dict()
                record.update(compatibility_fields(inventory))
            for warning in (*calendar["warnings"], *(inventory.warnings if inventory is not None else ())):
                if warning not in record["warnings"]:
                    record["warnings"].append(warning)
            if weather_receipt is not None:
                record["weather_provenance"] = weather_receipt
                if weather_receipt["source_type"]:
                    record["weather_source"] = weather_receipt["source_type"]
            record["plan"] = plan
            record["roof_evidence"] = roof_evidence
            for _meta_key in ("design_digest", "scene_summary", "projection_reports", "wiring_fidelity", "wiring_summary"):
                if plan.get(_meta_key) is not None:
                    record[_meta_key] = plan[_meta_key]
            if engineering_diff is not None:
                record["engineering_diff"] = engineering_diff
            result = record
            position = lambda: PHASES.index(record["phase"])
            bindings = dict(sources)
            for phase, keys in (("project_created", ("working_project", "working_variant")),
                                ("scene_created", ("scene",)), ("prepared", ("sfi",)), ("native_saved", ("native_variant",))):
                if position() >= PHASES.index(phase):
                    bindings.update({key: paths[key] for key in keys})
            def unchanged():
                if inventory is not None and refs is not None:
                    checked_refs = refs
                    variant_path = paths.get("native_variant") or (paths["working_variant"] if "working_variant" in bindings else None)
                    if variant_path is not None:
                        checked_refs = model_references(store._read(variant_path))
                        if {key: item[1] for key, item in checked_refs.items()} != {key: item[1] for key, item in refs.items()}:
                            raise ValueError("The saved house variant changed its subarray component references")
                    verify_inventory(components, inventory, checked_refs)
                if set(bindings) != set(record["guards"]):
                    raise ValueError("Checkpoint input/artifact guards are incomplete or unexpected")
                if any(fingerprint(path) != record["guards"][key] for key, path in bindings.items()):
                    raise ValueError("A protected source or prepared artifact changed; no resume action was taken")
                if record.get("operation") == "engineering_house":
                    handoff = record.get("input_handoff")
                    if (type(record.get("schema_version")) is not int or record["schema_version"] != 1 or not isinstance(handoff, dict)
                            or not isinstance(handoff.get("saved"), dict) or not handoff["saved"]
                            or record.get("working_project") != request["new_project"]
                            or record.get("working_variant") != record.get("variant")
                            or record.get("year") != request["year"]
                            or handoff.get("input_snapshot", {}).get("variant_sha256") != record["guards"].get("native_variant")
                            or record.get("input_assets") != _engineering_assets(paths, plan, record["guards"])
                            or store.inspect_project(request["new_project"])["files"] != record.get("working_files")):
                        raise ValueError("Bound native-house inputs or complete working file set changed")
            def bind_engineering_inputs():
                if record.get("operation") == "engineering_house":
                    return
                # A legacy completed/attempted run cannot acquire a retrospective input handoff.
                if record["phase"] != "native_saved" or record["runs"]:
                    return
                if "input_handoff" in record or record.get("operation") is not None:
                    raise ValueError("Incomplete native-house binding cannot be replaced")
                from pvsyst_auto.engineering.comparison import build_project_handoff
                handoff = build_project_handoff(
                    store, project=request["new_project"], variant=record["variant"],
                    declarations=request.get("declarations"), required_declarations=ROOF_DECLARATIONS,
                )
                if handoff["status"] == "blocked" or not handoff.get("saved"):
                    raise ValueError("Saved native-house engineering handoff is blocked: " + str(handoff["issues"]))
                assets = _engineering_assets(paths, plan, record["guards"])
                database = [{"kind": item.kind, "name": item.filename, "resolution": "native_database_or_unavailable"}
                            for item in inventory.database_dependencies]
                record.update(operation="engineering_house", schema_version=1,
                    working_project=request["new_project"], working_variant=record["variant"], year=request["year"],
                    objective="原生住宅交付：" + request["variant_name"], nominal_dc_power_kw=plan["nominal_dc_kw"],
                    input_handoff=handoff, working_files=store.inspect_project(request["new_project"])["files"],
                    input_assets=assets, database_references=database,
                    changes=[{"field": "geometry", "before": None,
                        "after": {"scene_name": plan["scene_name"], "house_parts": plan["house_parts"],
                        "geometry": record["geometry"],
                        "pv_regions": record["geometry"].get("tables", [
                            {"name": item.get("name", "PV table"), "orientation_id": item.get("orientation_id", 1),
                             "module_total": item["module_rows"] * item["module_columns"]}
                            for item in plan["tables"]]),
                        "native_saved_verification": record.get("native_import", {}).get("verification", {})},
                        "reason": "将已声明住宅网格和PV区域原生导入、关联、校验并另存为新变体；保存验证单独保留。"}])
                version = record.get("native_import", {}).get("cli_version")
                if isinstance(version, str) and version:
                    record["cli_version"] = version
                _save(paths["manifest"], record)
            def stage(phase, keys=()):
                for key in keys:
                    bindings[key] = paths[key]
                    record["guards"][key] = fingerprint(paths[key])
                record.update(phase=phase, status="running", issues=[])
                _save(paths["manifest"], record)
            unchanged()
            if record.get("operation") == "engineering_house" and not roof_handoff_matches(store, record):
                raise ValueError("House declarations, missing inputs or review items differ from the saved design")
            if position() >= PHASES.index("scene_created"):
                recovered = read_house_pv_scene(components, plan["scene_name"])
                arguments = recovered.get("create_arguments", {})
                if (recovered.get("status") != "ready" or arguments.get("project") != request["new_project"]
                        or arguments.get("variant") != "VC0" or arguments.get("house") != house_profile(request["house"])
                        or arguments.get("layout") != request["layout"]
                        or arguments.get("string_layout") != effective_string_layout
                        or obstacle_profiles(arguments.get("obstacles")) != plan["obstacles"]):
                    raise ValueError("Stored scene does not recover the declared house/layout/source")
            if position() >= PHASES.index("native_saved"):
                _verify_new(paths["native_variant"], store._read(paths["working_variant"]),
                    plan["house_parts"], plan["pv_tables"], plan["source"]["module_total"],
                    **({"scene_context": {"house": house_profile(request["house"]),
                        "obstacles": plan["obstacles"], "tables": plan["tables"],
                        "modules": plan["modules"], "source": plan["source"]}}
                       if plan["source"].get("orientations") else {}),
                    shading_mode=plan["shading_mode"],
                    obstacle_gen_count=sum(1 for obs in plan["obstacles"] if obs["kind"] != "tree"),
                    obstacle_tree_count=sum(1 for obs in plan["obstacles"] if obs["kind"] == "tree"))
                roof_evidence["native_readback"] = read_roof_variant(
                    store, request["new_project"], record["variant"], roof_evidence,
                    record.get("native_import") or {}, effective_string_layout, roof_evidence.get("soiling"),
                    stored_geometry_preverified=True)
            if record["phase"] == "prepared":
                # This task creates only VC0; another VC may be an unrecorded native SaveAs.
                candidates = [variant_id(member) for member in cli.list_variants(request["new_project"])
                              if member.upper() != "VC0"]
                if candidates:
                    return response(
                        record, status="needs_attention", stage="native_save_reconciliation",
                        native_consumption_verified=False,
                        unrecorded_native_variants=[
                            {"variant": member, "file": str(store._path(request["new_project"], member))}
                            for member in candidates],
                        issues=["Unrecorded native variants exist; inspect them before resuming. "
                                "The bridge did not reopen, reimport or modify the checkpoint."])
            if dry_run or not confirm:
                return response(record, status="ready" if dry_run else "confirmation_required",
                                stage="preflight", resume=resume, native_consumption_verified=False)
            if not resume:
                if zero_template:
                    provision_services(store.workspace)
                _save(paths["manifest"], record, first=True)
            write_enabled = record["phase"] != "completed"
            if record["phase"] == "initialized":
                unchanged()
                if zero_template:
                    store.create_project(request["new_project"], synth_payload["prj_text"],
                                         {"VC0": synth_payload["vc0_text"]})
                else:
                    store.create_project(request["new_project"], store._read(paths["source_project"]).decode("utf-8-sig"),
                                         {"VC0": (working_vc0 if working_vc0 is not None else
                                                  store._read(paths["source_variant"]).decode("utf-8-sig"))})
                stage("project_created", ("working_project", "working_variant"))
            if record["phase"] == "project_created":
                created = create_house_pv_scene(store, components, project=request["new_project"], variant="VC0",
                    output_name=plan["scene_name"], house=request["house"], layout=request["layout"],
                    module_geometry=request.get("module_geometry"), dry_run=False,
                    string_layout=effective_string_layout,
                    obstacles=request.get("obstacles"))
                record["scene_creation"] = created
                if created["status"] != "created":
                    raise ValueError("House scene creation stopped: " + str(created["issues"]))
                stage("scene_created", ("scene",))
            if record["phase"] == "scene_created":
                variables = (list(VAR_GROUPS["shading"]) if plan["shading_mode"] == "module_layout"
                             else list(VAR_GROUPS["all_common"]) + ["viGlobShd"])
                variables = effect_variables(variables, {**request, "shading_mode":plan["shading_mode"]})
                build_sfi(paths["sfi"], [*variables, "viEOutInv", "viTArray"], "House native hourly results")
                stage("prepared", ("sfi",))
            if record["phase"] == "prepared":
                if record.get("native_import", {}).get("file"):
                    raise ValueError("An unverified native save artifact exists; inspect it instead of reimporting")
                unchanged()
                from pvsyst_auto.workflows.scene_import import import_house_pv_scene_native
                imported = import_house_pv_scene_native(store, components, plan["scene_name"],
                                                        request["variant_name"], dry_run=False, confirm=True,
                                                        shading_mode=plan["shading_mode"])
                record["native_import"] = imported
                _save(paths["manifest"], record)
                if (imported["status"] != "native_variant_created"
                        or not imported.get("stored_geometry_verified")):
                    raise ValueError("Native headless house import stopped before a verified stored variant: "
                                     + str(imported.get("issues")))
                if (plan["shading_mode"] == "module_layout"
                        and imported.get("stored_module_layout_verified") is not True):
                    raise ValueError("Native headless module-layout import lacks stored layout verification")
                # STORED ONLY: PVsyst has not loaded or consumed this variant. imported /
                # native_geometry_verified / native_reload_verified stay false; consumption is
                # proven only by the later explicit CLI simulation on this new variant.
                record["variant"] = variant_id(imported["variant"])
                paths["native_variant"] = store._path(request["new_project"], record["variant"])
                record["artifacts"]["native_variant"] = str(paths["native_variant"])
                roof_evidence["native_readback"] = read_roof_variant(
                    store, request["new_project"], record["variant"], roof_evidence, imported,
                    effective_string_layout, roof_evidence.get("soiling"))
                stage("native_saved", ("native_variant",))
            ran_simulation = False
            if record["phase"] == "native_saved":
                unchanged()
                if terminal:
                    verify_saved_limit(store, request["new_project"], record["variant"], terminal)
                    record["inverter_terminal"] = terminal
                bind_engineering_inputs()
                if record["runs"] and not retry_simulation:
                    raise ValueError("Previous simulation attempt is retained; explicit retry_simulation=true creates new outputs")
                number = len(record["runs"]) + 1
                stem = Path(request["new_project"]).stem + f"_house_run{number:02d}"
                csv_path = workspace_file(store.workspace, "Results", stem + ".csv", ".csv")
                pdf_path = workspace_file(store.workspace, "Results", stem + ".pdf", ".pdf")
                if csv_path.exists() or (require_pdf and pdf_path.exists()):
                    raise FileExistsError("Simulation outputs already exist; no native overwrite/retry")
                if simulation_preflight is not None and (error := simulation_preflight()) is not None:
                    raise ValueError(error)
                attempt = {"number": number, "status": "running", "csv": csv_path.name}
                if require_pdf:
                    attempt["pdf"] = pdf_path.name
                record["runs"].append(attempt)
                _save(paths["manifest"], record)
                run = cli.run_simulation(request["new_project"], record["variant"], sfi=paths["sfi"],
                    out_csv=csv_path, report_pdf=pdf_path if require_pdf else None, site=paths["site"],
                    met=paths["met"], time_step="hour",
                    start_date=None if generic_reference else f"{request['year']}.01.01",
                    end_date=None if generic_reference else f"{request['year']}.12.31",
                    report_language="en" if require_pdf else None,
                    report_pages=request.get("report_pages") if require_pdf else None,
                    recompute_shading=True, log_level=3,
                    allow_window_creation=request.get("allow_window_creation"))
                attempt.update(status="returned", native=run)
                verify_house_receipt(store.workspace, record)
                record["output_guards"] = {"csv": fingerprint(csv_path)}
                if require_pdf:
                    record["output_guards"]["pdf"] = fingerprint(pdf_path)
                ran_simulation = True
                stage("simulated")
            if position() >= PHASES.index("simulated"):
                unchanged()
                if terminal:
                    verify_saved_limit(store, request["new_project"], record["variant"], terminal)
                    if terminal != record.get("inverter_terminal"):
                        raise ValueError("Saved roof inverter control differs from the requested limit")
                attempt = record["runs"][-1]
                number = len(record["runs"])
                stem = Path(request["new_project"]).stem + f"_house_run{number:02d}"
                csv_path = workspace_file(store.workspace, "Results", stem + ".csv", ".csv")
                pdf_path = workspace_file(store.workspace, "Results", stem + ".pdf", ".pdf")
                if not ran_simulation:
                    current_guards = {"csv": fingerprint(csv_path)}
                    if require_pdf:
                        current_guards["pdf"] = fingerprint(pdf_path)
                    if current_guards != record["output_guards"]:
                        raise ValueError("Recorded native outputs changed or do not match this task attempt")
                verified = _annual(csv_path, pdf_path, request, plan, record["variant"], require_pdf=require_pdf,
                                   **({"generic_reference": True} if generic_reference else {}))
                hourly_outputs = verified.pop("native_roof_hourly_outputs")
                roof_evidence["native_readback"].update(cli_consumed=True, hourly_outputs=hourly_outputs)
                diag_needs_review = record_effects(record, csv_path, {**request, 'shading_mode':plan['shading_mode']}, saved_variant=(store, request['new_project'], record['variant']))
                record.update(verified, native_consumption_verified=True,
                               status="needs_review" if (attempt["native"]["warnings"] or verified["metrics"]["diagnostic_flags"]
                                   or record.get("input_handoff", {}).get("status") == "needs_review"
                                   or roof_evidence["module_mapping"]["summary"]["contact_module_count"]
                                   or inventory.retrospective_evidence_incomplete
                                   or diag_needs_review or (verified.get('diagnostics') or {}).get('needs_review')) else "completed",
                              phase="completed", stage="completed")
                if request.get("purpose") == "as_built":
                    ledger = build_loss_provenance(request, purpose="as_built", flow="rooftop", metrics=verified["metrics"])
                    if ledger["as_built_loss_confirmation_required"]:
                        record["status"] = "needs_review"
                        warning = "Confirm as-built loss assumptions before relying on the modeled yield."
                        if warning not in record["warnings"]:
                            record["warnings"].append(warning)
                record["artifacts"].update(csv=str(csv_path))
                observe_design(request, record, store, record, house=True)
                if require_pdf:
                    record["artifacts"]["pdf"] = str(pdf_path)
                if record.get("operation") == "engineering_house":
                    record["result_files"] = dict(record["output_guards"])
                if write_enabled:
                    _save(paths["manifest"], record)
            return response(record)
        except _PatchBlockedError as exc:
            result.update(
                status="blocked",
                stage="patch",
                native_consumption_verified=False,
                modeling_diagnostics=exc.diagnostics,
                **({"design_digest": exc.design_digest} if exc.design_digest is not None else {}),
            )
            result.setdefault("issues", []).append(str(exc))
            return response(result)
        except _WiringBlockedError as exc:
            result.update(
                status="blocked",
                stage="wiring",
                native_consumption_verified=False,
                modeling_diagnostics=exc.diagnostics,
                advisory_wiring=exc.advisory_wiring,
                scene_summary=exc.scene_summary,
                projection_reports=exc.projection_reports,
            )
            result.setdefault("issues", []).append(str(exc))
            return response(result)
        except (OSError, ValueError, RuntimeError, KeyError, StopIteration, TypeError, subprocess.TimeoutExpired) as exc:
            # A later native readback failure still requires normal checkpoint recovery.
            if isinstance(exc, SceneValidationError) and not write_enabled:
                issue = {"field": exc.source_path, "object_name": exc.object_name, "reason": exc.reason,
                         "message": str(exc), "topology": exc.to_dict()}
                return response(result, status="blocked", stage="scene_topology",
                                native_consumption_verified=False, issues=[issue])
            if attempt is not None and attempt.get("status") == "running":
                attempt["status"] = "failed"
            result.update(status="needs_attention" if write_enabled else "blocked", stage="stopped",
                          native_consumption_verified=False)
            result.setdefault("issues", []).append(str(exc))
            if mapping := getattr(exc, "roof_module_mapping", None):
                result["roof_evidence"] = {"module_mapping": mapping}
            from pvsyst_auto.native.error_diagnosis import diagnose_pvsyst_cli_error
            if diag := (getattr(exc, "diagnosis", None) or diagnose_pvsyst_cli_error(str(exc), getattr(exc, "diagnostics", None))):
                result["cli_error_diagnosis"] = diag
            if launch_diag := getattr(exc, "launch_diagnostics", None):
                result["cli_launch_diagnostics"] = launch_diag
            result["recovery"] = "Keep all artifacts. Resume identical request after resolving the reported input/window issue; never reopen/reimport an unverified partial native save. Native retry needs explicit consent and new output names."
            if write_enabled and paths is not None and paths["manifest"].is_file() and record is not None:
                _save(paths["manifest"], record)
            return response(result)
        except BaseException as exc:
            # An unanticipated error must not leave a written checkpoint "running"; it then propagates.
            if attempt is not None and attempt.get("status") == "running":
                attempt["status"] = "failed"
            if write_enabled and paths is not None and record is not None:
                record.update(status="needs_attention", stage="stopped", native_consumption_verified=False)
                try:
                    record.setdefault("issues", []).append(f"{type(exc).__name__}: {exc}")
                    if paths["manifest"].is_file():
                        _save(paths["manifest"], record)
                except Exception:
                    pass  # a failed save must not replace the original error
            raise

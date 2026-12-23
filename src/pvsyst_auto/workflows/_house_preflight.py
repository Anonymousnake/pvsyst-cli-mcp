"""Read-only house planning, surface validation and response-only roof diagnostics."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re

from pvsyst_auto.modeling.diagnostics import BACKEND_UNSUPPORTED, ModelingDiagnostic
from pvsyst_auto.modeling.patch import compute_house_design_digest
from pvsyst_auto.modeling.projectors import evaluate_projections
from pvsyst_auto.modeling.scene import build_scene_from_house, scene_summary
from pvsyst_auto.modeling.wiring import build_advisory_wiring, solve_shade_aware_string_layout
from pvsyst_auto.native.cli import validate_report_pages
from pvsyst_auto.project.paths import (
    assert_no_pending_synthetic_bootstrap, is_reparse_point, safe_filename, variant_id, workspace_file,
)
from pvsyst_auto.project.synthesize import synthesize_house_source
from pvsyst_auto.pvobject import objects
from pvsyst_auto.results import fingerprint
from pvsyst_auto.scene._roof_audit import build_roof_coordinate_audit
from pvsyst_auto.scene._surface_topology import validate_scene_surfaces
from pvsyst_auto.scene.author import check_tables, house_profile, obstacle_profiles, table_profiles
from pvsyst_auto.scene.mapping import source_string_ranges
from pvsyst_auto.scene.native_records import _source_snapshot, _source_snapshot_bytes
from pvsyst_auto.weather._native_validation import native_load_blockers
from pvsyst_auto.weather.preparation import inspect_met_calendar
from pvsyst_auto.workflows._house_assets import build_inventory, model_references
from pvsyst_auto.workflows._simulation_weather import reject_known_bad_met
from pvsyst_auto.workflows.house_evidence import prepare_roof_losses, roof_plan_evidence
from pvsyst_auto.workflows.house_mapping import build_roof_module_evidence, roof_module_export_summary


class _WiringBlockedError(ValueError):
    """Structured refusal when shade_aware_native cannot be applied without degrading."""

    def __init__(self, message, *, diagnostics, advisory_wiring, scene_info, projections):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.advisory_wiring = advisory_wiring
        self.scene_summary = scene_info
        self.projection_reports = projections


def _manifest_section(obj: dict, key: str) -> dict:
    child = obj.get(key, {})
    if not isinstance(child, dict):
        raise ValueError(f"Weather manifest {key} must be an object")
    return child


def _extract_manifest_asset_names(data: dict, role: str) -> tuple[list[str], dict]:
    """Collect and validate all declared SIT or MET filenames from a weather manifest."""
    ext = ".MET" if role == "met" else ".SIT"
    aliases = ("met_name",) if role == "met" else ("sit_name", "site_name")
    created = _manifest_section(data, "created_files")
    artifacts = _manifest_section(data, "artifacts")
    outputs = _manifest_section(data, "outputs")
    req_sec = _manifest_section(data, "request")
    asset = _manifest_section(created, role) if role in created else {}
    raw_names: list[tuple[object, bool]] = []
    if role in created:
        if "name" not in asset:
            raise ValueError(f"Weather manifest created_files.{role} is missing 'name'")
        raw_names.append((asset["name"], False))
    if role in artifacts:
        raw_names.append((artifacts[role], True))
    if role in outputs:
        out_val = outputs[role]
        if isinstance(out_val, dict):
            if "name" not in out_val:
                raise ValueError(f"Weather manifest outputs.{role} is missing 'name'")
            raw_names.append((out_val["name"], False))
        else:
            raw_names.append((out_val, True))
    for alias in aliases:
        if alias in outputs:
            raw_names.append((outputs[alias], False))
        if alias in data:
            raw_names.append((data[alias], False))
        if alias in req_sec and req_sec[alias] is not None:
            raw_names.append((req_sec[alias], False))
    names: list[str] = []
    for raw_val, allow_path in raw_names:
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ValueError(f"Weather manifest {role.upper()} filename must be a non-empty {ext} string")
        candidate = Path(raw_val.replace("\\", "/")).name if allow_path else raw_val
        safe_filename(candidate, ext)
        names.append(candidate)
    if len({item.casefold() for item in names}) > 1:
        raise ValueError(f"Weather manifest declares conflicting {role.upper()} names: {', '.join(names)}")
    return names, asset


def _load_house_weather_manifest(store, name, *, expected_year=None, reparse_check=is_reparse_point):
    """Read and validate a prepared workspace Results/*_weather.json manifest."""
    path = workspace_file(store.workspace, "Results", name, ".json")
    folder = Path(store.workspace) / "Results"
    if reparse_check(folder) or reparse_check(folder / name):
        raise ValueError("Linked weather manifest or Results directory is not allowed")
    if not path.is_file():
        raise ValueError(f"Weather manifest not found: {name}")
    with path.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("Weather manifest exceeds 256 KiB")
    try:
        data = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Weather manifest is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("Weather manifest must contain a JSON object")
    if (
        ("raw_preserved" in data or name.casefold().endswith("_acquisition.json"))
        and "conversion" not in data
        and "source_preserved" not in data
    ):
        raise ValueError(
            f"Weather manifest {name} is a raw acquisition manifest, not a prepared *_weather.json manifest; "
            "run pvsyst_prepare_weather (or pvsyst_acquire_weather with prepare=true) and pass its *_weather.json manifest"
        )
    if (
        data.get("status") not in (None, "prepared", "needs_review")
        or data.get("source_preserved") is False
        or data.get("dry_run") is True
        or data.get("conversion_status") not in (None, "succeeded")
        or data.get("met_declarations_status") not in (None, "valid")
    ):
        raise ValueError("Weather manifest does not describe prepared, unchanged weather")
    if (conversion := data.get("conversion")) is not None:
        if not isinstance(conversion, dict):
            raise ValueError("Weather manifest conversion must be an object")
        conv_warnings = conversion.get("warnings", [])
        conv_diag = conversion.get("diagnostics", "")
        if (
            not isinstance(conv_warnings, list)
            or any(not isinstance(item, str) for item in conv_warnings)
            or not isinstance(conv_diag, str)
        ):
            raise ValueError("Weather manifest conversion requires string diagnostics and string warnings")
        if blockers := native_load_blockers({"warnings": conv_warnings, "diagnostics": conv_diag}):
            raise ValueError("Weather manifest blocked by a native MET load error: " + " ".join(blockers))
    if raw_blockers := data.get("native_met_load_blockers"):
        if not isinstance(raw_blockers, list):
            raise ValueError("Weather manifest native_met_load_blockers must be a list")
        raise ValueError("Weather manifest blocked by a native MET load error: " + " ".join(str(b) for b in raw_blockers))
    manifest_year = data.get("year")
    if manifest_year is not None:
        if type(manifest_year) is not int:
            raise ValueError("Weather manifest year must be an integer")
        if expected_year is not None and manifest_year != expected_year and manifest_year != 1990:
            raise ValueError(
                f"Weather manifest {name} was prepared for year {manifest_year}, "
                f"which differs from requested year {expected_year}"
            )
    met_names, met_asset = _extract_manifest_asset_names(data, "met")
    sit_names, sit_asset = _extract_manifest_asset_names(data, "sit")
    if not met_names:
        raise ValueError("Weather manifest does not identify its MET")
    return path, data, {
        "met": met_names[0], "met_asset": met_asset,
        "sit": sit_names[0] if sit_names else None, "sit_asset": sit_asset,
    }


def _verify_manifest_asset_digest(store, role: str, actual: str, asset: dict) -> None:
    if "sha256" not in asset:
        return
    folder = "Meteo" if role == "met" else "Sites"
    target = workspace_file(store.workspace, folder, actual, "." + role)
    if not target.is_file():
        raise ValueError(f"Weather manifest {role.upper()} file not found: {actual}")
    if asset["sha256"] != fingerprint(target):
        raise ValueError(f"Weather manifest {role.upper()} digest differs from house input")


def _is_omitted_text(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def resolve_house_weather_inputs(store, request, *, reparse_check=is_reparse_point):
    """Fill omitted zero-template site_name/met_name from a validated prepared weather manifest."""
    if not isinstance(request, dict):
        return request
    if request.get("source_project") is not None or request.get("source_variant") is not None:
        return request
    wname = request.get("weather_manifest_name")
    if wname is None:
        return request
    raw_site, raw_met = request.get("site_name"), request.get("met_name")
    need_site, need_met = _is_omitted_text(raw_site), _is_omitted_text(raw_met)
    if not need_site and not isinstance(raw_site, str):
        raise ValueError("site_name must be a non-empty string")
    if not need_met and not isinstance(raw_met, str):
        raise ValueError("met_name must be a non-empty string")
    req_year = request.get("year") if type(request.get("year")) is int else None
    _, _, info = _load_house_weather_manifest(store, wname, expected_year=req_year, reparse_check=reparse_check)
    if need_site and not info["sit"]:
        raise ValueError(
            f"Weather manifest {wname} does not identify its SIT (.SIT); "
            "pass a prepared *_weather.json manifest or explicit site_name"
        )
    if not need_site and info["sit"] and info["sit"].casefold() != raw_site.casefold():
        raise ValueError(f"Weather manifest SIT differs from house input {raw_site}")
    if not need_met and info["met"].casefold() != raw_met.casefold():
        raise ValueError(f"Weather manifest MET differs from house input {raw_met}")
    resolved_site = info["sit"] if need_site else raw_site
    resolved_met = info["met"] if need_met else raw_met
    _verify_manifest_asset_digest(store, "sit", resolved_site, info["sit_asset"])
    _verify_manifest_asset_digest(store, "met", resolved_met, info["met_asset"])
    if not need_site and not need_met:
        return request
    out = dict(request)
    out["site_name"] = resolved_site
    out["met_name"] = resolved_met
    return out


def _check_request_surfaces(request):
    """Keep the original vertex indices and coordinates, before packing or rounding."""
    house, obstacles = request.get("house"), request.get("obstacles")
    if house is not None and not isinstance(house, dict):
        raise ValueError("house must be an object")
    if obstacles is not None and (not isinstance(obstacles, list) or not all(isinstance(o, dict) for o in obstacles)):
        raise ValueError("obstacles must be a list of objects")
    validate_scene_surfaces(house, obstacles)


def _house_audit(request, plan, auto_layout_summary, *, verbose):
    """Use the actual source anchor and hydrated geometry; never augment the saved plan."""
    frame, audit = build_roof_coordinate_audit(
        house=house_profile(request["house"]), layout={"tables": plan["tables"]},
        obstacles=plan["obstacles"], source_azimuth_deg=plan["source"]["azimuth_deg"],
        auto_layout_transform=(auto_layout_summary or {}).get("coordinate_transform"),
        verbose=verbose,
    )
    return {"coordinate_frame": frame, "geometry_audit": audit}


def _prepare(store, components, request, *, resume=False, auto_layout_summary=None):
    _check_request_surfaces(request)
    has_source_project = request.get("source_project") is not None
    has_source_variant = request.get("source_variant") is not None
    if has_source_project != has_source_variant:
        raise ValueError("Provide both source_project and source_variant, or omit both for zero-template synthesis")
    zero_template = not has_source_project
    if (
        zero_template
        and request.get("weather_manifest_name") is not None
        and (_is_omitted_text(request.get("site_name")) or _is_omitted_text(request.get("met_name")))
    ):
        request = resolve_house_weather_inputs(store, request)
    target = request["new_project"]
    store._validate_display_name(request["variant_name"], "variant_name")
    year = request["year"]
    if type(year) is not int or not 1969 <= year <= 2068:
        raise ValueError("Use an explicit year in 1969..2068")
    validate_report_pages(request.get("report_pages"))
    prefix = Path(target).stem + "_house"
    scene_name = safe_filename(prefix + ".pvc2", ".pvc2")
    paths = {"working_project": store._path(target), "working_variant": store._path(target, "VC0"),
             "scene": workspace_file(store.workspace, "UserData", scene_name, ".pvc2"),
             "sfi": workspace_file(store.workspace, "Models", prefix + ".SFI", ".sfi"),
             "manifest": workspace_file(store.workspace, "Results", prefix + "_task.json", ".json")}

    entries = request["layout"].get("tables") if isinstance(request["layout"], dict) else None
    orientation_ids = ([item.get("orientation_id") for item in entries]
                       if isinstance(entries, list)
                       and all(isinstance(item, dict) and type(item.get("orientation_id")) is int
                               for item in entries) else [])
    grouped = (bool(orientation_ids) and all(identifier >= 1 for identifier in orientation_ids)
               and (len(set(orientation_ids)) >= 2
                    or any(item.get("source_subarray_id") is not None for item in entries)))

    synth_payload = None
    if not zero_template:
        assert_no_pending_synthetic_bootstrap(store, request["source_project"])
    if zero_template:
        for index, orient in enumerate(request.get("orientations") or ()):
            if isinstance(orient, dict) and orient.get("base_slope_deg") is not None:
                slope = orient["base_slope_deg"]
                if not isinstance(slope, bool) and isinstance(slope, (int, float)) and slope != 0:
                    raise ValueError(
                        f"orientations[{index}].base_slope_deg must be 0 for headless house tasks "
                        "(headless 3D PV tables emit BaseSlope=0.0)"
                    )
        eb = request.get("electrical_basis")
        synth = synthesize_house_source(store, components, request,
                                       **({"electrical_basis": eb} if eb is not None else {}))
        synth_payload = {"prj_text": synth["prj_text"], "vc0_text": synth["vc0_text"]}
        source_bytes = synth["vc0_text"].encode("utf-8")
        _, lines = store._text(source_bytes)
        project_text = synth["prj_text"].lstrip("\ufeff")
        snap = _source_snapshot_bytes(
            store, components, source_bytes, request.get("module_geometry"),
            allow_groups=grouped or len(synth["subarrays"]) > 1, layout=request.get("layout"),
        )
        inherited_parameters = {"synthesized": True, "orientations": synth["orientations"], "subarrays": synth["subarrays"]}
    else:
        project, variant = request["source_project"], variant_id(request["source_variant"])
        store._check_project(project)
        if project.casefold() == target.casefold():
            raise ValueError("The working project must be new, not the source project")
        paths.update(source_project=store._path(project), source_variant=store._path(project, variant))
        source_bytes = store._read(paths["source_variant"])
        _, lines = store._text(source_bytes)
        project_text = store._read(paths["source_project"]).decode("utf-8-sig")
        snap = _source_snapshot(store, components, project, variant, request.get("module_geometry"),
                                **({"allow_groups": True} if grouped else {}), layout=request.get("layout"))
        inherited_parameters = store.inspect_parameters(project, variant)
    # A heterogeneous per-source PAN set is carried by the typed per-table geometry forwarded
    # through ``layout`` into resolve_source_geometry; the headless builder consumes it per owner
    # instead of collapsing to the first PAN.
    source_groups = snap["source"].get("orientations") or []
    source_site = store._embedded_reference(lines, "PVObject_SiteSimul=pvSite", "End of PVObject pvSite")
    source_met = store._embedded_reference(lines, "PVObject_MeteoSimul=pvMeteo", "End of PVObject pvMeteo")
    project_root = objects(project_text)[0]
    project_site = store._embedded_reference(project_text.splitlines(), "PVObject_SitePrj=pvSite", "End of PVObject pvSite")
    met = re.findall(r"(?m)^[ \t]*MeteoFileName=([^\r\n]+)", project_text)
    if not source_site or not source_met or source_site != project_site or met != [source_met]:
        raise ValueError("Source PRJ and selected VC must already bind the same explicit workspace SIT/MET")
    paths.update(site=workspace_file(store.workspace, "Sites", source_site, ".sit"),
                 met=workspace_file(store.workspace, "Meteo", source_met, ".met"))
    if not paths["site"].is_file() or not paths["met"].is_file():
        raise ValueError("Source SIT/MET must exist in the workspace")
    try:
        calendar = inspect_met_calendar(paths["met"], year)
    except OSError:
        calendar = {"requested_year": year, "coverage": "unverified", "declarations": {}, "issues": [],
                    "warnings": ["Native MET calendar could not be read; annual coverage remains unverified"]}
    reject_known_bad_met(store.workspace, paths["met"].name)
    if calendar["issues"]:
        raise ValueError(" ".join(calendar["issues"]))
    refs = model_references(source_bytes)
    inventory = build_inventory(components, refs)
    if zero_template and request.get("subarrays") and auto_layout_summary is None:
        # Use synthesis-normalized circuit counts for caller-drawn roofs, too.
        from dataclasses import replace
        from pvsyst_auto.workflows.house_auto import _roof_electrical_options, verify_explicit_roof_subarrays
        circuit = {}
        verify_explicit_roof_subarrays(store, components, request, synth["subarrays"], None, circuit,
                                       _roof_electrical_options(request), check_series=False)
        if circuit.get("warnings"):
            inventory = replace(inventory, warnings=(*inventory.warnings, *circuit["warnings"]))
    component_libraries, reference_names = {}, {}
    for kind in ("PAN", "OND"):
        names = sorted(name for (candidate, _), (name, _) in refs.items() if candidate == kind)
        reference_names[kind] = names[0] if len(names) == 1 else names
        if len(names) == 1 and (assets := inventory.by_kind(kind)):
            paths[kind.lower()] = Path(assets[0].source_path)
            component_libraries[kind] = assets[0].library
    pocket = house_profile(request["house"])
    if pocket["kind"] != "mesh":
        raise ValueError("The house task requires a complete AI/caller-authored mesh house")
    obstacles = obstacle_profiles(request.get("obstacles"), existing_names=[m["name"] for m in pocket["meshes"]])
    # Six-decimal serialization can weld previously distinct vertices. Mirror
    # the authoring gate even on resume, where no scene preview is produced.
    specs = [o["spec"] for o in obstacles]
    if pocket != request["house"] or any(
            spec["kind"] == "mesh" and spec != raw for spec, raw in zip(specs, request.get("obstacles") or ())):
        validate_scene_surfaces(pocket, specs)
    tables = table_profiles(request["layout"], pocket, snap["modules"], snap["source"])
    if zero_template and source_groups:
        for entry, table in zip(entries, tables):
            geometry = table.get("module_geometry", snap["modules"])
            if entry.get("module_geometry") is None and any(
                    geometry[axis] != snap["modules"][axis] for axis in ("width_m", "length_m")):
                raise ValueError(f"Table {table['name']} uses a different PAN size. Set layout.tables[].module_geometry.")
    check_tables(pocket, tables)
    mode = request.get("shading_mode", "linear")
    if mode not in ("linear", "module_layout"):
        raise ValueError("shading_mode must be linear or module_layout")
    wiring_mode = request.get("wiring_mode") or "existing"
    if wiring_mode not in ("existing", "shade_aware_native"):
        raise ValueError("wiring_mode must be existing or shade_aware_native")
    binding = request.get("string_layout")
    unified_scene = build_scene_from_house(pocket, tables, obstacles, snap["source"], snap["modules"])
    scene_info = scene_summary(unified_scene)
    effective_binding = binding
    wiring_summary = None
    wiring_fidelity = (
        "explicit_module_layout"
        if binding is not None
        else ("implicit_module_layout" if mode == "module_layout" else "linear_shading")
    )
    if wiring_mode == "shade_aware_native":
        def _refuse_wiring(reason: str, suggestion: str) -> None:
            full_msg = f"{reason} {suggestion}".strip()
            diag = ModelingDiagnostic(BACKEND_UNSUPPORTED, "wiring_mode", full_msg).to_dict()
            advisory = build_advisory_wiring(unified_scene, reason=reason)
            projs = evaluate_projections(
                unified_scene, shading_mode=mode, wiring_mode=wiring_mode, has_string_layout=False
            )
            raise _WiringBlockedError(
                full_msg,
                diagnostics=[diag],
                advisory_wiring=advisory,
                scene_info=scene_info,
                projections=projs,
            )

        if binding is not None:
            _refuse_wiring(
                "wiring_mode='shade_aware_native' cannot be combined with an explicit string_layout.",
                "Omit string_layout to let the solver generate shade-aware wiring, or set wiring_mode='existing'.",
            )
        if mode != "module_layout":
            _refuse_wiring(
                "wiring_mode='shade_aware_native' requires shading_mode='module_layout'; "
                "refusing to silently degrade to linear shading.",
                "Set shading_mode='module_layout' to write exact per-cell wiring into PVsyst pvModuleLayout, "
                "or review advisory_wiring for manual planning.",
            )
        try:
            str_ranges = source_string_ranges(objects(source_bytes.decode("utf-8-sig")))
            from pvsyst_auto.modeling.wiring import check_native_wiring_compatibility
            incompat = check_native_wiring_compatibility(unified_scene, str_ranges)
            if incompat:
                sample = ", ".join(
                    f"{item['table']}({item['module_count']} mods vs NModSerie={item['n_mod_serie']})"
                    for item in incompat[:6]
                )
                more = f" (+{len(incompat) - 6} more)" if len(incompat) > 6 else ""
                _refuse_wiring(
                    f"Shade-aware native wiring requires whole-string tables, but {len(incompat)} table(s) "
                    f"are not multiples of NModSerie: {sample}{more}.",
                    "Set wiring_mode='existing' to preserve auto_layout's cross-table module_layout strings, "
                    "or adjust table widths to multiples of NModSerie.",
                )
            effective_binding, wiring_summary = solve_shade_aware_string_layout(unified_scene, str_ranges)
            wiring_fidelity = "exact_module_layout"
        except _WiringBlockedError:
            raise
        except ValueError as exc:
            _refuse_wiring(
                f"Shade-aware native wiring is not supported for this rooftop layout: {exc}",
                "Ensure each PV table holds an exact multiple of NModSerie modules on fixed planes, "
                "or set wiring_mode='existing' / review advisory_wiring.",
            )
    elif binding is not None and mode != "module_layout":
        raise ValueError("An explicit string_layout requires shading_mode='module_layout'")
    from pvsyst_auto.scene.native_records import _support_gate
    routes = (request.get("roof_evidence") or {}).get("string_routes") or []
    def module_evidence():
        basis = ("shade_aware_generated" if wiring_mode == "shade_aware_native" else
                 "auto_layout_generated" if auto_layout_summary is not None else "caller_declared")
        return build_roof_module_evidence(unified_scene, effective_binding,
                                          source_string_ranges(objects(source_bytes.decode("utf-8-sig"))),
                                          mode=mode, wiring_basis=basis, routes=routes)
    try:
        _support_gate(snap["source"], tables, source_bytes.decode("utf-8-sig"), mode,
                      string_layout=effective_binding, check_spacing=not resume)
    except ValueError as exc:
        if wiring_mode == "shade_aware_native":
            full_msg = (
                f"Native PVsyst Module Layout gate rejected this layout: {exc}. "
                "Adjust table/subarray configuration to satisfy PVsyst pvModuleLayout rules, or review advisory_wiring."
            )
            diag = ModelingDiagnostic(BACKEND_UNSUPPORTED, "wiring_mode", full_msg).to_dict()
            raise _WiringBlockedError(
                full_msg,
                diagnostics=[diag],
                advisory_wiring=build_advisory_wiring(unified_scene, reason=str(exc)),
                scene_info=scene_info,
                projections=evaluate_projections(
                    unified_scene, shading_mode=mode, wiring_mode=wiring_mode, has_string_layout=False
                ),
            ) from exc
        if effective_binding is not None:
            exc.roof_module_mapping = module_evidence()
        raise
    projections = evaluate_projections(
        unified_scene,
        shading_mode=mode,
        wiring_mode=wiring_mode,
        has_string_layout=(effective_binding is not None),
    )
    site_blocks = objects(store._read(paths["site"]).decode("utf-8-sig"))
    if len(site_blocks) != 1 or site_blocks[0].object_type != "pvSite" or any(
            float(site_blocks[0].one(field)[1]) != snap["source"]["site"][field.lower()]
            for field in ("Latitude", "Longitude", "Altitude")):
        raise ValueError("Bound SIT coordinates differ from the source scene site")
    if source_groups:
        # Declaration-level nameplate inventory: each source group's own module count times its
        # own resolved nominal power. This is not an electrical/MPPT allocation and never reuses
        # the first PAN; resolve_source_geometry already refused any group without geometry.
        nominal = 0.0
        for group in source_groups:
            geometry = group.get("module_geometry")
            if not isinstance(geometry, dict) or "nom_power" not in geometry:
                raise ValueError("Source orientation %d has no resolved nominal module power; "
                                 "declare its per-source module geometry" % group["id"])
            nominal += geometry["nom_power"] * group["module_total"] / 1000
    else:
        nominal = snap["modules"]["nom_power"] * snap["source"]["module_total"] / 1000
    if not math.isfinite(nominal) or nominal <= 0:
        raise ValueError("Source nameplate capacity is not finite and positive")
    design_digest = compute_house_design_digest(request, {
        "obstacles": obstacles,
        "shading_mode": mode,
        "wiring_mode": wiring_mode,
        "component_references": reference_names,
        "nominal_dc_kw": nominal,
    })
    evidence = roof_plan_evidence(unified_scene, tables, snap["modules"], request,
                                  effective_binding, projections, auto_layout_summary)
    evidence["module_mapping"] = mapping = module_evidence()
    if routes:
        if effective_binding is None:
            mapping["issues"].append({"code": "route_requires_preflight_module_membership"})
            mapping["summary"]["issue_count"] = len(mapping["issues"])
        if mapping["issues"]:
            error = ValueError("Roof string route declarations conflict with the module map or lack preflight membership")
            error.roof_module_mapping = mapping
            raise error
    evidence["module_mapping_export"] = roof_module_export_summary(mapping, paths["manifest"])
    # The legacy export label duplicates roof_evidence.frame.axes. Reserve
    # coordinate_frame for the public audit, including on checkpoint resume.
    evidence["module_mapping_export"].pop("coordinate_frame", None)
    working_vc0, design_digest = prepare_roof_losses(store, lines, request, evidence, design_digest)
    if synth_payload is not None and working_vc0 is not None:
        synth_payload["vc0_text"] = working_vc0
    plan = {"site": source_site, "met": source_met, "meteo_calendar": calendar, "scene_name": scene_name,
            "synthesized": zero_template,
            "design_digest": design_digest,
            "nominal_dc_kw": nominal, "shading_mode": mode,
            "wiring_mode": wiring_mode, "wiring_fidelity": wiring_fidelity,
            **({"wiring_summary": wiring_summary} if wiring_summary is not None else {}),
            "scene_summary": scene_info, "projection_reports": projections,
            "_effective_string_layout": effective_binding,
            "_roof_evidence": evidence, "_working_vc0": working_vc0,
            "_component_inventory": inventory, "_component_refs": refs,
            "house_parts": len(pocket["meshes"]), "pv_tables": len(tables),
            "obstacles": obstacles,
            "obstacle_count": len(obstacles),
            "source": snap["source"], "modules": snap["modules"],
            "tables": tables, "component_libraries": component_libraries,
            "component_references": reference_names,
            "inherited_parameters": inherited_parameters,
            "inherited_project_parameters": {key: project_root.one(key)[1]
                for key in ("DesignTempMin", "TempOper", "TempOperMin", "TempOperMax", "TranspositionAlgorithm", "ACLossesRef")
                if key in project_root.fields}}
    if synth_payload is not None:
        plan["_synthesized_files"] = synth_payload
    return paths, plan

"""Preflight and publish a verified house and PV scene as a new variant."""
from pvsyst_auto.scene.native_records import (
    MAX_TABLES, MAX_TABLES_SINGLE, _prepare_source, _support_gate, _fail, _next_variant_id,
    assemble_variant, build_module_layout, build_pvshading, verify_generated,
)
from pvsyst_auto.project.paths import publish_new
from pvsyst_auto.pvobject import replace_value
from pvsyst_auto.scene.reader import read_house_pv_scene

def _preflight(store, components, scene_name, shading_mode, string_layout=None):
    scene = read_house_pv_scene(components, scene_name)
    if scene.get("status") != "ready":
        return {"status": "needs_context", "issues": [scene.get("issues") or "README scene is not ready"]}
    if string_layout is None:
        string_layout = scene.get("create_arguments", {}).get("string_layout")
    if string_layout is not None and shading_mode != "module_layout":
        raise ValueError("An explicit string_layout requires shading_mode=module_layout")
    prepared = _prepare_source(store, components, scene, allow_groups=True)
    snap, house, obstacles, tables = prepared["snapshot"], prepared["house"], prepared["obstacles"], prepared["table_profiles"]
    source, source_text = snap["source"], snap["bytes"].decode("utf-8-sig")
    _support_gate(source, tables, source_text, shading_mode, string_layout)
    max_tables = MAX_TABLES if (string_layout is not None or bool(source.get("orientations"))) else MAX_TABLES_SINGLE
    pvshading, slot_map = build_pvshading(house, tables, snap["modules"], source, shading_mode, max_tables=max_tables, obstacles=obstacles)
    layout_text, layout_tables = (build_module_layout(source_text, tables, slot_map, string_layout) if shading_mode == "module_layout" else (None, None))
    candidate_text = assemble_variant(source_text, pvshading, layout_text)
    verification = verify_generated(candidate_text, source_text, house, tables, snap["modules"], source, shading_mode, obstacles=obstacles)
    return {"status": "ready", "scene": scene, "snapshot": snap, "house": house, "obstacles": obstacles,
            "tables": tables, "source": source, "candidate_text": candidate_text, "layout_tables": layout_tables, "verification": verification}

def _resolve_target_path(store, project, next_variant):
    return store._path(project, next_variant)

def import_house_pv_scene_native(store, components, scene_name, variant_name,
                                 dry_run=True, confirm=False, shading_mode="linear", string_layout=None):
    """Build a native input variant from the scene declaration without GUI or simulation."""
    result = {"status": "blocked", "stage": "preflight", "method": "native", "dry_run": dry_run, "project": None, "source_variant": None,
              "variant": None, "file": None, "native_variant_created": False, "native_geometry_verified": False,
              "native_module_layout_verified": False, "native_consumption_verified": False, "stored_geometry_verified": False,
              "stored_module_layout_verified": False, "imported": False, "precheck_passed": False, "issues": [], "warnings": [], "artifacts": {}}
    with store.lock:
        try:
            _fail(type(dry_run) is not bool or type(confirm) is not bool, "Use strict booleans")
            _fail(type(shading_mode) is not str or shading_mode not in ("linear", "module_layout"), "shading_mode must be linear or module_layout")
            store._validate_display_name(variant_name, "variant_name")
            pre = _preflight(store, components, scene_name, shading_mode, string_layout)
            if pre["status"] != "ready":
                return {**result, "status": pre["status"], "issues": pre["issues"]}
            snap, args = pre["snapshot"], pre["scene"]["create_arguments"]
            result.update(project=args["project"], source_variant=args["variant"], verification=pre["verification"], precheck_passed=True)
            next_variant = _next_variant_id(store, args["project"])
            if dry_run:
                result.update(status="ready_to_import", stage="preflight", planned_variant=next_variant)
                result["warnings"].append("Preview builds and verifies the native records in memory only (stored_* stay false); nothing is written and no licence or engine action is used. Execution requires dry_run=false and confirm=true.")
                return result
            if not confirm:
                return {**result, "status": "confirmation_required", "issues": ["Call again with dry_run=false and confirm=true to write the new native variant."]}
            _fail(snap["path"].read_bytes() != snap["bytes"], "Source variant changed after preflight")
            for pan_path, pan_before in snap.get("pan_snapshots") or []:
                _fail(components._read(pan_path) != pan_before, "Source PAN changed after preflight")
            target = _resolve_target_path(store, args["project"], next_variant)
            if any(p.name.casefold() == target.name.casefold() for p in target.parent.iterdir()):
                raise FileExistsError("Native variant name already exists: " + target.name)
            lines = pre["candidate_text"].splitlines(keepends=True)
            index, = store._display_name_fields(lines, complete=True)
            lines[index] = replace_value(lines[index], variant_name)
            edited = "".join(lines)
            candidate = store._display_name_prefix(snap["bytes"], variant_name, not variant_name.isascii(), "variant_name", content=edited) + edited.encode("utf-8")
            written = verify_generated(candidate.decode("utf-8-sig"), snap["bytes"].decode("utf-8-sig"),
                                       pre["house"], pre["tables"], snap["modules"], pre["source"], shading_mode, obstacles=pre["obstacles"])
            _fail(snap["path"].read_bytes() != snap["bytes"], "Source variant changed before writing the native variant")
            result["stage"] = "write"
            publish_new(target, candidate)
            obs_list, geom = pre["obstacles"], written["geometry"]
            result.update(
                status="native_variant_created", stage="created", variant=target.suffix[1:].upper(), file=str(target),
                artifacts={"variant": str(target)}, native_variant_created=True,
                stored_geometry_verified=bool(geom.get("house_geometry_verified") and geom.get("tree_obstacles_verified") and geom.get("pv_geometry_verified")),
                stored_module_layout_verified=shading_mode == "module_layout" and bool(written["module_layout"].get("status") == "stored_consistent"),
            )
            if obs_list:
                result.update(obstacle_count=len(obs_list), tree_count=sum(1 for o in obs_list if o["kind"] == "tree"), obstacle_mesh_count=sum(1 for o in obs_list if o["kind"] != "tree"))
        except (ValueError, OSError, UnicodeError, KeyError, TypeError, StopIteration, FileExistsError, RuntimeError) as exc:
            result["issues"].append(str(exc))
            result["status"] = "failed" if result["stage"] == "write" else "blocked"
    return result

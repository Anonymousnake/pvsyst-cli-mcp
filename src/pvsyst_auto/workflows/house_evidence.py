"""Roof evidence from the authored scene and the variant actually sent to PVsyst."""
from __future__ import annotations

from collections import defaultdict

from pvsyst_auto.energy.dc import replace_soiling
from pvsyst_auto.scene.native_records import _ordinal_tables
from pvsyst_auto.pvobject import objects
from pvsyst_auto.workflows.house_mapping import bind_stored_roof_modules, roof_module_export_summary


def prepare_soiling(store, lines, requested):
    """Validate exactly the same native representation used by the variant editor."""
    bounds = store._main_array(lines)
    if bounds is None:
        raise ValueError("Roof soiling requires a native main PV array")
    updated = list(lines)
    payload = ({"mode": "monthly", "monthly_loss_pct": requested} if isinstance(requested, list)
               else {"mode": "constant", "yearly_loss_pct": requested})
    change = replace_soiling(updated, bounds, payload)
    return "".join(updated), change


def prepare_roof_losses(store, lines, request, evidence, design_digest):
    import hashlib
    import json
    from decimal import Decimal
    from pvsyst_auto.engineering.electrical_bom import _rho_at_temp
    from pvsyst_auto.workflows._dc_wiring import apply_dc_wiring_resistance
    updated = None
    if request.get('soiling') is not None:
        updated, soiling = prepare_soiling(store, lines, request['soiling'])
        evidence['soiling'] = soiling
        design_digest = hashlib.sha256(json.dumps([design_digest, soiling['after']], sort_keys=True).encode()).hexdigest()
    source = request.get('roof_evidence') or {}
    if cable := source.get('conductor'):
        if not cable['reference'].strip() or not source.get('string_routes') or source.get('dc_combiners') or request.get('source_project'):
            raise ValueError('Roof conductor projection requires documented direct routes on a new synthesized project')
        if any(s.get('dc_wiring_resistance_mohm') or s.get('dc_wiring_loss_pct',1.5)!=1.5 for s in request.get('subarrays') or []):
            raise ValueError('Resolve existing subarray wiring before applying roof routes')
        rho = _rho_at_temp(cable['metal'],cable['conductor_c'])
        lengths, groups = [], defaultdict(list)
        for item in evidence['module_mapping']['strings']:
            route = item.get('wiring') or {}
            runs = route.get('terminal_runs') or {}
            if any(runs.get(side,{}).get('length_m') is None for side in ('positive','negative')):
                raise ValueError('All roof strings need positive and negative terminal coordinates')
            length = sum(runs[side]['length_m'] for side in ('positive','negative'))
            if cable['include_series_links']:
                length += route['series_length_m']
            if length <= 0:
                raise ValueError('Route length is missing or zero')
            groups[item['subarray_id']].append(length)
            lengths.append(dict(global_string=item['global_string'],conductor_m=round(length,6)))
        # Positive and negative lengths are already counted. Equal string currents give sum(R_i) / n².
        resistances = {str(sid):Decimal(str(round(1000*rho*sum(values)/cable['section_mm2']/len(values)**2,3)))
                       for sid,values in groups.items()}
        if not resistances or min(resistances.values()) <= 0:
            raise ValueError('No positive roof resistance at native precision')
        body = updated.splitlines(keepends=True) if updated else list(lines)
        projection = apply_dc_wiring_resistance(body,store=store,resistances=resistances)
        projection.update(conductor=cable,strings=lengths,basis='Equal string currents. Both polarity paths counted once.')
        evidence['dc_wiring'] = projection
        updated = ''.join(body)
        design_digest = hashlib.sha256(json.dumps([design_digest,projection],sort_keys=True).encode()).hexdigest()
    return updated, design_digest


def _bounds(vertices):
    return tuple((min(axis), max(axis)) for axis in zip(*vertices))


def _bounds_overlap(a, b):
    return all(min(hi1, hi2) >= max(lo1, lo2) - 1e-6 for (lo1, hi1), (lo2, hi2) in zip(a, b))


def roof_plan_evidence(scene, tables, module_geometry, request, binding, projections, auto_summary):
    """Report inventory and fit on the same UnifiedScene used by the projectors."""
    declaration = request.get("roof_evidence") or {}
    sources = declaration.get("sources", [])
    basis = declaration.get("geometry_basis", "unspecified")
    level = declaration.get("geometry_level", "unknown")
    equivalent_levels = ("unknown", "plane_only", "equivalent_rows")
    if basis == "equivalent" and level not in equivalent_levels:
        raise ValueError("Equivalent roof geometry cannot claim a finite 3D site survey or site module coordinates. "
                         "For geometry_basis='equivalent', use geometry_level: " + ", ".join(equivalent_levels))
    if basis == "surveyed" and not any(s["subject"] == "roof_geometry" and s["basis"] == "surveyed" for s in sources):
        raise ValueError("Surveyed roof geometry requires a surveyed roof_geometry source reference; add a source "
                         "with subject=roof_geometry, basis=surveyed and a reference, or revise geometry_basis")
    supported_sources = {"surveyed"} if basis == "surveyed" else {basis, "surveyed"}
    supported_subjects = {s["subject"] for s in sources if s["basis"] in supported_sources}
    if level in ("finite_3d", "module_coordinates_and_strings") and (
            basis == "unspecified" or "roof_geometry" not in supported_subjects):
        raise ValueError("Finite 3D roof input requires a roof geometry source supporting the declared basis; set geometry_basis and provide "
                         "a roof_geometry source with that basis or surveyed, or lower geometry_level")
    if level == "module_coordinates_and_strings" and (
            request.get("string_layout") is None or auto_summary is not None
            or not {"layout", "electrical"} <= supported_subjects):
        raise ValueError("Site module coordinates and strings require explicit cell wiring and layout/electrical sources; supply string_layout "
                         "without auto_layout and cite both subjects, or lower geometry_level")
    obstacle_inventory = declaration.get("obstacle_inventory", "unknown")
    if obstacle_inventory == "complete" and not any(
            s["subject"] == "obstacles" and s["basis"] in ("surveyed", "design", "synthetic") for s in sources):
        raise ValueError("A complete obstacle inventory requires an obstacle source reference; cite subject=obstacles with basis "
                         "surveyed, design or synthetic, or set obstacle_inventory to partial or unknown")
    obstacle_names = {o.name for o in scene.obstacles}
    for source in sources:
        feature = source.get("feature")
        if feature and source["subject"] == "obstacles" and feature not in obstacle_names:
            raise ValueError(f"Roof evidence identifies an obstacle that is not in the modeled scene: {feature!r}. "
                             "Match the source feature to the modeled obstacle name")

    if scene.validation_errors:
        raise ValueError("Invalid unified roof scene: " + "; ".join(scene.validation_errors))
    zone_declarations = {}
    available_zones = {surface.name for surface in scene.surfaces}
    for zone in declaration.get("zones", []):
        name = zone["roof_mesh"]
        if name in zone_declarations or name not in available_zones:
            raise ValueError(f"Unknown or repeated roof evidence zone: {name!r}")
        if zone.get("coverage") == "surveyed_roof" and basis != "surveyed":
            raise ValueError(f"Roof zone {name!r}: surveyed-roof slot counts require surveyed geometry")
        zone_declarations[name] = zone
    explicit = {item["name"]: item for item in (binding or {}).get("tables", [])}
    zone_tables = defaultdict(list)
    shade_mode = request.get("shading_mode", "linear")
    for table, profile in zip(scene.tables, tables, strict=True):
        cells = explicit.get(table.name, {}).get("cells", [])
        wired = [cell["global_string"] for cell in cells if cell["global_string"] > 0]
        zone_tables[table.parent_surface_id].append({
            "name": table.name, "installed_modules": table.module_count,
            "installed_dc_kw": round((profile.get("module_geometry") or module_geometry)["nom_power"]
                                     * table.module_count / 1000, 6),
            "planned_wired_modules": len(wired) if cells else None,
            "planned_string_ids": sorted(set(wired)) if cells else None,
        })
    zones = []
    omissions = auto_summary.get("slot_omissions") if auto_summary else None
    for surface in scene.surfaces:
        zone = zone_declarations.get(surface.name)
        entries = zone_tables[surface.surface_id]
        installed = sum(table["installed_modules"] for table in entries)
        known = all(table["planned_wired_modules"] is not None for table in entries)
        available = zone["available_positions"] if zone is not None else None
        unused = zone["unused_positions"] if zone is not None else None
        if available is not None and sum(item["positions"] for item in unused) != available - installed:
            raise ValueError(f"Roof zone {surface.name!r}: unused reasons must account for available positions minus installed modules")
        zones.append({
            "zone": surface.name, "surface_id": surface.surface_id,
            "table_count": len(entries), "tables": entries, "installed_modules": installed,
            "installed_dc_kw": round(sum(table["installed_dc_kw"] for table in entries), 6),
            "planned_wired_modules": sum(table["planned_wired_modules"] for table in entries) if known else None,
            "stored_wired_modules": None, "available_positions": available,
            "unused_positions": available - installed if available is not None else None,
            "unused_position_reasons": unused,
            "position_inventory_basis": zone.get("coverage", "modeled_layout") if zone is not None else "unknown_outside_authored_tables",
            "planner_omissions": omissions["events"] if omissions and len(zone_tables) == 1 and entries else None,
        })
    table_boxes = [(table.name, _bounds(table.corner_points_enu())) for table in scene.tables]
    candidates = []
    modeled_obstacles = []
    for obstacle in scene.obstacles:
        box = _bounds(obstacle.vertices)
        candidates.extend({"table": name, "obstacle": obstacle.name}
                          for name, table_box in table_boxes if _bounds_overlap(table_box, box))
        modeled_obstacles.append({
            "name": obstacle.name, "kind": obstacle.kind,
            "projection": "parametric_oeTree" if obstacle.kind == "tree" else "triangulated_mesh",
            "source_references": [s["reference"] for s in sources
                                  if s["subject"] == "obstacles" and s.get("feature") in (None, obstacle.name)],
        })
    combiner = declaration.get("dc_combiners")
    return {
        "geometry_basis": basis, "input_geometry_level": level,
        "modeled_geometry_level": "module_coordinates_and_strings" if explicit else "finite_3d",
        "sources": sources, "missing_geometry": declaration.get("missing_geometry", []),
        "approximations": declaration.get("approximations", []),
        "frame": {"axes": "local east/north/up", "length_unit": "m", "north_axis": "+Y",
                  "source_anchor_compass_azimuth_deg": scene.anchor_azimuth_deg,
                  "local_elevation_datum": declaration.get("local_elevation_datum"),
                  "site_altitude_m": scene.altitude_m},
        "geometry_checks": {"mesh_triangles_and_roof_table_fit": "validated",
                            "table_overlap_scope": "coplanar_or_grouped_3d_rectangle_interior",
                            "obstacle_collision_scope": "3d_bounding_box_candidates",
                            "obstacle_collision_candidate_count": len(candidates),
                            "obstacle_collision_candidates": candidates[:64]},
        "zones": zones, "table_order": [profile.get("name", "PVTable1")
                                        for profile in _ordinal_tables(tables, max_tables=len(tables))],
        "auto_layout_omissions": omissions,
        "dc_combiners": {**combiner, "terminal_mapping": "unknown", "native_branch_mapping": "not_modeled"}
                        if combiner is not None else None,
        "shading": {"requested_mode": shade_mode, "obstacle_inventory": obstacle_inventory,
                    "modeled_obstacles": modeled_obstacles,
                    "scope": "modeled_roof_surfaces_pv_tables_and_declared_obstacles",
                    "electrical_model": "module_layout" if shade_mode == "module_layout" else "linear_irradiance_only"},
        "projection_reference": "authored_scene", "projections": projections,
        "native_readback": None,
    }


def read_roof_variant(store, project, variant, evidence, imported, binding, soiling, *, stored_geometry_preverified=False):
    """Read serialized geometry/wiring separately from the later CLI consumption evidence."""
    saved = store.inspect_parameters(project, variant)
    shading = saved["shading_scene"]
    layout = shading["module_layout"]
    declared_tables = [table for zone in evidence["zones"] for table in zone["tables"]]
    pv_by_path = {row["object_path"]: row for row in shading["pv_bindings"]["tables"]}
    obstacles = evidence["shading"]["modeled_obstacles"]
    mesh_count = sum(obstacle["kind"] != "tree" for obstacle in obstacles)
    tree_count = len(obstacles) - mesh_count
    object_types = shading["object_types"]
    mode = evidence["shading"]["requested_mode"]
    if (not (stored_geometry_preverified or imported.get("stored_geometry_verified")) or shading["mode"] != "active"
            or len(pv_by_path) != len(declared_tables)
            or object_types.count("pvShdGenObject") != len(evidence["zones"]) + mesh_count
            or object_types.count("pvShdElemObject") != tree_count
            or (not stored_geometry_preverified and imported.get("obstacle_count", 0) != len(obstacles))):
        raise ValueError("Native roof geometry/shading readback does not match the authored scene")
    if mode == "module_layout" and (layout.get("status") != "stored_consistent"
                                    or len(layout.get("tables", [])) != len(declared_tables)):
        raise ValueError("Native roof readback lacks a complete stored module layout")
    if mode == "linear" and layout.get("configured"):
        raise ValueError("Native linear roof readback unexpectedly contains an electrical module layout")
    if wiring := evidence.get('dc_wiring'):
        from pvsyst_auto.workflows._dc_wiring import verify_dc_wiring_resistance
        _, saved_lines = store._text(store._read(store._path(project,variant)))
        verify_dc_wiring_resistance(saved_lines, wiring)
    stored_soiling = saved.get("main_array", {}).get("soiling")
    if soiling is not None and stored_soiling != soiling["after"]:
        raise ValueError("Native roof soiling readback differs from the requested loss")
    if mode == "module_layout":
        stored = _read_stored_cells(store, project, variant, evidence, binding, layout, pv_by_path)
        if mapping := evidence.get("module_mapping"):
            bind_stored_roof_modules(mapping, stored)
            if export := evidence.get("module_mapping_export"):
                evidence["module_mapping_export"] = roof_module_export_summary(mapping, export["path"])
    return {
        "variant": variant, "variant_sha256": saved["sha256"], "stored_geometry_verified": True,
        "stored_module_layout_verified": mode == "module_layout", "shading_flags": shading["flags"],
        "pv_tables": len(pv_by_path), "obstacles": len(obstacles),
        "obstacle_mesh_count": mesh_count, "tree_count": tree_count,
        "wiring_scope": "stored_per_cell" if mode == "module_layout" else "aggregate_subarray_only",
        "electrical_subarrays": [{"subarray_id": row["id"], "orientation_id": int(row["values"]["NoOrientation"]),
                                  "modules_per_string": int(row["values"]["NModSerie"]),
                                  "strings": int(row["values"]["NStringCh"]),
                                  **{key: row["inverter_state"][key] for key in ("NInverter", "NInvMPPT", "PowerSharingInverterId")}}
                                 for row in saved["subarrays"]],
        "soiling": stored_soiling, "cli_consumed": False,
        **({"dc_wiring_verified":True} if wiring else {}),
    }


def _read_stored_cells(store, project, variant, evidence, binding, layout, pv_by_path):
    blocks = objects(store._read(store._path(project, variant)).decode("utf-8-sig"))
    cell_blocks = {block.path: block for block in blocks if block.object_type == "pvMLTable"}
    native_layouts = {row["native_table_path"]: row for row in layout["tables"]}
    exact = {table["name"]: table["cells"] for table in (binding or {}).get("tables", [])}
    # The native writer preserves table order in the PV object list. Projection into
    # zone groups can reorder it, so use the stable original table order carried here.
    by_name = {table["name"]: table for zone in evidence["zones"] for table in zone["tables"]}
    stored_by_name = {}
    for name, path in zip(evidence["table_order"], pv_by_path, strict=True):
        row = native_layouts[path]
        table = by_name[name]
        if row["module_count"] != table["installed_modules"]:
            raise ValueError(f"Stored module count differs for roof table {name!r}")
        block = cell_blocks[row["object_path"]]
        stored = sorted(tuple(map(int, block.one(f"Module_{i}")[1].rstrip(",").split(",")[1:]))
                        for i in range(1, row["module_count"] + 1))
        stored_by_name[name] = {(r, c): number for r, c, number in stored}
        if name in exact:
            expected = sorted((cell["row"], cell["col"], cell["global_string"]) for cell in exact[name])
            # The native record starts with an ordinal followed by row, column, and global string.
            if stored != expected:
                raise ValueError(f"Stored cell wiring differs for roof table {name!r}")
        table["stored_wired_modules"] = row["module_count"]
        table["stored_string_ids"] = row.get("string_ids", [row["string_id"]] if "string_id" in row else [])
    for zone in evidence["zones"]:
        zone["stored_wired_modules"] = sum(table["stored_wired_modules"] for table in zone["tables"])
    return stored_by_name

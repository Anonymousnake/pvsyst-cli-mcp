"""Serialize authored house meshes, obstacles, and fixed PV tables into PVCollada 2.0."""
from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from pvsyst_auto.pvobject import objects, pan_validation_fields, root_block
from pvsyst_auto.project.circuit import _walk, circuit_nodes, inventory as grid_inventory
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.scene._surface_topology import (
    SceneValidationError as SurfaceValidationError, surface_loops, validate_scene_surfaces,
)
from pvsyst_auto.validation import finite_number as _finite
from pvsyst_auto.validation import NATIVE_TEXT_OR_SEED

NS = "http://www.collada.org/2008/03/COLLADASchema"
PV = "https://pvcollada.org/2026/XMLSchema"
from pvsyst_auto.scene._author_profiles import (
    TOL, SMALLEST, HOUSE_KEYS, LAYOUT_KEYS, GEOMETRY_KEYS, PLACED_LAYOUT_KEYS, MAX_PARTS,
    MAX_VERTICES, MAX_TRIANGLES, MAX_OBSTACLES, MAX_TABLES, DEFAULT_MODULE_DEPTH_M,
    SceneValidationError, _diagnostic, _name, _vfail, _paired, _pick, _resolve_depth,
    module_profile, caller_geometry, resolve_modules, _per_table_geometry,
    resolve_source_geometry, _vector, _vec_num, _sub, _dot, _normal, _surface_details,
    mesh_house_profile, _inside_triangle, house_profile, _box_faces, _wall_mesh,
    _tree_proxy_mesh, _obs_rot, _obs_keys, obstacle_profiles, house_mesh,
)
AUTHORING_TOOL = "pvsyst-cli-mcp/house-scene/1"


def _tag(namespace, name):
    return f"{{{namespace}}}{name}"

def _el(parent, namespace, name, attrib=None, text=None):
    el = ET.SubElement(parent, _tag(namespace, name), attrib or {})
    if text is not None:
        el.text = text
    return el

from pvsyst_auto.scene.geometry import coordinate_text as _num, rotate_z as _rotate_z


def layout_profile(layout, modules, total, source_tilt, *, placed=False):
    """One fixed table; tilt and azimuth are inherited, never requested."""
    keys = PLACED_LAYOUT_KEYS if placed else LAYOUT_KEYS
    _vfail(not isinstance(layout, dict) or set(layout) != set(keys), "layout must declare exactly " + ", ".join(keys))
    rows, columns = layout["module_rows"], layout["module_columns"]
    for name, value in (("module_rows", rows), ("module_columns", columns)):
        _vfail(type(value) is not int or value < 1, f"{name} must be a strict positive integer")
    _vfail(total is not None and rows * columns != total, f"module_rows x module_columns must equal the source module count {total}")
    _vfail(layout["orientation"] not in ("portrait", "landscape"), "orientation must be portrait or landscape")
    spacing_keys = ("row_spacing_m", "column_spacing_m") if placed else ("row_spacing_m", "column_spacing_m", "clearance_m", "edge_margin_m")
    spacing = {name: _finite(layout[name], name, minimum=0.0) for name in spacing_keys}
    if placed:
        spacing["origin_m"] = _vector(layout["origin_m"], "origin_m")
        _vfail(not isinstance(layout["roof_mesh"], str) or not layout["roof_mesh"].strip(), "roof_mesh must name the planar supporting house mesh")
        spacing["roof_mesh"] = layout["roof_mesh"]
    along = modules["width_m"] if layout["orientation"] == "landscape" else modules["length_m"]
    across = modules["length_m"] if layout["orientation"] == "landscape" else modules["width_m"]
    column_span, slope_span = columns * across + (columns - 1) * spacing["column_spacing_m"], rows * along + (rows - 1) * spacing["row_spacing_m"]
    for name, value in (("column_span_m", column_span), ("slope_span_m", slope_span)):
        _vfail(not math.isfinite(value) or value <= 0, f"Derived {name} must be finite and positive")
    return {"module_rows": rows, "module_columns": columns, "orientation": layout["orientation"], **spacing,
            "geometry_depth_m": modules["depth_m"], "depth_source": modules.get("depth_source", "caller-provided"),
            "tilt_deg": source_tilt, "column_span_m": column_span, "slope_span_m": slope_span}

def table_profiles(layout, house, modules, source):
    """Validate single or grouped PV table declarations against source owners."""
    profiles = source.get("orientations", [])
    by_owner, by_orient = {}, {}
    for item in profiles:
        by_owner[item.get("subarray_id", item["id"])] = item
        by_orient.setdefault(item["id"], []).append(item)
    if not isinstance(layout, dict) or "tables" not in layout:
        _vfail(bool(profiles), "Grouped source orientations require named tables with orientation_id")
        return [layout_profile(layout, modules, source["module_total"], source["tilt_deg"], placed=house["kind"] == "mesh")]
    _vfail(house["kind"] != "mesh" or set(layout) != {"tables"} or not isinstance(layout["tables"], list) or not 1 <= len(layout["tables"]) <= MAX_TABLES,
           f"Named tables require a mesh house and 1..{MAX_TABLES} table entries")
    per_group, result, names, errors = {owner: 0 for owner in by_owner}, [], set(), []
    for index, entry in enumerate(layout["tables"]):
        path = f"layout.tables[{index}]"
        try:
            _vfail(not isinstance(entry, dict), "Each named table requires exactly its name, placement and source orientation fields")
            keys = set(PLACED_LAYOUT_KEYS) | {"name"}
            if profiles:
                keys |= {"orientation_id"} | ({"source_subarray_id"} if "source_subarray_id" in entry else set()) | ({"module_geometry"} if "module_geometry" in entry else set())
            _vfail(set(entry) != keys, "Each named table requires exactly its name, placement and source orientation fields")
            name = _name(entry["name"])
            _vfail(name.casefold() in names, "PV table names must be unique, ignoring case")
            names.add(name.casefold())
            group, owner = source, None
            if profiles:
                ident = entry["orientation_id"]
                _vfail(type(ident) is not int or ident < 1, "orientation_id must select a declared source orientation")
                if "source_subarray_id" in entry:
                    owner = entry["source_subarray_id"]
                    _vfail(type(owner) is not int or owner < 1 or owner not in by_owner, "source_subarray_id must select a declared source subarray owner")
                    group = by_owner[owner]
                    _vfail(group["id"] != ident, "source_subarray_id %d does not belong to orientation %d", owner, ident)
                else:
                    candidates = by_orient.get(ident, [])
                    _vfail(len(candidates) != 1, "ambiguous_source_owner: orientation %d is owned by %d source subarrays; declare source_subarray_id", ident, len(candidates))
                    group = candidates[0]
                    owner = group.get("subarray_id", ident)
            table_modules = (caller_geometry(entry["module_geometry"]) if profiles and entry.get("module_geometry") is not None
                             else (group["module_geometry"] if profiles and group.get("module_geometry") is not None else modules))
            profile = layout_profile({k: entry[k] for k in PLACED_LAYOUT_KEYS}, table_modules, None, group["tilt_deg"], placed=True)
            if profiles:
                per_group[owner] += profile["module_rows"] * profile["module_columns"]
                profile.update(orientation_id=group["id"], azimuth_deg=group["azimuth_deg"], rotation_deg=source["azimuth_deg"] - group["azimuth_deg"])
                if "source_subarray_id" in entry:
                    profile["source_subarray_id"] = owner
                if table_modules != modules:
                    profile["module_geometry"] = table_modules
            result.append(profile | {"name": name})
        except (ValueError, KeyError) as exc:
            errors.append(_diagnostic("pv_table_input", path, str(exc), repair_hint="Correct this named table without changing other valid regions."))
    if errors:
        raise SceneValidationError(errors)
    if profiles:
        for owner, group in by_owner.items():
            if per_group[owner] != group["module_total"]:
                raise SceneValidationError([_diagnostic("pv_group_total", "layout.tables", "Source owner %d tables hold %d modules, not the source group total %d" % (owner, per_group[owner], group["module_total"]), repair_hint="Allocate exactly the source group's modules across its tables.")])
    total = sum(t["module_rows"] * t["module_columns"] for t in result)
    if total != source["module_total"]:
        raise SceneValidationError([_diagnostic("pv_module_total", "layout.tables", f"All PV tables together must contain {source['module_total']} modules, not {total}", repair_hint="Allocate the existing source modules across tables; do not duplicate the full array.")])
    return result

def _string_layout_profile(string_layout, tables):
    """Validate explicit per-cell string binding; returns (normalized, 'complete'|'draft_incomplete')."""
    if string_layout is None:
        return None, None
    _vfail(not isinstance(string_layout, dict) or set(string_layout) != {"tables"}, "string_layout must declare exactly tables")
    entries = string_layout["tables"]
    _vfail(not isinstance(entries, list) or not 1 <= len(entries) <= MAX_TABLES, f"string_layout.tables must hold 1..{MAX_TABLES} table bindings")
    by_name, normalized, seen_tables, errors, complete = {p["name"]: p for p in tables if "name" in p}, [], set(), [], True
    for index, entry in enumerate(entries):
        path = f"string_layout.tables[{index}]"
        try:
            _vfail(not isinstance(entry, dict) or set(entry) != {"name", "subarray_id", "cells"}, "Each table binding requires exactly name, subarray_id and cells")
            name = _name(entry["name"])
            _vfail(name in seen_tables, "Each table name may be bound only once")
            seen_tables.add(name)
            profile = by_name.get(name)
            _vfail(profile is None, "Binding names a table that is not declared in layout.tables")
            subarray_id = entry["subarray_id"]
            _vfail(type(subarray_id) is not int or subarray_id < 1, "subarray_id must be a positive strict integer")
            _vfail(not isinstance(entry["cells"], list), "cells must be a list")
            rows, columns, seen_cells, cells = profile["module_rows"], profile["module_columns"], set(), []
            for cell in entry["cells"]:
                if not isinstance(cell, dict) or set(cell) != {"row", "col", "global_string"}:
                    raise ValueError("Each cell requires exactly row, col and global_string")
                row, col, glob = cell["row"], cell["col"], cell["global_string"]
                if type(row) is not int or row < 1:
                    raise ValueError("row must be a positive strict integer")
                if type(col) is not int or col < 1:
                    raise ValueError("col must be a positive strict integer")
                if type(glob) is not int or glob < 0:
                    raise ValueError("global_string must be a non-negative strict integer (0 = unassigned draft)")
                if row > rows or col > columns:
                    raise ValueError(f"cell ({row},{col}) is outside the {rows}x{columns} grid of table {name}")
                if (row, col) in seen_cells:
                    raise ValueError(f"cell ({row},{col}) is repeated in table {name}")
                seen_cells.add((row, col))
                cells.append({"row": row, "col": col, "global_string": glob})
            if len(seen_cells) != rows * columns or any(c["global_string"] == 0 for c in cells):
                complete = False
            normalized.append({"name": name, "subarray_id": subarray_id, "cells": cells})
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(_diagnostic("string_layout", path, str(exc), repair_hint="Fix the indicated table/cell binding; explicit string wiring is never auto-allocated."))
    if errors:
        raise SceneValidationError(errors)
    return {"tables": normalized}, ("complete" if (complete and len(seen_tables) == len(by_name)) else "draft_incomplete")


def _placed_points(table):
    points, _ = rack_mesh(table)
    return [_rotate_z(point, table["rotation_deg"]) for point in points] if "rotation_deg" in table else points

def check_tables(house, tables):
    errors = []
    for index, table in enumerate(tables):
        path = f"layout.tables[{index}]" if "name" in table else "layout"
        try:
            check_fit(house, table, _rack_origin(house, table), _placed_points(table))
        except ValueError as exc:
            errors.append(_diagnostic("pv_roof_fit", path, str(exc), repair_hint="Check this table's roof_mesh, origin_m and footprint against the source PV plane."))
    for index, table in enumerate(tables):
        a, down = _rack_origin(house, table), table["slope_span_m"] * math.cos(math.radians(table["tilt_deg"]))
        for other in tables[:index]:
            b = _rack_origin(house, other)
            if "orientation_id" in table:
                from pvsyst_auto.scene.roof_contacts import rectangles_interfere
                ca, cb = ([[pt[k] + p[k] for k in range(3)] for p in _placed_points(tbl)] for pt, tbl in ((a, table), (b, other)))
                if rectangles_interfere(ca, cb):
                    errors.append(_diagnostic("pv_group_footprints", f"layout.tables[{index}]",
                                              "Grouped PV table interiors intersect in 3D",
                                              repair_hint="Separate the table rectangles in the authored 3D frame."))
                continue
            other_down = other["slope_span_m"] * math.cos(math.radians(other["tilt_deg"]))
            offset = (a[2] - b[2]) - math.tan(math.radians(table["tilt_deg"])) * (a[1] - b[1])
            overlap_x = min(a[0] + table["column_span_m"], b[0] + other["column_span_m"]) - max(a[0], b[0])
            overlap_y = min(a[1] + down, b[1] + other_down) - max(a[1], b[1])
            if abs(offset) <= TOL and overlap_x > TOL and overlap_y > TOL:
                errors.append(_diagnostic("pv_tables_overlap", f"layout.tables[{index}]", f"PV table overlaps coplanar table {tables.index(other)}", repair_hint="Separate these PV rectangles or explicitly reallocate their modules."))
    if errors:
        raise SceneValidationError(errors)

def source_profile(store, lines, arrays, system, *, allow_groups=False):
    """Validate source system/arrays/orientations and return orientation-keyed or owner-keyed profile."""
    _vfail(system is None or (not allow_groups and len(arrays) != 1), "Requires one pvSystem and one subarray, or explicitly grouped authoring subarrays")
    _vfail(root_block(lines, system).one("SystemType")[1] != "Grid", "SystemType must be Grid")
    blocks = objects("".join(lines))
    flags = next(b for b in blocks if not b.path).one("Flags")[1]
    _vfail(not re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", flags), "Root Flags must be hexadecimal")
    has_load = any(b.object_type == "pvLoad" for b in blocks)
    _vfail(bool(int(flags[1:], 16) & 0x00080000) and not has_load, "Root load bit is set without a pvLoad record")
    _vfail(has_load or any(b.object_type == "pvGridStorage" for b in blocks), "Loads and storage are outside this batch")
    _vfail(any(re.match(r"\s*(?:P50_P90|PVObject_Horizon)\s*=", ln) for ln in lines), "P50/P90 and saved horizon objects are outside this batch")
    store._orientation_list(lines)
    store._require_no_geometry(lines)
    inv_check = grid_inventory(lines, arrays)
    _vfail(inv_check["counts_valid"] is not True, "Requires complete consistent native grid counts")
    has_shared = any("PowerSharingInverterId" in root_block(lines, b).fields
                     and root_block(lines, b).one("PowerSharingInverterId")[1] != "-1" for b in arrays.values())
    profiles = []
    for identifier, bounds in sorted(arrays.items()):
        sub_root = root_block(lines, bounds)
        series, strings = _finite(float(sub_root.one("NModSerie")[1]), "NModSerie", positive=True), _finite(float(sub_root.one("NStringCh")[1]), "NStringCh", positive=True)
        _vfail(not series.is_integer() or not strings.is_integer(), "Source module counts must be integers")
        orientation_id = sub_root.one("NoOrientation")[1]
        _vfail(not orientation_id.isdigit(), "NoOrientation must be a positive integer")
        plane = store._orientation(lines, int(orientation_id))
        store._ordinary_fixed_plane(lines, plane)
        plane_root = root_block(lines, plane)
        tilt = _finite(float(plane_root.one("FieldTilt")[1]), "FieldTilt", minimum=0.0, maximum=90.0)
        _vfail(tilt >= 90.0, "FieldTilt must stay below 90 degrees")
        azimuth, pan_name = _finite(float(plane_root.one("FieldAzim")[1]), "FieldAzim", minimum=-180.0, maximum=180.0), sub_root.one("PVModule")[1]
        if len(arrays) > 1:
            ps_id = sub_root.one("PowerSharingInverterId")[1] if "PowerSharingInverterId" in sub_root.fields else "-1"
            inv_row = next(row for row in inv_check["subarrays"] if row["id"] == identifier)
            if ps_id == "-1" and not has_shared:
                branches, owned = store._subarray_branches(lines, arrays, identifier)
                store._require_plane_branch_mode(owned, branches)
            elif ps_id == "-1":
                _vfail(bool(inv_row["shared_inverter_lines"]), "Subarray without PowerSharingInverterId cannot occupy a shared InverterNode")
                branches = [(node.line - 1, node.end_line - 1, list(_walk(node)))
                            for tree in circuit_nodes(lines) for node in _walk(tree)
                            if node.kind == "InverterNode" and str(identifier) in [m.one("SubArrayId") for m in _walk(node)]]
                _vfail(not branches, "Subarray has no owning InverterNode branch")
                store._require_plane_branch_mode(sub_root, branches)
                owned = sub_root
            else:
                _vfail(not ps_id.isdigit(), "PowerSharingInverterId must be -1 or a non-negative integer")
                sub_flags = sub_root.one("Flags")[1] if "Flags" in sub_root.fields else ""
                _vfail(sub_root.one("Version")[1] not in NATIVE_TEXT_OR_SEED or not re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", sub_flags)
                       or (int(sub_flags[1:], 16) & 0x0500) != 0x0500, "Power-sharing subarray requires verified Version and $0500 flags")
                _vfail(not inv_row["shared_inverter_lines"], "Subarray declares PowerSharingInverterId without a shared circuit parent")
                owned = sub_root
            _vfail(owned.one("Version")[1] not in NATIVE_TEXT_OR_SEED or owned.one("NStrOrient1")[1] != owned.one("NStringCh")[1]
                   or any(k.startswith("NStrOrient") and k != "NStrOrient1" and owned.one(k)[1] != "0" for k in owned.fields),
                   "Grouped authoring requires verified single-orientation exclusive branches")
        profiles.append({"id": int(orientation_id), "subarray_id": int(identifier), "module_total": int(series * strings),
                         "tilt_deg": tilt, "field_azimuth_deg": azimuth, "azimuth_deg": (180.0 + azimuth) % 360.0, "pan_name": pan_name})
    if len(arrays) > 1:
        _vfail(any(p["id"] < 1 for p in profiles), "Grouped authoring requires positive source orientations")
    if len(arrays) == 1 or len({p["id"] for p in profiles}) == len(profiles):
        for p in profiles:
            p.pop("subarray_id", None)
    profiles.sort(key=lambda item: (item["id"], item.get("subarray_id", item["id"])))
    sit = next((b for b in blocks if b.object_type == "pvSite" and b.path == "PVObject_SiteSimul"), None)
    _vfail(sit is None, "Requires an embedded pvSite record for geographic coverage")
    latitude = _finite(float(sit.one("Latitude")[1]), "Latitude", minimum=-90.0, maximum=90.0)
    longitude, altitude = _finite(float(sit.one("Longitude")[1]), "Longitude", minimum=-180.0, maximum=180.0), _finite(float(sit.one("Altitude")[1]), "Altitude")
    _vfail(latitude <= 0, "The azimuth conversion (180 + FieldAzim) % 360 is only verified for the northern hemisphere; a non-positive site latitude stops here")
    result = {**{k: profiles[0][k] for k in ("tilt_deg", "field_azimuth_deg", "azimuth_deg")},
              "module_total": sum(p["module_total"] for p in profiles), "pan_name": profiles[0]["pan_name"],
              "site": {"latitude": latitude, "longitude": longitude, "altitude": altitude}}
    if len(profiles) > 1:
        result["orientations"] = profiles
    return result


def rack_mesh(profile):
    """Positive rectangle: local origin at low south-west corner, +Y runs up the slope."""
    tilt, span, slope = math.radians(profile["tilt_deg"]), profile["column_span_m"], profile["slope_span_m"]
    down, drop = slope * math.cos(tilt), slope * math.sin(tilt)
    for name, value in (("down_slope_m", down), ("drop_m", drop)):
        _vfail(not math.isfinite(value) or value < 0 or (name == "down_slope_m" and value == 0), f"Derived {name} is outside the fixed-table geometry range")
    return [(0.0, 0.0, 0.0), (span, 0.0, 0.0), (span, down, drop), (0.0, down, drop)], [(0, 1, 2), (0, 2, 3)]

def _append_mesh(parent, geometry_id, points, faces):
    geometry = _el(parent, NS, "geometry", {"id": geometry_id})
    mesh = _el(geometry, NS, "mesh")
    array = _el(mesh, NS, "source", {"id": geometry_id + "-positions"})
    _el(array, NS, "float_array", {"id": geometry_id + "-positions-array", "count": str(len(points) * 3)}, " ".join(_num(axis) for point in points for axis in point))
    accessor = _el(_el(array, NS, "technique_common"), NS, "accessor", {"source": "#" + geometry_id + "-positions-array", "count": str(len(points)), "stride": "3"})
    for axis in ("X", "Y", "Z"):
        _el(accessor, NS, "param", {"name": axis, "type": "float"})
    _el(_el(mesh, NS, "vertices", {"id": geometry_id + "-vertices"}), NS, "input", {"semantic": "POSITION", "source": "#" + geometry_id + "-positions"})
    triangles = _el(mesh, NS, "triangles", {"count": str(len(faces))})
    _el(triangles, NS, "input", {"semantic": "VERTEX", "source": "#" + geometry_id + "-vertices", "offset": "0"})
    _el(triangles, NS, "p", text=" ".join(str(v) for face in faces for v in face))
    return geometry

def _pv_extra(parent):
    return _el(_el(parent, NS, "extra"), NS, "technique", {"profile": "PVCollada-2.0"})

def _rack_origin(house, layout):
    """Return low south-west table corner coordinates."""
    if house["kind"] == "mesh":
        return layout["origin_m"]
    margin = layout["edge_margin_m"]
    if house["kind"] == "flat":
        return [margin, margin, house["eave_height_m"] + layout["clearance_m"]]
    pitch, along = math.radians(house["pitch_deg"]), margin * math.cos(math.radians(house["pitch_deg"]))
    _vfail(along + layout["slope_span_m"] * math.cos(math.radians(layout["tilt_deg"])) > house["width_m"] / 2.0,
           "edge_margin_m leaves no room for the table before the ridge")
    return [margin, along, house["eave_height_m"] + margin * math.sin(pitch) + layout["clearance_m"]]

def check_mesh_fit(house, layout, corners, points):
    roof = next((p for p in house["meshes"] if p["name"] == layout["roof_mesh"]), None)
    _vfail(roof is None, "roof_mesh must reference an existing house mesh name")
    vertices, faces = roof["vertices"], roof["triangles"]
    a = vertices[faces[0][0]]
    normal = _normal(*(vertices[i] for i in faces[0]))
    _vfail(normal[2] <= TOL, "The supporting roof mesh must face upward")
    _vfail(_dot(normal, _normal(*points[:3])) < 1.0 - TOL, "Supporting roof normal must match the source fixed PV plane")
    _vfail(any(abs(_dot(normal, _sub(v, a))) > TOL for v in vertices), "The supporting roof mesh must be planar")
    _vfail(any(_dot(normal, _normal(*(vertices[i] for i in f))) < 1.0 - TOL for f in faces), "Supporting roof triangles must face consistently upward")
    for x, y, z in corners:
        roof_z = a[2] - (normal[0] * (x - a[0]) + normal[1] * (y - a[1])) / normal[2]
        _vfail(z < roof_z - TOL, "PV corner sinks below the selected roof plane")
        _vfail(not any(_inside_triangle((x, y, roof_z), *(vertices[i] for i in f)) for f in faces), "PV corner projects outside the supporting roof mesh")

def check_fit(house, layout, origin, points):
    """Check four projected corners against the house roof or supporting mesh."""
    corners = [(origin[0] + p[0], origin[1] + p[1], origin[2] + p[2]) for p in points]
    _vfail(any(not math.isfinite(v) for c in corners for v in c), "Table corner is not finite")
    if house["kind"] == "mesh":
        return check_mesh_fit(house, layout, corners, points)
    _vfail(max(c[0] for c in corners) > house["length_m"] + TOL, "Table projects past the house end")
    if house["kind"] == "flat":
        _vfail(max(c[1] for c in corners) > house["width_m"] + TOL, "Table projects past the house side")
        _vfail(min(c[2] for c in corners) < house["eave_height_m"] - TOL, "Table sinks below the flat roof surface")
        return
    _vfail(abs(layout["tilt_deg"] - house["pitch_deg"]) > TOL, "Gable roof requires the PV tilt to equal the roof pitch")
    half, slope = house["width_m"] / 2.0, math.tan(math.radians(house["pitch_deg"]))
    for _, y, z in corners:
        _vfail(not -TOL <= y <= half + TOL, "Table corner is not on the front roof face")
        _vfail(z < house["eave_height_m"] + y * slope - TOL, "Table corner sinks below the front roof plane")

def _els(parent, ns, items):
    for tag_name, text in items:
        _el(parent, ns, tag_name, text=text)

def build_scene(house, tables, modules, source, created, recipe=None, obstacles=None):
    """Build minimal COLLADA document with shared rotation node, house meshes, obstacles, and PV racks."""
    ET.register_namespace("", NS)
    ET.register_namespace("pv", PV)
    root = ET.Element(_tag(NS, "COLLADA"), {"version": "1.5.0"})
    asset = _el(root, NS, "asset")
    _el(_el(asset, NS, "contributor"), NS, "authoring_tool", text=AUTHORING_TOOL)
    coverage = _el(_el(asset, NS, "coverage"), NS, "geographic_location")
    _els(coverage, NS, (("longitude", _num(source["site"]["longitude"])), ("latitude", _num(source["site"]["latitude"]))))
    _el(coverage, NS, "altitude", {"mode": "absolute"}, _num(source["site"]["altitude"]))
    _els(asset, NS, (("created", created), ("modified", created)))
    if recipe is not None:
        _el(asset, NS, "subject", text=json.dumps(recipe, ensure_ascii=True, separators=(",", ":"), allow_nan=False))
    _el(asset, NS, "unit", {"meter": "1", "name": "m"})
    _el(asset, NS, "up_axis", text="Z_UP")
    _els(_el(_el(_el(_pv_extra(asset), PV, "components"), PV, "modules"), PV, "module", {"id": "ModuleModel1"}), PV, (
        ("name", modules["name"]), ("nom_power", _num(modules["nom_power"])), ("length", _num(modules["length_m"] * 1000.0)),
        ("width", _num(modules["width_m"] * 1000.0)), ("depth", _num(modules["depth_m"] * 1000.0))))
    geometries = _el(root, NS, "library_geometries")
    parts = house["meshes"] if house["kind"] == "mesh" else [{"name": "House", "vertices": house_mesh(house)[0], "triangles": house_mesh(house)[1]}]
    for prefix, items in (("House", parts), ("Obstacle", obs_list := list(obstacles or ()))):
        for i, item in enumerate(items, 1):
            _append_mesh(geometries, f"{prefix}Part{i}", item["vertices"], item["triangles"]).set("name", item["name"])
    nodes = _el(root, NS, "library_nodes")
    for i, layout in enumerate(tables, 1):
        rack = _append_mesh(geometries, f"Rack{i}", *rack_mesh(layout))
        _els(_el(_pv_extra(rack), PV, "rack"), PV, (
            ("rack_type", "fixed_tilt"), ("row_spacing", _num(layout["row_spacing_m"])), ("column_spacing", _num(layout["column_spacing_m"])),
            ("module_rows", str(layout["module_rows"])), ("module_columns", str(layout["module_columns"])),
            ("module_orientation", layout["orientation"]), ("tilt", _num(layout["tilt_deg"])),
            ("azimuth", _num(layout.get("azimuth_deg", source["azimuth_deg"]))), ("module_id", "ModuleModel1")))
        table_node = _el(nodes, NS, "node", {"id": f"TableModel{i}"})
        _el(_pv_extra(_el(table_node, NS, "instance_geometry", {"url": f"#Rack{i}"})), PV, "instance_rack", {"id": f"rackInst{i}"})
        _el(_el(_pv_extra(table_node), PV, "table"), PV, "type", text="fixed")
    shared = _el(_el(_el(root, NS, "library_visual_scenes"), NS, "visual_scene", {"id": "VisualSceneNode"}), NS, "node", {"id": "SceneRoot"})
    turn = 180.0 - source["azimuth_deg"]
    _el(shared, NS, "rotate", text="0 0 1 " + _num(turn))
    for prefix, items in (("House", parts), ("Obstacle", obs_list)):
        for i, item in enumerate(items, 1):
            _el(_el(shared, NS, "node", {"id": f"{prefix}Node{i}", "name": item["name"]}), NS, "instance_geometry", {"url": f"#{prefix}Part{i}"})
    summaries = []
    for i, layout in enumerate(tables, 1):
        origin = _rack_origin(house, layout)
        pv_node = _el(shared, NS, "node", {"id": f"PVTable{i}", "name": layout.get("name", "PV table")})
        _el(pv_node, NS, "translate", text=" ".join(_num(v) for v in origin))
        if "rotation_deg" in layout:
            _el(pv_node, NS, "rotate", text="0 0 1 " + _num(layout["rotation_deg"]))
        arr = _el(_el(_pv_extra(_el(pv_node, NS, "instance_node", {"url": f"#TableModel{i}"})),
                      PV, "instance_table", {"id": f"Table{i}"}), PV, "instance_racks_array")
        _el(arr, PV, "instance_rack_ref", {"id": f"rackRef{i}", "url": f"#rackInst{i}"})
        summaries.append({
            "name": layout.get("name", "PV table"), "origin_m": origin,
            **({"orientation_id": layout["orientation_id"]} if "orientation_id" in layout else {}),
            "module_total": layout["module_rows"] * layout["module_columns"],
            "corners_m": [[origin[k] + p[k] for k in range(3)] for p in _placed_points(layout)]})
    _el(_el(root, NS, "scene"), NS, "instance_visual_scene", {"url": "#VisualSceneNode"})
    counts = {"house_vertices": sum(len(p["vertices"]) for p in parts), "house_faces": sum(len(p["triangles"]) for p in parts),
              "house_parts": len(parts), "part_names": [p["name"] for p in parts], "rack_vertices": 4 * len(tables),
              "rack_faces": 2 * len(tables), "pv_table_count": len(tables), "tables": summaries, "rotate_deg": turn,
              **({"origin_m": summaries[0]["origin_m"], "corners_m": summaries[0]["corners_m"]} if len(tables) == 1 else {})}
    if obs_list:
        counts.update(obstacle_count=len(obs_list), obstacle_names=[o["name"] for o in obs_list],
                      tree_count=sum(1 for o in obs_list if o["kind"] == "tree"), obstacle_mesh_count=sum(1 for o in obs_list if o["kind"] != "tree"))
    return root, counts

def create_house_pv_scene(store, components, *, project, variant, output_name, house, layout,
                          dry_run=True, module_geometry=None, string_layout=None, obstacles=None, source_variant_bytes=None):
    """Preview or write one new .pvc2; the project, variant and PAN are never modified."""
    result = {"status": "blocked", "stage": "preflight", "dry_run": dry_run, "issues": [], "diagnostics": [],
              "warnings": [], "artifacts": {}, "native_consumption_verified": False, "imported": False}
    with store.lock:
        try:
            _vfail(type(dry_run) is not bool, "Use a strict boolean")
            name = safe_filename(output_name, ".pvc2")
            if source_variant_bytes is not None:
                _vfail(not dry_run, "In-memory source_variant_bytes is only permitted during dry_run preview")
                source_path, original = None, bytes(source_variant_bytes)
            else:
                store._check_project(project)
                source_path = store._path(project, variant)
                original = store._read(source_path)
            arrays, system = store._sections(lines := store._text(original)[1])
            source = source_profile(store, lines, arrays, system, allow_groups=True)
            modules, pan_snapshots = resolve_source_geometry(components, source, module_geometry, layout)
            pocket = house_profile(house)
            obstacle_records = obstacle_profiles(obstacles, existing_names=[m["name"] for m in pocket["meshes"]] if pocket["kind"] == "mesh" else ["House"])
            # Run after the existing field, count and index guards. Keep the
            # original coordinates and check any six-decimal changes as well.
            validate_scene_surfaces(house, obstacles)
            specs = [o["spec"] for o in obstacle_records]
            if ((pocket["kind"] == "mesh" and pocket != house) or any(
                    spec["kind"] == "mesh" and spec != raw for spec, raw in zip(specs, obstacles or ()))):
                validate_scene_surfaces(pocket, specs)
            tables = table_profiles(layout, pocket, modules, source)
            check_tables(pocket, tables)
            binding, binding_state = _string_layout_profile(string_layout, tables)
            declared = {"project": project, "variant": variant, "pan": source["pan_name"], "module_total": source["module_total"]}
            version = 1
            if "orientations" in source:
                orientation_ids = [i["id"] for i in source["orientations"]]
                if len(set(orientation_ids)) == len(orientation_ids):
                    declared["orientations"], version = [{"id": i["id"], "module_total": i["module_total"]} for i in source["orientations"]], 2
                else:
                    declared["owners"], version = [{"subarray_id": i.get("subarray_id", i["id"]), "orientation_id": i["id"], "module_total": i["module_total"]} for i in source["orientations"]], 3
            recipe = {"version": version, "source": declared, "house": {"kind": "mesh"} if pocket["kind"] == "mesh" else house,
                      "layout": layout, **({"obstacles": [o["spec"] for o in obstacle_records]} if obstacle_records else {}),
                      **({"string_layout": binding} if binding is not None else {})}
            root, counts = build_scene(pocket, tables, modules, source, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), recipe, obstacles=obstacle_records or None)
            payload = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            try:
                ET.fromstring(payload)
            except ET.ParseError as exc:
                raise ValueError("Module metadata must be valid XML text") from exc
            target = workspace_file(store.workspace, "UserData", name, ".pvc2")
            if target.parent.is_dir() and any(p.name.casefold() == target.name.casefold() for p in target.parent.iterdir()):
                raise FileExistsError("Choose a new scene file: " + name)
            result.update(
                status="ready", project=project, variant=variant, output=name, modeling_mode="ai-meshes" if pocket["kind"] == "mesh" else "legacy-parametric",
                artifacts={"scene_file": str(target)},
                source={"project": project, "variant": variant, "pan": source["pan_name"], "module_total": source["module_total"],
                        "field_tilt_deg": source["tilt_deg"], "field_azimuth_deg": source["field_azimuth_deg"], "collada_azimuth_deg": source["azimuth_deg"],
                        "latitude": source["site"]["latitude"], **({"orientations": source["orientations"]} if "orientations" in source else {})},
                modules=modules, house=({"kind": "mesh", "part_count": len(pocket["meshes"])} if pocket["kind"] == "mesh" else pocket),
                layout={"tables": tables} if "tables" in layout else tables[0], geometry=counts,
                **({"obstacles": [o["spec"] for o in obstacle_records]} if obstacle_records else {}), bytes=len(payload),
                **({"string_layout_state": binding_state} if binding_state is not None else {}))
            result["warnings"].extend([
                "Module metadata provenance: " + modules["metadata_source"] + ". Geometry uses metres; only pv:module dimensions use millimetres.",
                "Azimuth uses the COLLADA convention (north = 0, clockwise) and is only verified for a northern-hemisphere site. "
                + ("House and table origins use the orientation1 anchor frame; grouped PV nodes additionally inherit their own source-relative Z rotation."
                   if "orientations" in source else "House and table share one parent rotation, so the table translation is expressed in the house local frame.")])
            _vfail(source_path is not None and store._read(source_path) != original, "Source variant changed while preparing the scene file")
            for pan_path, pan_bytes in pan_snapshots:
                _vfail(components._read(pan_path) != pan_bytes, "Source PAN changed while preparing the scene file")
            if dry_run:
                return result
            result["stage"] = "write"
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(payload)
            result.update(status="created", stage="created")
        except SurfaceValidationError as exc:
            # Diagnostics always refer to caller coordinates, even for a
            # failure triggered only by rounding for PVCollada.
            part = next(p for p in [*house.get("meshes", []), *(obstacles or [])] if p["name"] == exc.object_name)
            row = _diagnostic(exc.reason, exc.source_path, str(exc), part=exc.object_name,
                              repair_hint="Check face winding and the indicated edges at six-decimal precision.")
            result["issues"].append(str(exc))
            result["diagnostics"] = [{**row, **_surface_details(exc, part)}]
            result["diagnostics_truncated"] = False
        except (ValueError, OSError, UnicodeError, KeyError, TypeError) as exc:
            result["issues"].append(str(exc))
            result["diagnostics"] = exc.diagnostics if isinstance(exc, SceneValidationError) else [_diagnostic("scene_input", result["stage"], str(exc))]
            if isinstance(exc, SceneValidationError):
                result["diagnostics_truncated"] = exc.truncated
            result["status"] = "failed" if result["stage"] == "write" else "blocked"
            if result["status"] == "failed":
                result["warnings"].append("A partial scene file may exist at the disclosed path; the source project, variant and PAN are unchanged.")
    return result

"""Resolve a multi-roof physical design into the existing PVsyst house task."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from heapq import nsmallest
import math
from typing import Any

from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.project.synthesize import DEFAULT_PAN_NAME, load_site_block
from pvsyst_auto.scene.author import resolve_modules

from ._layout_geometry import native_house, native_table, pack_cells, rectangles
from pvsyst_auto.contracts.layout import InverterLocation, PhysicalLayout
from ._layout_strings import assign_ports, devices_for, locked_strings_for, string_budget, string_candidates, terminals

__all__ = ["PhysicalLayout", "resolve_physical_layout"]


class _NativeTableLimit(ValueError):
    pass


def _check_request(spec):
    mutually_exclusive = ("source_project", "source_variant", "auto_layout", "layout", "string_layout",
                          "orientations", "subarrays", "anchor_azimuth_deg")
    conflicts = [key for key in mutually_exclusive if spec.get(key) is not None]
    if conflicts:
        raise ValueError("physical_layout requires zero-template synthesis and conflicts with " + ", ".join(conflicts))
    if not isinstance(spec.get("house"), dict) or spec["house"].get("kind") != "mesh":
        raise ValueError("physical_layout requires spec.house.kind='mesh' with authored ENU roof meshes")
    if spec.get("shading_mode") not in (None, "module_layout") or spec.get("wiring_mode") not in (None, "existing"):
        raise ValueError("physical_layout requires module_layout shading and existing explicit wiring")
    if (spec.get("roof_evidence") or {}).get("string_routes") is not None:
        raise ValueError("physical_layout generates string_routes; put existing string locks into physical_layout.locked_strings")
    if not spec.get("site_name") or not spec.get("met_name"):
        raise ValueError("physical_layout requires the existing house-task site_name and met_name")


def _lat(store, site_name):
    _, _, rows = load_site_block(workspace_file(store.workspace, "Sites", site_name, ".SIT"))
    latitude = [float(line.split("=", 1)[1]) for line in rows if line.startswith("Latitude=")]
    if len(latitude) != 1 or not 0 < latitude[0] <= 90:
        raise ValueError("The native house task requires one northern-hemisphere latitude in its bound SIT")
    return latitude[0]


def _electrical(options, by_port, devices, pan):
    by_port = dict(sorted(by_port.items()))
    planes, subarray_specs, strings = {}, [], []
    used_by_device = Counter(inverter for inverter, _ in by_port)
    shared_ids = {inv: i for i, inv in enumerate(inv for inv in sorted(used_by_device) if used_by_device[inv] > 1)}
    for owner, (key, members) in enumerate(by_port.items(), 1):
        inverter, port = key
        device = devices[inverter]
        plane = members[0].plane
        orientation = planes.setdefault(plane, len(planes) + 1)
        ac_share = device.ac_kw / (device.declared_mppts or max(used_by_device[inverter], 1))
        subarray_specs.append({"subarray_id": owner, "orientation_id": orientation, "comment": f"{inverter}/{port}",
                               "pan_name": pan, "ond_name": device.ond, "n_mod_serie": options.modules_per_string,
                               "n_string_ch": len(members), "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": True,
                               "power_sharing_inverter_id": shared_ids.get(inverter, -1), "pnom_ac_in_mppt": ac_share})
        for string in members:
            strings.append((len(strings) + 1, owner, orientation, key, string))
    orientations = [{"id": ident, "tilt_deg": plane[0], "azimuth_deg": plane[1]} for plane, ident in planes.items()]
    return orientations, subarray_specs, strings


def _tables(house, obstacles, orientations, subarrays, strings):
    # The native author rotates its local datum into ENU using its first orientation.
    anchor = round(orientations[0]["azimuth_deg"], 3)
    authored, rotated_obstacles = native_house(house, obstacles, anchor)
    owner_orient = {s["subarray_id"]: s["orientation_id"] for s in subarrays}
    grouped = len(subarrays) > 1
    ownership = {cell.id: owner for _, owner, _, _, string in strings for cell in string.cells}
    numbers = {cell.id: number for number, _, _, _, string in strings for cell in string.cells}
    by_block = defaultdict(list)
    for _, _, _, _, string in strings:
        for cell in string.cells:
            by_block[cell.block.table.name].append(cell)
    tables, binding, addresses = [], [], {}
    for _, block_cells in sorted(by_block.items()):
        block = block_cells[0].block
        for row, col, rows, cols, owner, members in rectangles(block_cells, ownership):
            name = f"PV-{len(tables) + 1:03d}"
            entry, support = native_table(block, row, col, rows, cols, anchor, name)
            if grouped:
                entry.update(orientation_id=owner_orient[owner], source_subarray_id=owner)
            tables.append(entry)
            if support:
                authored["meshes"].append(support)
            record = {"name": name, "subarray_id": owner, "cells": []}
            for cell in members:
                addr = {"table": name, "row": cell.row - row + 1, "col": cell.col - col + 1}
                addresses[cell.id] = addr
                record["cells"].append({"row": addr["row"], "col": addr["col"], "global_string": numbers[cell.id]})
            binding.append(record)
    if len(tables) > 64:
        raise _NativeTableLimit(f"Selected strings need {len(tables)} native tables (limit 64); reduce target or table fragmentation")
    if len(authored["meshes"]) > 128:
        raise _NativeTableLimit("Native house mesh limit exceeded after adding tilted rack support planes")
    return authored, rotated_obstacles, tables, binding, addresses


def _routes(strings, devices, locations, addresses, options):
    routes = []
    for number, _, _, (inverter, port_id), string in strings:
        series = [addresses[c.id] for c in string.cells]
        if not options.allow_cross_table and len({cell["table"] for cell in series}) > 1:
            raise ValueError(f"String {string.id} would cross native tables after owner partitioning")
        lock = string.lock
        route = {"global_string": number, "series_order": series,
                 "reference": f"v0.70 physical layout / {string.id} / {'locked' if lock else 'proposed'} series order"}
        if lock and lock.series_links:
            route["series_links"] = [{"after_module": i, "via_enu_m": pts} for i, pts in sorted(lock.series_links.items())]
        port = next(p for p in devices[inverter].ports if p.id == port_id)
        for side, (point, via, _) in terminals(string, port, locations[inverter]).items():
            terminal = {"terminal": f"{inverter}/{port.id}/{side}"}
            if point is not None:
                terminal["terminal_enu_m"] = point
            if via is not None:
                terminal["via_enu_m"] = via
            route[side] = terminal
        routes.append(route)
    return routes


def _compile(store, spec, options, house, assignment, devices, pan):
    from .house import _prepare

    _, by_port, locations = assignment
    orientations, subarrays, strings = _electrical(options, by_port, devices, pan)
    authored, obstacles, tables, binding, addresses = _tables(house, spec.get("obstacles"), orientations, subarrays, strings)
    routes = _routes(strings, devices, locations, addresses, options)
    evidence = dict(spec.get("roof_evidence") or {})
    evidence["string_routes"] = routes
    resolved = {**spec, "pan_name": pan, "house": authored, "layout": {"tables": tables},
                "string_layout": {"tables": binding}, "roof_evidence": evidence,
                "orientations": orientations, "subarrays": subarrays, "shading_mode": "module_layout", "wiring_mode": "existing"}
    if obstacles:
        resolved["obstacles"] = obstacles
    _, plan = _prepare(store, store.components, resolved)
    mapping = plan["_roof_evidence"]["module_mapping"]
    native_cells = {(m["table"], m["row"], m["col"]): m for m in mapping["modules"]}
    native_strings = {s["global_string"]: s for s in mapping["strings"]}
    for number, owner, _, _, string in strings:
        native = native_strings[number]
        for cell in string.cells:
            addr = addresses[cell.id]
            actual = native_cells[addr["table"], addr["row"], addr["col"]]
            if actual["subarray_id"] != owner or actual["global_string"] != number:
                raise ValueError(f"Native ownership differs for {cell.id}")
            if math.dist(actual["center_enu_m"], cell.center) > 0.002:
                raise ValueError(f"Native angle precision shifts module {cell.id} by more than 2 mm")
        if options.max_series_link_m is not None and any(
            seg["length_m"] > options.max_series_link_m + 1e-9 for seg in native["wiring"]["series_segments"]
        ):
            raise ValueError(f"Native coordinate projection exceeds max_series_link_m for {string.id}")
        if options.max_home_run_estimate_m is not None and any(
            run["length_m"] is None or run["length_m"] > options.max_home_run_estimate_m + 1e-9
            for run in native["wiring"]["terminal_runs"].values()
        ):
            raise ValueError(f"Native coordinate projection exceeds max_home_run_estimate_m for {string.id}")
    return resolved, strings, addresses, native_cells, native_strings, locations, plan["nominal_dc_kw"]


def _location_lengths(location, strings, ports):
    return [length for string in strings
            for _, _, length in terminals(string, ports[string.id], location).values()]


def _survey_candidates(device, house, in_scope, groups):
    """Geometric candidates for review when no surveyed inverter coordinates were supplied."""
    if device.model.candidates or not in_scope:
        return []
    roofs = {cell.block.roof.roof_mesh for string in in_scope for cell in string.cells}
    points = {tuple(pt) for mesh in house["meshes"] if mesh["name"] in roofs for pt in mesh["vertices"]}
    preliminary = []
    ends = [cell.center for string in in_scope for cell in (string.cells[0], string.cells[-1])]
    centroid = [math.fsum(axis) / len(ends) for axis in zip(*ends)]
    for point in nsmallest(12, points, key=lambda pt: (math.dist(pt, centroid), pt)):
        location = InverterLocation(id="generated", position_enu_m=list(point))
        total = math.fsum(_location_lengths(location, in_scope, groups))
        preliminary.append((total, point))
    return [{"id": f"roof-point-{i:02d}", "position_enu_m": list(point),
             "total_home_run_estimate_m": round(total, 6), "eligible": False,
             "basis": "roof_mesh_vertex_for_survey"}
            for i, (total, point) in enumerate(sorted(preliminary)[:4], 1)]


def _report(compiled, options, cells, availability, devices, pending, house):
    resolved, strings, addresses, native_cells, native_strings, locations, dc_kw = compiled
    used = {c.id: (n, s.id) for n, _, _, _, s in strings for c in s.cells}
    modules = []
    for cell in cells.values():
        addr = addresses.get(cell.id)
        native = native_cells[addr["table"], addr["row"], addr["col"]] if addr else None
        number, string_id = used.get(cell.id, (None, None))
        modules.append({"module_id": cell.id, "building_id": cell.building, "roof_mesh": cell.block.roof.roof_mesh,
                        "candidate_block_id": cell.block.table.name, "grid_row": cell.row, "grid_col": cell.col,
                        "center_enu_m": list(native["center_enu_m"] if native else cell.center),
                        "tilt_deg": cell.plane[0], "azimuth_deg": cell.plane[1],
                        "sampled_shade_fraction": None if cell.shade_fraction is None else round(cell.shade_fraction, 6),
                        "cell": addr, "string_id": string_id, "global_string": number,
                        "subarray_id": native["subarray_id"] if native else None})
    string_rows, group_rows, inv_counts = [], {}, Counter()
    for number, owner, orientation, (inverter, port), string in strings:
        native = native_strings[number]
        route = native["wiring"]
        runs = {polarity: run | {"from": list(run["from"])} for polarity, run in route["terminal_runs"].items()}
        if not string.lock:
            pending.append({"code": "series_order_proposed", "string_id": string.id})
        if any(r["length_m"] is None for r in route["terminal_runs"].values()):
            pending.append({"code": "terminal_coordinates_missing", "string_id": string.id})
        inv_counts[inverter] += 1
        group = group_rows.setdefault(owner, {"subarray_id": owner, "orientation_id": orientation, "inverter_id": inverter,
                                              "port_id": port, "string_ids": [], "building_ids": set()})
        group["string_ids"].append(string.id)
        group["building_ids"].update(string.buildings)
        fractions = [c.shade_fraction for c in string.cells if c.shade_fraction is not None]
        string_rows.append({"string_id": string.id, "global_string": number, "subarray_id": owner,
                            "module_ids": [c.id for c in string.cells], "building_ids": sorted(string.buildings),
                            "inverter_id": inverter, "port_id": port, "cross_table": native["cross_table"],
                            "series_order_basis": "user_locked" if string.lock else "proposed",
                            "inverter_lock": string.lock.inverter_id if string.lock else None,
                            "port_lock": string.lock.port_id if string.lock else None,
                            "sampled_shade_fraction_range": [round(min(fractions), 6), round(max(fractions), 6)] if fractions else None,
                            "negative_module_id": string.cells[0].id, "positive_module_id": string.cells[-1].id,
                            "series_length_estimate_m": route["series_length_m"], "terminal_runs": runs,
                            "total_length_estimate_m": route["estimated_total_m"]})
    inverters = []
    assignments = defaultdict(list)
    string_ports = {}
    for _, _, _, (inv, port_id), string in strings:
        assignments[inv].append(string)
        string_ports[string.id] = next(p for p in devices[inv].ports if p.id == port_id)
    for inv, device in devices.items():
        if device.auto and inv not in inv_counts:
            continue
        location = locations.get(inv)
        if inv in inv_counts and (location is None or not device.model.locked_location_id):
            pending.append({"code": "inverter_location_unconfirmed", "inverter_id": inv})
        if inv in inv_counts and device.ac_basis == "native_default":
            pending.append({"code": "native_ac_rating_default", "inverter_id": inv, "kw": device.ac_kw})
        if location and (device.model.body_size_m is None or location.available_size_m is None):
            pending.append({"code": "inverter_enclosure_fit_unconfirmed", "inverter_id": inv})
        candidates = []
        for candidate in sorted(device.model.candidates, key=lambda c: c.id):
            lengths = _location_lengths(candidate, assignments[inv], string_ports)
            limit = options.max_home_run_estimate_m
            candidates.append(candidate.model_dump(mode="json") | {
                "eligible": candidate in device.locations and (limit is None or all(x <= limit + 1e-9 for x in lengths)),
                "total_home_run_estimate_m": round(math.fsum(lengths), 6) if lengths else None,
            })
        inverters.append({"inverter_id": inv, "ond_name": device.ond, "used_strings": inv_counts[inv],
                          "nominal_ac_kw": device.ac_kw, "ac_rating_basis": device.ac_basis,
                          "capacity_strings": device.capacity,
                          "location_basis": "user_locked" if location and device.model.locked_location_id else
                          "proposed" if location else "undetermined", "location_id": location.id if location else None,
                          "position_enu_m": location.position_enu_m if location else None,
                          "body_size_m": device.model.body_size_m,
                          "generated_candidates": _survey_candidates(device, house, assignments[inv], string_ports),
                          "candidates": candidates,
                          "ports": [p.model_dump(mode="json", exclude_none=True) | {
                              "assigned_strings": len(next((g["string_ids"] for g in group_rows.values()
                                                           if g["inverter_id"] == inv and g["port_id"] == p.id), []))}
                              for p in device.ports]})
    used_by_roof = Counter(m["roof_mesh"] for m in modules if m["global_string"] is not None)
    for row in availability:
        row["installed_positions"] = used_by_roof[row["roof_mesh"]]
        row["unused_positions"] = row["available_positions"] - row["installed_positions"]
    for group in group_rows.values():
        inv, port_id = group["inverter_id"], group["port_id"]
        port = next(p for p in devices[inv].ports if p.id == port_id)
        for polarity in ("negative", "positive"):
            if locations[inv] is not None and getattr(port, polarity + "_offset_enu_m") is None:
                pending.append({"code": "inverter_position_used_as_terminal_proxy", "inverter_id": inv,
                                "port_id": port_id, "polarity": polarity})
    plane_by_id = {entry["id"]: entry for entry in resolved["orientations"]}
    groups = []
    for owner, group in group_rows.items():
        ranges = [s["sampled_shade_fraction_range"] for s in string_rows
                  if s["subarray_id"] == owner and s["sampled_shade_fraction_range"] is not None]
        plane = plane_by_id[group["orientation_id"]]
        groups.append(group | {"building_ids": sorted(group["building_ids"]), "tilt_deg": plane["tilt_deg"],
                               "azimuth_deg": plane["azimuth_deg"], "sampled_shade_fraction_range":
                               [min(v[0] for v in ranges), max(v[1] for v in ranges)] if ranges else None})
    return {"status": "ready", "projection": "pvsyst_explicit_module_layout",
            "module_count": len(used), "available_module_count": len(modules), "string_count": len(strings),
            "nominal_dc_kw": dc_kw, "nominal_ac_kw": math.fsum(devices[i].ac_kw for i in inv_counts),
            "table_count": len(resolved["layout"]["tables"]), "roofs": availability,
            "modules": modules, "strings": string_rows, "inverters": inverters, "groups": groups,
            "constraints": {"modules_per_string": options.modules_per_string, "target_strings": options.target_strings,
                            "max_strings": options.max_strings, "max_dc_kw": options.max_dc_kw,
                            "max_ac_kw": options.max_ac_kw,
                            "allow_cross_table": options.allow_cross_table, "allow_cross_building": options.allow_cross_building,
                            "max_series_link_m": options.max_series_link_m,
                            "max_home_run_estimate_m": options.max_home_run_estimate_m},
            "unconfirmed": pending, "shade_basis": "sampled_obstacle_and_building_meshes",
            "route_basis": "module_centres_and_supplied_waypoints_in_enu"}


def resolve_physical_layout(store, spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a native house-task spec and physical planning report without writing to the workspace.

    ``store`` is the house-task VariantStore. A missing physical_layout is a pass-through.
    Invalid or infeasible declarations raise ValueError before any project or CLI effect.
    """
    if spec.get("physical_layout") is None:
        return {k: deepcopy(v) for k, v in spec.items() if k != "physical_layout"}, {"status": "not_requested"}
    source = deepcopy(spec)
    options = PhysicalLayout.model_validate(source.pop("physical_layout"))
    _check_request(source)
    pan = source.get("pan_name") or DEFAULT_PAN_NAME
    module, _ = resolve_modules(store.components, pan, source.get("module_geometry"))
    latitude = _lat(store, source["site_name"])
    house, cells, availability = pack_cells(source, options, module, latitude)
    locked, reserved = locked_strings_for(cells, options)
    string_kw = options.modules_per_string * (module["nom_power"] / 1000.0)
    budget = string_budget(options, string_kw)
    available = min(len(cells) // options.modules_per_string, budget)
    if not available or (options.target_strings and available < options.target_strings):
        raise ValueError("Packed roof cells cannot reach the requested complete-string capacity")
    pending = [{"code": "cable_installation_path_unconfirmed"}]
    for roof in options.roofs:
        if roof.setback_m is None:
            pending.append({"code": "roof_setback_assumed", "roof_mesh": roof.roof_mesh, "m": 0.3})
        if roof.obstacle_clearance_m is None and source.get("obstacles"):
            pending.append({"code": "obstacle_clearance_assumed", "roof_mesh": roof.roof_mesh, "m": 0.2})
        if roof.mount == "flat_tilted" and roof.tilt_deg is None:
            pending.append({"code": "rack_tilt_assumed", "roof_mesh": roof.roof_mesh, "deg": 15.0})
        if roof.mount == "flat_tilted" and roof.pitch_m is None:
            pending.append({"code": "rack_pitch_estimated", "roof_mesh": roof.roof_mesh})
    evidence = source.get("roof_evidence") or {}
    if evidence.get("obstacle_inventory") != "complete":
        pending.append({"code": "obstacle_inventory_incomplete"})
    if not evidence.get("local_elevation_datum"):
        pending.append({"code": "elevation_datum_unconfirmed"})
    if evidence.get("geometry_basis") in (None, "unspecified"):
        pending.append({"code": "geometry_basis_unconfirmed"})
    devices = devices_for(store, source, options, pan, string_kw, available, pending)
    attempts, rejected = [], []
    minimum = max(1, len(locked), sum(p.exact_strings or 0 for d in devices.values() for p in d.ports))
    for candidates in string_candidates(cells, options, locked, reserved):
        low, high = minimum, available
        search_budget = high
        while low <= search_budget <= high:
            assignment = assign_ports(candidates, devices, options, search_budget)
            if assignment is None:
                break
            selected = -assignment[0][0]
            try:
                compiled = _compile(store, source, options, house, assignment, devices, pan)
            except _NativeTableLimit as exc:
                rejected.append(exc)
                if options.target_strings is not None:
                    break
                high = selected - 1
            except ValueError as exc:
                rejected.append(exc)
                break
            else:
                attempts.append((assignment[0], compiled))
                if selected < search_budget or selected == available:
                    break
                low = selected + 1
            search_budget = (low + high) // 2
        if attempts and -min(result[0][0] for result in attempts) == available:
            break
    if not attempts:
        if rejected:
            raise rejected[0]
        raise ValueError("No compatible string and port allocation found for the supplied capacities and locks")
    _, compiled = min(attempts, key=lambda x: x[0])
    if rejected and any(isinstance(exc, _NativeTableLimit) for exc in rejected) and len(compiled[1]) < available:
        pending.append({"code": "layout_trimmed_for_native_table_limit", "selected_strings": len(compiled[1])})
    report = _report(compiled, options, cells, availability, devices, pending, house)
    return compiled[0], report

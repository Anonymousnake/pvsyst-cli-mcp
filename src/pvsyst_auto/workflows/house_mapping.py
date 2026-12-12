"""Traceable module and string evidence for the authored roof and native readback."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import dist, fsum

from pvsyst_auto.scene.roof_contacts import roof_obstacle_contacts


def _cell_key(cell):
    return cell["table"], cell["row"], cell["col"]


def _polyline(points):
    return round(fsum(dist(a, b) for a, b in zip(points, points[1:])), 6)


def _compose_route(string, modules, route, issues):
    positions = {_cell_key(module): module["center_enu_m"] for module in modules}
    sequence = [_cell_key(cell) for cell in (route.get("series_order") or [])]
    declared_order = bool(sequence)
    if declared_order and (len(sequence) != len(positions) or set(sequence) != set(positions)):
        issues.append({"code": "series_order_membership_conflict", "global_string": string,
                       "missing": sorted(set(positions) - set(sequence)), "foreign": sorted(set(sequence) - set(positions)),
                       "repeated": sorted(cell for cell, count in Counter(sequence).items() if count > 1)})
        return None
    if not declared_order:
        # Stable authored-table/row/column reference order. The physical series
        # sequence is unknown and this geometric estimate carries no route claim.
        sequence = list(positions)
    declared_links = {}
    for link in route.get("series_links") or []:
        hop = link["after_module"]
        if not declared_order or not 1 <= hop < len(sequence) or hop in declared_links:
            issues.append({"code": "invalid_series_link", "global_string": string, "after_module": hop})
        else:
            declared_links[hop] = link["via_enu_m"]
    segments = []
    for hop, (left, right) in enumerate(zip(sequence, sequence[1:]), 1):
        via = declared_links.get(hop, [])
        segments.append({"from": left, "to": right, "quality": "declared_waypoints" if hop in declared_links else "straight_center_estimate",
                         "via_enu_m": via, "length_m": _polyline([positions[left], *via, positions[right]]),
                         "cross_table": left[0] != right[0]})
    runs = {}
    for polarity, cell in (("negative", sequence[0]), ("positive", sequence[-1])):
        termination = route.get(polarity) or {}
        destination = termination.get("terminal_enu_m")
        waypoints = termination.get("via_enu_m") or []
        length = (_polyline([positions[cell], *waypoints, destination])
                  if declared_order and destination is not None else None)
        if length is not None:
            status = "declared_waypoints" if "via_enu_m" in termination else "straight_center_estimate"
        elif not declared_order:
            status = "series_end_module_unspecified"
        else:
            status = "terminal_coordinate_unspecified"
        runs[polarity] = {"terminal": termination.get("terminal"), "terminal_enu_m": destination,
                          "via_enu_m": waypoints, "from": cell if declared_order else None,
                          "quality": status, "length_m": length}
    series_m = round(fsum(link["length_m"] for link in segments), 6)
    run_lengths = [run["length_m"] for run in runs.values()]
    return {"reference": route.get("reference"), "series_order_basis": "declared_negative_to_positive" if declared_order else "reference_table_row_column",
            "series_order": sequence, "series_segments": segments, "series_length_m": series_m, "terminal_runs": runs,
            "cross_table_series_length_m": round(fsum(link["length_m"] for link in segments if link["cross_table"]), 6),
            "declared_series_length_m": round(fsum(link["length_m"] for link in segments if link["quality"] == "declared_waypoints"), 6),
            "estimated_total_m": (round(series_m + fsum(run_lengths), 6) if None not in run_lengths else None)}


def _requested_members(scene, binding, ranges):
    tables = {table.name: table for table in scene.tables}
    assignment, duplicate_cells, issues = {}, set(), []
    valid_tables = set()
    string_owners = {number: (owner, modules) for owner, (first, last, modules) in ranges.items()
                     for number in range(first, last + 1)}
    if binding is None:
        return assignment, issues, string_owners
    for item in binding["tables"]:
        name, owner = item["name"], item["subarray_id"]
        table = tables.get(name)
        if table is None:
            issues.append({"code": "unknown_table", "table": name})
            continue
        if name in valid_tables:
            issues.append({"code": "repeated_table_binding", "table": name})
        valid_tables.add(name)
        if owner != table.subarray_id:
            issues.append({"code": "table_subarray_conflict", "table": name, "declared_subarray": owner, "expected_subarray": table.subarray_id})
        for cell in item["cells"]:
            row, col, number = cell["row"], cell["col"], cell["global_string"]
            key = name, row, col
            if not (1 <= row <= table.module_rows and 1 <= col <= table.module_columns):
                issues.append({"code": "cell_outside_grid", "cell": key})
                continue
            if key in assignment or key in duplicate_cells:
                issues.append({"code": "repeated_module_assignment", "cell": key, "strings": [assignment.pop(key, None), number]})
                duplicate_cells.add(key)
                continue
            assignment[key] = number or None
            if number and string_owners.get(number, (None,))[0] != owner:
                issues.append({"code": "string_subarray_conflict", "cell": key, "global_string": number, "declared_subarray": owner})
    return assignment, issues, string_owners


def build_roof_module_evidence(scene, binding, string_ranges, *, mode, wiring_basis, routes=()):
    """Join authored ENU cells, modeled contact evidence, and source-circuit string IDs."""
    membership, issues, owners = _requested_members(scene, binding, string_ranges)
    contacts, geometry = roof_obstacle_contacts(scene)
    modules = []
    for table in scene.tables:
        for row in range(1, table.module_rows + 1):
            for col in range(1, table.module_columns + 1):
                cell = table.name, row, col
                modules.append({"table": table.name, "surface_id": table.parent_surface_id, "row": row, "col": col,
                                "subarray_id": table.subarray_id, "global_string": membership.get(cell),
                                "center_enu_m": table.cell_center_enu(row, col), "obstacle_contacts": contacts.get(cell, [])})
    result = {"membership_basis": wiring_basis if binding is not None else (
                  "pending_native_readback" if mode == "module_layout" else "aggregate_subarray_only"),
              "contact_geometry": geometry, "modules": modules}
    _set_strings(result, owners, routes, issues, check_members=mode == "module_layout" and binding is not None)
    return result


def _set_strings(report, owners, routes, issues, *, check_members):
    members = defaultdict(list)
    unassigned = []
    for module in report["modules"]:
        if (number := module["global_string"]) is None:
            if check_members:
                unassigned.append(_cell_key(module))
        else:
            members[number].append(module)
    if unassigned:
        issues.append({"code": "unassigned_modules", "count": len(unassigned), "cells": unassigned})
    declared_routes = {}
    for route in routes:
        number = route["global_string"]
        if number not in owners or number in declared_routes:
            issues.append({"code": "unknown_or_repeated_route_string", "global_string": number})
        else:
            declared_routes[number] = route
    strings = []
    for number, (owner, expected) in sorted(owners.items()):
        cells = members[number]
        tables = sorted({module["table"] for module in cells})
        route = None
        if check_members and len(cells) != expected:
            issues.append({"code": "string_module_count_conflict", "global_string": number,
                           "expected": expected, "mapped": len(cells)})
        elif check_members and cells:
            route = _compose_route(number, cells, declared_routes.get(number, {}), issues)
        strings.append({"global_string": number, "subarray_id": owner, "expected_module_count": expected,
                        "mapped_module_count": len(cells) if check_members else None,
                        "tables": tables, "cross_table": len(tables) > 1 if check_members else None,
                        "wiring": route})
    report["strings"], report["issues"] = strings, issues
    report["summary"] = {"module_count": len(report["modules"]), "mapped_module_count": sum(map(len, members.values())),
                         "contact_module_count": sum(bool(m["obstacle_contacts"]) for m in report["modules"]),
                         "contact_obstacle_count": len({contact["obstacle"] for module in report["modules"] for contact in module["obstacle_contacts"]}),
                         "cross_table_string_count": sum(item["cross_table"] is True for item in strings),
                         "strings_with_both_terminal_lengths": sum(item["wiring"] is not None and item["wiring"]["estimated_total_m"] is not None for item in strings),
                         "issue_count": len(issues)}
    report["limitations"] = [
        "Search covers authored module reference planes and declared obstacles; this is a contact check, not a clearance or shade simulation.",
        "Module centres proxy junction-box locations. Reference series order and straight segments are geometric estimates; slack, conductor specs and actual routing are unverified.",
        "Electrical branch and terminal assignments apply only where declared. Route estimates do not change native wiring or convert distance into resistive loss.",
    ]


def bind_stored_roof_modules(report, stored_by_name, *, routes=()):
    """Populate legacy implicit membership or verify explicit membership from native cells."""
    implicit = report["membership_basis"] == "pending_native_readback"
    owners = {item["global_string"]: (item["subarray_id"], item["expected_module_count"]) for item in report["strings"]}
    for module in report["modules"]:
        table, row, col = _cell_key(module)
        number = stored_by_name.get(table, {}).get((row, col))
        if (owners.get(number, (None,))[0] != module["subarray_id"]
                or (not implicit and number != module["global_string"])):
            raise ValueError(f"Stored roof module string differs at {table} ({row}, {col})")
        module["global_string"] = number
    if implicit:
        report["membership_basis"] = "native_implicit_module_layout"
        _set_strings(report, owners, routes, [], check_members=True)
        if report["issues"]:
            raise ValueError("Stored implicit roof map disagrees with source string inventory")
    report["stored_membership_verified"] = True


def roof_module_export_summary(report, manifest):
    """Reference the existing atomic task manifest that contains all module and string rows."""
    return {"format": "json", "path": str(manifest), "json_pointer": "/roof_evidence/module_mapping",
            "written_by": "confirmed_house_task", "coordinate_frame": "local east/north/up", "length_unit": "m",
            **report["summary"]}

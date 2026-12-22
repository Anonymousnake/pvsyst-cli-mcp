"""Roof-scoped electrical BOM and deterministic 3-D cable routing.

The calculator is deliberately independent from workflow/API modules. It consumes
the geometry already produced by the roof planner and returns an auditable,
JSON-compatible summary. "geometry_3d_manhattan" is the explicit basis so a
delivery can distinguish geometry-derived cable quantities from estimates.
"""
from __future__ import annotations

import math
from typing import Any

RHO_20_CU_OHM_MM2_M = 0.017241
ALPHA_CU_PER_K = 0.00393
RHO_20_AL_OHM_MM2_M = 0.028264
ALPHA_AL_PER_K = 0.00403


def _finite(value: Any, name: str, *, positive: bool = False, nonnegative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite")
    if positive and out <= 0:
        raise ValueError(f"{name} must be > 0")
    if nonnegative and out < 0:
        raise ValueError(f"{name} must be >= 0")
    return out


def _finite_tree(value: Any, path: str = "input") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _finite_tree(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _finite_tree(item, f"{path}[{index}]")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain finite numbers")
    elif isinstance(value, int) and not isinstance(value, bool):
        _finite(value, path)


def _id(value: Any, fallback: str) -> str | int:
    if value is None:
        return fallback
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return value
    return str(value)


def _pos(value: Any, name: str, default: tuple[float, float, float] | None = None) -> tuple[float, float, float]:
    if value is None:
        if default is None:
            raise ValueError(f"{name} is required")
        return default
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
        raise ValueError(f"{name} must be [x, y] or [x, y, z]")
    x = _finite(value[0], f"{name}[0]")
    y = _finite(value[1], f"{name}[1]")
    z = _finite(value[2], f"{name}[2]") if len(value) == 3 else 0.0
    return x, y, z


def _origin(item: dict[str, Any], name: str, default: tuple[float, float, float]) -> tuple[float, float, float]:
    if item.get("origin_m") is not None:
        return _pos(item["origin_m"], f"{name}.origin_m", default)
    if item.get("position") is not None:
        return _pos(item["position"], f"{name}.position", default)
    if item.get("center") is not None:
        return _pos(item["center"], f"{name}.center", default)
    if "x" in item or "y" in item or "z" in item:
        return (
            _finite(item.get("x", default[0]), f"{name}.x"),
            _finite(item.get("y", default[1]), f"{name}.y"),
            _finite(item.get("z", default[2]), f"{name}.z"),
        )
    return default


def _manhattan(p0: tuple[float, float, float], p1: tuple[float, float, float]) -> tuple[list[list[float]], float]:
    x0, y0, z0 = p0
    x1, y1, z1 = p1
    corner = (x1, y0, z0)
    points = [
        [round(x0, 6), round(y0, 6), round(z0, 6)],
        [round(corner[0], 6), round(corner[1], 6), round(corner[2], 6)],
        [round(x1, 6), round(y1, 6), round(z1, 6)],
    ]
    length = abs(x1 - x0) + abs(y1 - y0) + abs(z1 - z0)
    compact = [points[0]]
    for point in points[1:]:
        if point != compact[-1]:
            compact.append(point)
    return compact, float(length)


def _rho(metal: str, temp_c: float) -> float:
    temp = _finite(temp_c, "temperature")
    if temp < -50.0 or temp > 200.0:
        raise ValueError("temperature must be between -50 and 200 C")
    folded = str(metal).strip().casefold()
    if folded in {"copper", "cu"}:
        return RHO_20_CU_OHM_MM2_M * (1.0 + ALPHA_CU_PER_K * (temp - 20.0))
    if folded in {"aluminium", "aluminum", "al"}:
        return RHO_20_AL_OHM_MM2_M * (1.0 + ALPHA_AL_PER_K * (temp - 20.0))
    raise ValueError("cable_metal must be Copper or Aluminium")


def _allocate_route_strings(parsed_candidates: list[dict[str, Any]], strings: int, series: int) -> list[int]:
    counts = [0] * len(parsed_candidates)
    rem_strings = int(strings)
    rem_mods = 0
    for idx, table in enumerate(parsed_candidates):
        rem_mods += int(table["rows"]) * int(table["cols"])
        completed = min(rem_strings, rem_mods // int(series))
        counts[idx] = completed
        rem_mods -= completed * int(series)
        rem_strings -= completed
    if rem_strings > 0 and parsed_candidates:
        weights = [max(0, int(t["rows"]) * int(t["cols"])) for t in parsed_candidates]
        total = sum(weights)
        if total <= 0:
            counts[0] += rem_strings
        else:
            raw = [rem_strings * w / total for w in weights]
            extra = [int(x) for x in raw]
            left = rem_strings - sum(extra)
            order = sorted(range(len(weights)), key=lambda i: (-(raw[i] - extra[i]), i))
            for idx in order[:left]:
                extra[idx] += 1
            counts = [a + b for a, b in zip(counts, extra)]
    return counts


def _as_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("orientations, subarrays, and tables must be lists")
    out = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"geometry item {index} must be an object")
        out.append(item)
    return out


def compute_roof_electrical_bom(
    layout: dict[str, Any] | None = None,
    *,
    orientations: list[dict[str, Any]] | None = None,
    subarrays: list[dict[str, Any]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    electrical: dict[str, Any] | None = None,
    module_geometry: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    terrain: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Compute orientation/subarray DC routing, losses, plant totals and BOM.

    Inputs may be passed as separate lists or as the planner result/layout
    dictionary. Every numeric input is checked for finite values; malformed
    geometry fails closed rather than producing a plausible cable quantity.
    """
    if layout is not None:
        if not isinstance(layout, dict):
            raise ValueError("layout must be an object")
        orientations = orientations if orientations is not None else layout.get("orientations")
        subarrays = subarrays if subarrays is not None else layout.get("subarrays")
        tables = tables if tables is not None else layout.get("tables", (layout.get("layout") or {}).get("tables"))
        electrical = electrical if electrical is not None else layout.get("electrical")
        module_geometry = module_geometry if module_geometry is not None else layout.get("module_geometry")
        options = options if options is not None else layout.get("electrical_options")
    electrical = dict(electrical or {})
    module_geometry = dict(module_geometry or {})
    opts = dict(options or {})
    for source in (kwargs, opts):
        for key in ("module_vmp_v", "vmp_stc", "imp_stc", "isc_stc", "voc_stc",
                    "module_power_w", "nom_power", "modules_per_string", "dc_section_mm2",
                    "cable_slack_factor", "dc_operating_temp_c", "conductor_temp_c",
                    "cable_metal", "n_inverters"):
            if key in source and key not in electrical:
                electrical[key] = source[key]
    _finite_tree({"electrical": electrical, "module_geometry": module_geometry, "options": opts})
    orientations = _as_list(orientations)
    subarrays = _as_list(subarrays)
    tables = _as_list(tables)
    _finite_tree({"orientations": orientations, "subarrays": subarrays, "tables": tables})

    power_w = _finite(module_geometry.get("nom_power", electrical.get("module_power_w", electrical.get("pnom_w", 500.0))),
                      "module_power_w", positive=True)
    vmp_v = _finite(electrical.get("vmp_stc", electrical.get("module_vmp_v", 41.5)), "vmp_stc", positive=True)
    imp_a = _finite(electrical.get("imp_stc", power_w / vmp_v), "imp_stc", positive=True)
    isc_a = _finite(electrical.get("isc_stc", imp_a * 1.06), "isc_stc", positive=True)
    raw_series = electrical.get("modules_per_string", module_geometry.get("modules_per_string", 20))
    series_num = _finite(raw_series, "modules_per_string", positive=True)
    if series_num != int(series_num):
        raise ValueError("modules_per_string must be a positive integer")
    modules_per_string = int(series_num)
    cable_metal = str(opts.get("cable_metal", electrical.get("cable_metal", "Copper")))
    temp_c = _finite(opts.get("dc_operating_temp_c", opts.get("conductor_temp_c", electrical.get("dc_operating_temp_c", 70.0))),
                     "dc_operating_temp_c")
    rho = _rho(cable_metal, temp_c)
    section_mm2 = _finite(opts.get("dc_section_mm2", electrical.get("dc_section_mm2", 4.0)),
                          "dc_section_mm2", positive=True)
    parallel = _finite(opts.get("dc_parallel_runs", electrical.get("dc_parallel_runs", 1)), "dc_parallel_runs", positive=True)
    if parallel != int(parallel):
        raise ValueError("dc_parallel_runs must be an integer")
    parallel_i = int(parallel)
    slack = _finite(opts.get("cable_slack_factor", electrical.get("cable_slack_factor", 1.0)),
                    "cable_slack_factor", positive=True)
    if slack < 1.0:
        raise ValueError("cable_slack_factor must be >= 1")
    inv_pos_map = opts.get("inverter_positions", electrical.get("inverter_positions", {}))
    if inv_pos_map is None:
        inv_pos_map = {}
    if not isinstance(inv_pos_map, (dict, list, tuple)):
        raise ValueError("inverter_positions must be a mapping or list")
    ori_map = {_id(o.get("id", o.get("orientation_id")), str(i + 1)): o for i, o in enumerate(orientations)}
    sub_by_ori: dict[Any, list[dict[str, Any]]] = {}
    for i, sub in enumerate(subarrays):
        sid = _id(sub.get("subarray_id", sub.get("id")), str(i + 1))
        oid = _id(sub.get("orientation_id", sub.get("orientation")), str(i + 1))
        sub = dict(sub)
        sub["_sid"], sub["_oid"] = sid, oid
        sub_by_ori.setdefault(oid, []).append(sub)
    if not orientations:
        orientations = [{"id": oid, "orientation_id": oid} for oid in sub_by_ori] or [{"id": "1", "orientation_id": "1"}]
        ori_map = {_id(o.get("id", o.get("orientation_id")), str(i + 1)): o for i, o in enumerate(orientations)}
    if not subarrays:
        for oid, orient in ori_map.items():
            subarrays.append({"subarray_id": oid, "orientation_id": oid,
                              "n_string_ch": int(orient.get("n_string_ch", orient.get("n_strings", 1))),
                              "n_mod_serie": int(orient.get("n_mod_serie", modules_per_string))})
        sub_by_ori = {s["orientation_id"]: [s] for s in subarrays}
    normalized_subs: list[dict[str, Any]] = []
    for index, sub in enumerate(subarrays):
        sid = sub.get("_sid", _id(sub.get("subarray_id", sub.get("id")), str(index + 1)))
        oid = sub.get("_oid", _id(sub.get("orientation_id", sub.get("orientation")), str(index + 1)))
        strings_raw = sub.get("n_string_ch", sub.get("n_strings", sub.get("strings", 1)))
        strings = _finite(strings_raw, f"subarrays[{index}].n_string_ch", positive=True)
        if strings != int(strings):
            raise ValueError("n_string_ch must be an integer")
        series_raw = sub.get("n_mod_serie", sub.get("modules_per_string", modules_per_string))
        series = _finite(series_raw, f"subarrays[{index}].n_mod_serie", positive=True)
        if series != int(series):
            raise ValueError("n_mod_serie must be an integer")
        normalized_subs.append({**sub, "_sid": sid, "_oid": oid, "_strings": int(strings), "_series": int(series)})
    subarrays = normalized_subs
    sub_by_ori = {}
    for sub in subarrays:
        sub_by_ori.setdefault(sub["_oid"], []).append(sub)

    tables_by_sub: dict[Any, list[dict[str, Any]]] = {}
    for index, table in enumerate(tables):
        oid = _id(table.get("orientation_id", table.get("orientation")), str(index + 1))
        sid = _id(table.get("subarray_id", table.get("source_subarray_id", oid)), str(oid))
        table = dict(table)
        table["_oid"], table["_sid"] = oid, sid
        tables_by_sub.setdefault(sid, []).append(table)

    all_routes: list[dict[str, Any]] = []
    sub_totals: list[dict[str, Any]] = []
    ori_totals: list[dict[str, Any]] = []
    for oi, orient in enumerate(orientations):
        oid = _id(orient.get("id", orient.get("orientation_id")), str(oi + 1))
        orient_subs = sub_by_ori.get(oid, [])
        default_origin = _origin(orient, f"orientations[{oi}]", (float(oi) * 10.0, 0.0, 0.0))
        orient_inv = orient.get("inverter_position", orient.get("inverter"))
        if orient_inv is not None and not isinstance(orient_inv, (list, tuple)):
            orient_inv = None
        inv_default = _pos(orient_inv, f"orientations[{oi}].inverter_position",
                           (default_origin[0], default_origin[1] - 2.0, default_origin[2]))
        for si, sub in enumerate(orient_subs):
            sid = sub["_sid"]
            strings = sub["_strings"]
            series = sub["_series"]
            sub_default = _origin(sub, f"subarrays[{si}]", inv_default)
            inv_pos = sub.get("inverter_position", sub.get("inverter"))
            if inv_pos is not None and not isinstance(inv_pos, (list, tuple)):
                inv_pos = None
            if inv_pos is None and isinstance(inv_pos_map, dict):
                inv_pos = inv_pos_map.get(sid, inv_pos_map.get(str(sid), inv_pos_map.get(oid)))
            elif inv_pos is None and isinstance(inv_pos_map, (list, tuple)) and si < len(inv_pos_map):
                inv_pos = inv_pos_map[si]
            target_default = (sub_default[0], sub_default[1] - 2.0, sub_default[2])
            target = _pos(inv_pos, f"subarrays[{si}].inverter_position", target_default)
            candidates = tables_by_sub.get(sid, [])
            if not candidates:
                candidates = [t for t in tables if t["_oid"] == oid]
            if not candidates:
                candidates = [{"origin_m": [sub_default[0], sub_default[1], sub_default[2]],
                               "module_rows": 1, "module_columns": strings * series}]
            parsed_candidates: list[dict[str, Any]] = []
            for ti, table in enumerate(candidates):
                rows_f = _finite(table.get("module_rows", table.get("rows", 1)), f"tables[{ti}].module_rows", positive=True)
                cols_f = _finite(table.get("module_columns", table.get("columns", series)), f"tables[{ti}].module_columns", positive=True)
                if not rows_f.is_integer() or not cols_f.is_integer():
                    raise ValueError("table module_rows/module_columns must be integers")
                parsed_candidates.append({**table, "rows": int(rows_f), "cols": int(cols_f)})
            n_strings_eff = strings
            if n_strings_eff < 1:
                raise ValueError(f"subarrays[{si}].n_string_ch must be positive")
            route_counts = _allocate_route_strings(parsed_candidates, n_strings_eff, series)
            ori_routes: list[dict[str, Any]] = []
            for ti, table in enumerate(parsed_candidates):
                rows = int(table["rows"])
                cols = int(table["cols"])
                table_origin = _origin(table, f"tables[{ti}]", sub_default)
                center_offset = _finite(table.get("string_offset_m", 0.0), f"tables[{ti}].string_offset_m", nonnegative=True)
                anchor = (table_origin[0] + center_offset, table_origin[1], table_origin[2])
                points, geometric = _manhattan(anchor, target)
                one_way = geometric * slack
                route_strings = route_counts[ti]
                if route_strings <= 0:
                    continue
                resistance = (2.0 * one_way * rho) / (section_mm2 * parallel_i)
                loss_w = (imp_a ** 2) * resistance * route_strings
                route = {
                    "orientation_id": oid, "subarray_id": sid, "table_id": _id(table.get("id", table.get("name")), f"{oid}-T{ti + 1}"),
                    "from": [round(v, 6) for v in anchor], "to": [round(v, 6) for v in target],
                    "points": points, "geometric_length_m": round(geometric, 6), "length_1way_m": round(one_way, 6),
                    "string_count": route_strings, "section_mm2": section_mm2, "parallel": parallel_i,
                    "rho_ohm_mm2_m": rho, "resistance_ohm": resistance, "loss_w": loss_w,
                }
                all_routes.append(route)
                ori_routes.append(route)
            total_len = sum(r["length_1way_m"] * r["string_count"] for r in ori_routes)
            total_loss = sum(r["loss_w"] for r in ori_routes)
            dc_kw = strings * series * power_w / 1000.0
            sub_totals.append({"subarray_id": sid, "orientation_id": oid, "n_strings": strings,
                               "modules_per_string": series, "installed_dc_kw": dc_kw,
                               "total_dc_cable_m": 2.0 * total_len * parallel_i,
                               "dc_loss_w": total_loss,
                               "dc_ohmic_loss_pct": 100.0 * total_loss / (dc_kw * 1000.0) if dc_kw else 0.0})
        ori_sub = [x for x in sub_totals if x["orientation_id"] == oid]
        ori_totals.append({"orientation_id": oid, "n_strings": sum(x["n_strings"] for x in ori_sub),
                           "installed_dc_kw": sum(x["installed_dc_kw"] for x in ori_sub),
                           "total_dc_cable_m": sum(x["total_dc_cable_m"] for x in ori_sub),
                           "dc_loss_w": sum(x["dc_loss_w"] for x in ori_sub),
                           "dc_ohmic_loss_pct": 100.0 * sum(x["dc_loss_w"] for x in ori_sub) / (sum(x["installed_dc_kw"] for x in ori_sub) * 1000.0) if ori_sub else 0.0})
    plant_loss = sum(r["loss_w"] for r in all_routes)
    plant_kw = sum(x["installed_dc_kw"] for x in sub_totals)
    total_cable = sum(x["total_dc_cable_m"] for x in sub_totals)
    bom_items: list[dict[str, Any]] = [{
        "category": "DC Cabling", "item": f"PV DC cable {section_mm2:g} mm2 {cable_metal}",
        "spec": f"1x{section_mm2:g} mm2 {cable_metal} (+/-)",
        "unit": "m", "quantity": round(total_cable, 6),
        "note": "2 conductors per route; geometry_3d_manhattan",
    }]
    bom_items.append({"category": "PV Array", "item": "PV Modules", "unit": "pcs",
                      "quantity": sum(x["_strings"] * x["_series"] for x in subarrays),
                      "spec": f"{power_w:g} Wp"})
    plant_totals = {
        "installed_dc_kw": plant_kw, "total_dc_cable_m": total_cable,
        "dc_loss_w": plant_loss, "weighted_dc_ohmic_loss_pct": 100.0 * plant_loss / (plant_kw * 1000.0) if plant_kw else 0.0,
        "n_strings": sum(x["_strings"] for x in subarrays),
        "rho_ohm_mm2_m": rho, "cable_metal": cable_metal, "dc_operating_temp_c": temp_c,
    }
    return {
        "basis": "geometry_3d_manhattan", "orientations": ori_totals, "subarrays": sub_totals,
        "routes": all_routes, "dc_routes": all_routes, "plant_totals": plant_totals,
        "bom_items": bom_items, "bom": bom_items,
        "total_dc_cable_m": total_cable, "weighted_dc_ohmic_loss_pct": plant_totals["weighted_dc_ohmic_loss_pct"],
        "rho_ohm_mm2_m": rho,
    }

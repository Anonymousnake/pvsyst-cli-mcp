"""3D electrical clustering, Manhattan/row-trench cable routing, IEC cable sizing, and BOM calculator.

Zero external dependencies. Produces:
- Deterministic string -> combiner -> inverter -> MV transformer spatial assignments & 3D routes
- Native PVsyst ground/tracker table schema normalization (``origin_m``/``long_shed_m`` & ``x``/``y``/``width_m``)
- IEC 60364 / IEC 60228 cross-section auto-sizing (ampacity + honest voltage-drop compliance reporting)
- Exact resistance-preserving PVsyst DC array resistance (mOhm) and AC ISO 60228 cabling metadata
- Structured electrical BOM suitable for Excel live-formula reporting, DXF layout export, and SLD generation
"""
from __future__ import annotations

import math
from typing import Any

# Standard IEC 60228 conductor resistivities at 20 C (Ohm * mm^2 / m) and temp coefficients (1/K)
_RHO_20 = {"Copper": 0.017241, "Aluminium": 0.028264}
_ALPHA_20 = {"Copper": 0.00393, "Aluminium": 0.00403}

# DC solar cable (EN 50618 / H1Z2Z2-K) copper cross-sections (mm^2) & base ampacity at 40 C (A)
_DC_SECTIONS_MM2: tuple[tuple[float, float], ...] = (
    (4.0, 44.0),
    (6.0, 57.0),
    (10.0, 79.0),
    (16.0, 107.0),
    (25.0, 142.0),
    (35.0, 176.0),
    (50.0, 219.0),
    (70.0, 279.0),
    (95.0, 338.0),
    (120.0, 392.0),
)

# PVsyst native ISO 60228 AC sections (matches pvsyst_auto.energy.system.SECTIONS exactly)
# Tuple: (pvsyst_id, mm2, copper_ampacity_40C, aluminium_ampacity_40C)
_AC_ISO60228_SECTIONS: tuple[tuple[str, float, float, float], ...] = (
    ("ISO60228_10", 10.0, 57.0, 44.0),
    ("ISO60228_16", 16.0, 76.0, 59.0),
    ("ISO60228_25", 25.0, 101.0, 78.0),
    ("ISO60228_35", 35.0, 125.0, 96.0),
    ("ISO60228_50", 50.0, 151.0, 117.0),
    ("ISO60228_70", 70.0, 192.0, 150.0),
    ("ISO60228_95", 95.0, 232.0, 182.0),
    ("ISO60228_120", 120.0, 269.0, 212.0),
)


def normalize_table_geom(tbl: dict[str, Any]) -> dict[str, float] | None:
    """Normalize explicit {x, y, z, width_m, length_m}, native fixed shed {origin_m, long_shed_m, larg_shed_m}, and native tracker tables."""
    if not isinstance(tbl, dict):
        return None
    is_tracker = any(k in tbl for k in ("axis_azimuth_deg", "axis_tilt_deg", "tracker_width_m", "axis_length_m"))
    if "x" in tbl and "y" in tbl:
        x = float(tbl["x"])
        y = float(tbl["y"])
        z = float(tbl.get("z") or 0.0)
        w = float(tbl.get("width_m") or tbl.get("w") or tbl.get("tracker_width_m") or tbl.get("long_shed_m") or 10.0)
        l = float(tbl.get("length_m") or tbl.get("l") or tbl.get("axis_length_m") or tbl.get("larg_shed_m") or 3.0)
        tilt_deg = float(tbl["tilt_deg"]) if tbl.get("tilt_deg") is not None else (0.0 if is_tracker else 20.0)
        az_deg = float(tbl["azimuth_deg"]) if tbl.get("azimuth_deg") is not None else float(tbl.get("axis_azimuth_deg") or 0.0)
    elif isinstance(tbl.get("origin_m"), (list, tuple)) and len(tbl["origin_m"]) >= 2:
        ox = float(tbl["origin_m"][0])
        oy = float(tbl["origin_m"][1])
        oz = float(tbl["origin_m"][2]) if len(tbl["origin_m"]) >= 3 else 0.0
        w = float(tbl.get("long_shed_m") or tbl.get("width_m") or tbl.get("tracker_width_m") or 10.0)
        l = float(tbl.get("larg_shed_m") or tbl.get("length_m") or tbl.get("axis_length_m") or 3.0)
        if is_tracker:
            # Native tracker origin_m is ALREADY the 3D tracker midpoint; default stowed/reference tilt is 0 deg (not 20 deg)!
            tilt_deg = float(tbl["tilt_deg"]) if tbl.get("tilt_deg") is not None else 0.0
            az_deg = float(tbl.get("axis_azimuth_deg") if tbl.get("axis_azimuth_deg") is not None else (tbl.get("azimuth_deg") or 0.0))
            x, y, z = ox, oy, oz
        else:
            tilt_deg = float(tbl["tilt_deg"]) if tbl.get("tilt_deg") is not None else 20.0
            az_deg = float(tbl.get("azimuth_deg") or 0.0)
            tilt_r = math.radians(tilt_deg)
            az_r = math.radians(az_deg)
            # Native fixed-shed origin_m sits at the top/north edge center; shift by -0.5 * proj_depth along local slope axis to center
            half_proj = 0.5 * l * math.cos(tilt_r)
            x = ox - half_proj * math.sin(az_r)
            y = oy - half_proj * math.cos(az_r)
            z = oz + 0.5 * l * math.sin(tilt_r)
    else:
        return None
    if not all(math.isfinite(v) for v in (x, y, z, w, l)) or w <= 0.0 or l <= 0.0:
        return None
    return {
        "x": x,
        "y": y,
        "z": z,
        "width_m": w,
        "length_m": l,
        "tilt_deg": tilt_deg,
        "azimuth_deg": az_deg,
        "is_tracker": 1.0 if is_tracker else 0.0,
        "weight": max(
            1.0,
            float(tbl.get("n_strings") or tbl.get("module_count") or tbl.get("area_m2") or (w * l)),
        ),
    }


def _finite_pos(val: Any, name: str, *, allow_zero: bool = False) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    out = float(val)
    if not math.isfinite(out) or (out < 0.0 if allow_zero else out <= 0.0):
        raise ValueError(f"{name} must be {'>= 0' if allow_zero else '> 0'}, got {val!r}")
    return out


def _normalize_ac_metal(raw: Any) -> str:
    s = str(raw or "Copper").strip()
    if s.lower() == "copper":
        return "Copper"
    if s.lower() in ("aluminum", "aluminium"):
        return "Aluminium"
    raise ValueError("options.ac_metal must be 'Copper' or 'Aluminium' (or 'Aluminum')")


def _finite_temp(val: Any, name: str, *, min_c: float = -50.0, max_c: float = 200.0) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite temperature")
    out = float(val)
    if not math.isfinite(out) or out < min_c or out > max_c:
        raise ValueError(f"{name} must be finite and between {min_c:g} and {max_c:g} C")
    return out


def _rho_at_temp(metal: str, temp_c: float) -> float:
    temp = _finite_temp(temp_c, "temperature")
    return _RHO_20[metal] * (1.0 + _ALPHA_20[metal] * (temp - 20.0))


def _temp_ampacity_factor(ambient_temp_c: float, max_insulation_c: float = 90.0) -> float:
    """IEC 60364 ambient temperature derating factor relative to 40 C reference."""
    ambient = _finite_temp(ambient_temp_c, "ambient_temp_c")
    if ambient >= max_insulation_c - 5.0:
        raise ValueError(f"ambient_temp_c ({ambient} C) exceeds safe cable insulation ceiling")
    return math.sqrt(max(0.1, (max_insulation_c - ambient) / (max_insulation_c - 40.0)))


def _sample_z(x: float, y: float, terrain: Any, default_z: float = 0.0) -> float:
    if terrain is None:
        return default_z
    if hasattr(terrain, "sample"):
        z = terrain.sample(x, y)
        if isinstance(z, (tuple, list)) and z:
            z = z[0]
        if z is not None and math.isfinite(float(z)):
            return float(z)
    return default_z


def _manhattan_3d_path(
    p0: tuple[float, float, float],
    p1: tuple[float, float, float],
    *,
    terrain: Any = None,
    row_first: bool = True,
) -> tuple[list[tuple[float, float, float]], float]:
    """Compute a 3D row-trench + Manhattan polyline from p0 to p1 and its exact 3D geometric length."""
    x0, y0, z0 = p0
    x1, y1, z1 = p1
    if abs(x1 - x0) < 1e-6 or abs(y1 - y0) < 1e-6:
        pts = [(round(x0, 3), round(y0, 3), round(z0, 3)), (round(x1, 3), round(y1, 3), round(z1, 3))]
        return pts, math.hypot(abs(x1 - x0) + abs(y1 - y0), z1 - z0)

    mx, my = (x1, y0) if row_first else (x0, y1)
    mz = _sample_z(mx, my, terrain, 0.5 * (z0 + z1))
    seg1 = math.sqrt((mx - x0) ** 2 + (my - y0) ** 2 + (mz - z0) ** 2)
    seg2 = math.sqrt((x1 - mx) ** 2 + (y1 - my) ** 2 + (z1 - mz) ** 2)
    pts = [
        (round(x0, 3), round(y0, 3), round(z0, 3)),
        (round(mx, 3), round(my, 3), round(mz, 3)),
        (round(x1, 3), round(y1, 3), round(z1, 3)),
    ]
    return pts, seg1 + seg2


def _size_dc_cable(
    *,
    length_1way_m: float,
    i_design_a: float,
    i_mp_a: float,
    v_mp_v: float,
    max_vdrop_pct: float,
    rho_dc: float,
    derating_factor: float,
    min_section_mm2: float = 4.0,
) -> tuple[float, int, float, float, bool]:
    """Select DC Cu section & parallel runs; returns (mm2, parallel, r_rt_ohm, vdrop_pct, vdrop_compliant)."""
    best: tuple[float, int, float, float] | None = None
    for parallel in range(1, 9):
        for mm2, amp40 in _DC_SECTIONS_MM2:
            if mm2 < min_section_mm2:
                continue
            if amp40 * derating_factor * parallel < i_design_a:
                continue
            r_rt = (2.0 * length_1way_m * rho_dc) / (mm2 * parallel)
            vdrop_pct = (100.0 * i_mp_a * r_rt / v_mp_v) if v_mp_v > 1e-6 else 0.0
            best = (mm2, parallel, r_rt, vdrop_pct)
            if vdrop_pct <= max_vdrop_pct + 1e-9:
                return mm2, parallel, r_rt, vdrop_pct, True
    if best is None:
        mm2, amp40 = _DC_SECTIONS_MM2[-1]
        parallel = max(1, int(math.ceil(i_design_a / max(1.0, amp40 * derating_factor))))
        r_rt = (2.0 * length_1way_m * rho_dc) / (mm2 * parallel)
        vdrop_pct = (100.0 * i_mp_a * r_rt / v_mp_v) if v_mp_v > 1e-6 else 0.0
        return mm2, parallel, r_rt, vdrop_pct, vdrop_pct <= max_vdrop_pct + 1e-9
    return best[0], best[1], best[2], best[3], False


def _iec_trench_grouping_factor(n_circuits: int) -> float:
    """IEC 60364-5-52 buried touching multi-circuit grouping factor approximation (n=1->1.0, 2->0.78, 4->0.61, 8->0.45, 12->0.40)."""
    n = max(1, int(n_circuits))
    if n == 1:
        return 1.0
    return max(0.38, min(1.0, 1.0 / (n ** 0.38)))


def _size_ac_cable(
    *,
    length_1way_m: float,
    i_ac_a: float,
    v_ac_ll_v: float,
    metal: str,
    max_vdrop_pct: float,
    rho_ac: float,
    temp_factor: float,
    base_group_factor: float,
    shared_trench_circuits: int = 1,
    explicit_grouping: bool = False,
) -> tuple[str, float, int, float, float, bool]:
    """Select PVsyst ISO 60228 AC section & parallel runs with IEC 60364 shared-trench grouping derating."""
    amp_idx = 2 if metal == "Copper" else 3
    best: tuple[str, float, int, float, float] | None = None
    for parallel in range(1, 13):
        eff_circuits = max(1, shared_trench_circuits) * parallel
        grp_f = base_group_factor if explicit_grouping else min(base_group_factor, _iec_trench_grouping_factor(eff_circuits))
        derate_eff = temp_factor * grp_f
        for row in _AC_ISO60228_SECTIONS:
            iso_id, mm2, amp40 = row[0], row[1], row[amp_idx]
            if amp40 * derate_eff * parallel < i_ac_a * 1.15:
                continue
            r_phase = (length_1way_m * rho_ac) / (mm2 * parallel)
            vdrop_pct = (100.0 * math.sqrt(3.0) * i_ac_a * r_phase / v_ac_ll_v) if v_ac_ll_v > 1e-6 else 0.0
            best = (iso_id, mm2, parallel, r_phase, vdrop_pct)
            if vdrop_pct <= max_vdrop_pct + 1e-9:
                return iso_id, mm2, parallel, r_phase, vdrop_pct, True
    if best is None:
        iso_id, mm2 = _AC_ISO60228_SECTIONS[-1][0], _AC_ISO60228_SECTIONS[-1][1]
        amp40 = _AC_ISO60228_SECTIONS[-1][amp_idx]
        grp_worst = base_group_factor if explicit_grouping else min(base_group_factor, 0.38)
        parallel = max(1, int(math.ceil((i_ac_a * 1.15) / max(1.0, amp40 * temp_factor * grp_worst))))
        r_phase = (length_1way_m * rho_ac) / (mm2 * parallel)
        vdrop_pct = (100.0 * math.sqrt(3.0) * i_ac_a * r_phase / v_ac_ll_v) if v_ac_ll_v > 1e-6 else 0.0
        return iso_id, mm2, parallel, r_phase, vdrop_pct, vdrop_pct <= max_vdrop_pct + 1e-9
    return best[0], best[1], best[2], best[3], best[4], False


def _extract_string_anchors(
    tables: list[dict[str, Any]] | None,
    *,
    n_strings_total: int,
    terrain: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """Expand 3D array tables into exact string-level 3D anchor points deterministically."""
    norm_tables = [g for g in (normalize_table_geom(t) for t in (tables or ())) if g is not None]
    anchors: list[dict[str, Any]] = []
    if not norm_tables:
        n_cols = max(1, int(round(math.sqrt(n_strings_total))))
        for i in range(n_strings_total):
            r, c = divmod(i, n_cols)
            x, y = c * 14.0 + 7.0, r * 8.0 + 4.0
            anchors.append({"string_index": i + 1, "table_index": i + 1, "x": x, "y": y, "z": _sample_z(x, y, terrain, 0.0)})
        return anchors, 0

    indexed = sorted(enumerate(norm_tables), key=lambda item: (round(item[1]["y"] / 2.0), item[1]["x"], item[0]))
    weights = [g["weight"] for _, g in indexed]
    w_sum = sum(weights)
    raw_counts = [n_strings_total * (w / w_sum) for w in weights]
    counts = [int(math.floor(c)) for c in raw_counts]
    rem = n_strings_total - sum(counts)
    frac_order = sorted(range(len(indexed)), key=lambda k: (raw_counts[k] - counts[k], -k), reverse=True)
    for k in frac_order[:max(0, rem)]:
        counts[k] += 1
    if sum(counts) == 0:
        counts[0] = n_strings_total

    rs_idx = getattr(terrain, "_rs_index", None)
    active_tables = [(orig_i, g, cnt) for (orig_i, g), cnt in zip(indexed, counts) if cnt > 0]
    if rs_idx is not None and active_tables:
        ctr_zs = [z for z, _ in rs_idx.sample_batch([(g["x"], g["y"]) for _, g, _ in active_tables])]
        table_base_zs = [float(zv) if math.isfinite(float(zv)) else g["z"] for (_, g, _), zv in zip(active_tables, ctr_zs)]
    else:
        table_base_zs = [_sample_z(g["x"], g["y"], terrain, g["z"]) for _, g, _ in active_tables]

    str_idx = 0
    raw_anchors: list[tuple[int, int, float, float, float]] = []
    for (orig_i, g, cnt), tz in zip(active_tables, table_base_zs):
        tx, ty = g["x"], g["y"]
        az_rad = math.radians(g["azimuth_deg"])
        dx_dir, dy_dir = math.cos(az_rad), -math.sin(az_rad)
        for s_i in range(cnt):
            frac = ((s_i + 0.5) / cnt) - 0.5 if cnt > 1 else 0.0
            sx = tx + frac * g["width_m"] * 0.8 * dx_dir
            sy = ty + frac * g["width_m"] * 0.8 * dy_dir
            str_idx += 1
            raw_anchors.append((str_idx, orig_i + 1, sx, sy, tz))
    if rs_idx is not None and raw_anchors:
        zs = [z for z, _ in rs_idx.sample_batch([(a[2], a[3]) for a in raw_anchors])]
        for (si, ti, sx, sy, def_z), z_val in zip(raw_anchors, zs):
            sz = float(z_val) if math.isfinite(float(z_val)) else def_z
            anchors.append({"string_index": si, "table_index": ti, "x": sx, "y": sy, "z": sz})
    else:
        for si, ti, sx, sy, def_z in raw_anchors:
            anchors.append({"string_index": si, "table_index": ti, "x": sx, "y": sy, "z": _sample_z(sx, sy, terrain, def_z)})
    return anchors, len(norm_tables)


def _batch_manhattan_3d(
    segments: list[tuple[tuple[float, float, float], tuple[float, float, float], bool]],
    *,
    terrain: Any = None,
) -> list[tuple[list[tuple[float, float, float]], float]]:
    """Compute a batch of 3D Manhattan terrain-sampled polylines via the native Rust engine."""
    if not segments:
        return []
    from pvsyst_auto._accel import require_rust_core
    rs = require_rust_core()
    rs_idx = getattr(terrain, "_rs_index", None)
    if terrain is None or rs_idx is not None:
        flat_segs = [(p0[0], p0[1], p0[2], p1[0], p1[1], p1[2], rf) for p0, p1, rf in segments]
        return rs.route_manhattan_3d_batch_rs(flat_segs, rs_idx)
    return [_manhattan_3d_path(p0, p1, terrain=terrain, row_first=rf) for p0, p1, rf in segments]


def _validate_position(pos: Any, name: str, terrain: Any) -> tuple[float, float, float]:
    if not isinstance(pos, (list, tuple)) or len(pos) not in (2, 3):
        raise ValueError(f"{name} must be [x, y] or [x, y, z]")
    x, y = float(pos[0]), float(pos[1])
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError(f"{name} coordinates must be finite")
    z = float(pos[2]) if len(pos) == 3 else _sample_z(x, y, terrain, 0.0)
    if not math.isfinite(z):
        raise ValueError(f"{name} z coordinate must be finite")
    return (x, y, z)


def compute_electrical_bom_and_routing(
    *,
    electrical: dict[str, Any],
    tables: list[dict[str, Any]] | None = None,
    terrain: Any = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute deterministic 3D cable routing, IEC sizing, equivalent DC/AC resistances, and full Electrical BOM."""
    opts = dict(options or {})
    warnings: list[str] = []
    n_inverters = int(electrical.get("n_inverters") or 1)
    n_strings = int(electrical.get("n_strings_total") or 1)
    n_mod_ser = int(electrical.get("modules_per_string") or 20)
    if n_inverters < 1 or n_strings < 1 or n_mod_ser < 1:
        raise ValueError("electrical requires positive n_inverters, n_strings_total, and modules_per_string")

    vmp_stc = _finite_pos(electrical.get("vmp_stc", 41.5), "electrical.vmp_stc")
    imp_stc = _finite_pos(electrical.get("imp_stc", 13.5), "electrical.imp_stc")
    isc_stc = _finite_pos(electrical.get("isc_stc", imp_stc * 1.06), "electrical.isc_stc")
    voc_stc = _finite_pos(electrical.get("voc_stc", vmp_stc * 1.20), "electrical.voc_stc")
    v_str_mp = n_mod_ser * vmp_stc
    p_dc_stc_kw = (n_strings * n_mod_ser * vmp_stc * imp_stc) / 1000.0
    inv_ac_kw = _finite_pos(electrical.get("inverter_ac_kw", max(5.0, p_dc_stc_kw / (n_inverters * 1.15))), "electrical.inverter_ac_kw")
    v_ac_ll = _finite_pos(electrical.get("inverter_v_ac", 800.0 if inv_ac_kw >= 150.0 else 400.0), "electrical.inverter_v_ac")
    explicit_mppt = electrical.get("n_mppt") is not None
    n_mppt = int(electrical.get("n_mppt") or (1 if inv_ac_kw > 500.0 else max(2, int(round(inv_ac_kw / 15.0)))))
    max_mppt_i = float(electrical.get("max_dc_current_per_mppt_a") or 0.0)

    pf = _finite_pos(opts.get("power_factor", 1.0), "options.power_factor")
    if pf > 1.0:
        raise ValueError("options.power_factor must be in (0, 1]")
    slack = _finite_pos(opts.get("cable_slack_factor", 1.10), "options.cable_slack_factor")
    if slack < 1.0 or slack > 1.5:
        raise ValueError("options.cable_slack_factor must be in [1.0, 1.5]")
    dc_max_vdrop = _finite_pos(opts.get("dc_max_vdrop_pct", 1.5), "options.dc_max_vdrop_pct")
    ac_max_vdrop = _finite_pos(opts.get("ac_max_vdrop_pct", 2.0), "options.ac_max_vdrop_pct")
    if dc_max_vdrop > 10.0 or ac_max_vdrop > 10.0:
        raise ValueError("dc_max_vdrop_pct and ac_max_vdrop_pct must be <= 10.0%")

    dc_metal = str(opts.get("dc_metal") or "Copper")
    if dc_metal != "Copper":
        raise ValueError("DC string cables must use Copper per EN 50618 / IEC 62930")
    ac_metal = _normalize_ac_metal(opts.get("ac_metal"))

    ambient_c = _finite_temp(opts.get("ambient_temp_c", 40.0), "options.ambient_temp_c")
    dc_op_c = _finite_temp(opts.get("dc_operating_temp_c", 70.0), "options.dc_operating_temp_c")
    ac_op_c = _finite_temp(opts.get("ac_operating_temp_c", 70.0), "options.ac_operating_temp_c")
    explicit_grouping = "grouping_factor" in opts and opts["grouping_factor"] is not None
    group_f = _finite_pos(opts.get("grouping_factor", 0.80), "options.grouping_factor")
    if group_f > 1.0:
        raise ValueError("options.grouping_factor must be in (0, 1]")
    temp_f = _temp_ampacity_factor(ambient_c)
    derate = temp_f * group_f
    rho_dc = _rho_at_temp("Copper", dc_op_c)
    rho_ac = _rho_at_temp(ac_metal, ac_op_c)

    # Auto-enable DC combiners ONLY for true central-inverter architecture (n_mppt == 1; never override known n_mppt > 1).
    strings_per_inv_avg = n_strings / n_inverters
    is_central_class = (n_mppt <= 1) if explicit_mppt else (inv_ac_kw > 500.0)
    if "use_combiners" in opts and opts["use_combiners"] is not None:
        use_combiners = bool(opts["use_combiners"])
    else:
        use_combiners = is_central_class and (strings_per_inv_avg > 16.0)
    strings_per_comb = max(2, int(opts.get("strings_per_combiner", 16)))

    anchors, valid_table_count = _extract_string_anchors(tables, n_strings_total=n_strings, terrain=terrain)
    if tables and valid_table_count == 0:
        warnings.append("Input tables lacked recognized coordinates (x/y or origin_m); fell back to synthetic grid routing.")

    # 1. Assign strings to inverters
    explicit_inv = opts.get("inverter_positions")
    inverters: list[dict[str, Any]] = []
    inv_groups: list[list[dict[str, Any]]] = [[] for _ in range(n_inverters)]
    if explicit_inv is not None:
        if not isinstance(explicit_inv, list) or len(explicit_inv) != n_inverters:
            raise ValueError(f"options.inverter_positions must have exactly {n_inverters} coordinates")
        inv_coords = [_validate_position(p, f"inverter_positions[{i}]", terrain) for i, p in enumerate(explicit_inv)]
        for anc in anchors:
            best_i = min(range(n_inverters), key=lambda k: (abs(anc["x"] - inv_coords[k][0]) + abs(anc["y"] - inv_coords[k][1]), k))
            inv_groups[best_i].append(anc)
        for i, (ix, iy, iz) in enumerate(inv_coords):
            inverters.append({"id": f"INV-{i + 1:02d}", "index": i + 1, "x": round(ix, 3), "y": round(iy, 3), "z": round(iz, 3)})
    else:
        base_q, rem_q = divmod(len(anchors), n_inverters)
        cursor = 0
        for i in range(n_inverters):
            sz = base_q + (1 if i < rem_q else 0)
            grp = anchors[cursor : cursor + sz]
            cursor += sz
            inv_groups[i] = grp
            if grp:
                cx = sum(a["x"] for a in grp) / len(grp)
                cy = min(a["y"] for a in grp) - 2.0
                cz = _sample_z(cx, cy, terrain, sum(a["z"] for a in grp) / len(grp))
            else:
                cx = cy = cz = 0.0
            inverters.append({"id": f"INV-{i + 1:02d}", "index": i + 1, "x": round(cx, 3), "y": round(cy, 3), "z": round(cz, 3)})

    # 2. Place MV Transformer / AC Point of Interconnection (POI)
    has_mv_tx = bool(electrical.get("has_mv_transformer", p_dc_stc_kw >= 500.0))
    mv_voltage_kv = float(electrical.get("mv_voltage_kv") or (10.0 if p_dc_stc_kw < 5000.0 else 35.0))
    hv_voltage_kv = float(electrical["hv_voltage_kv"]) if electrical.get("hv_voltage_kv") is not None else None
    if opts.get("transformer_position") is not None:
        tx, ty, tz = _validate_position(opts["transformer_position"], "transformer_position", terrain)
    else:
        tx = sum(inv["x"] for inv in inverters) / len(inverters)
        ty = min(inv["y"] for inv in inverters) - 8.0
        tz = _sample_z(tx, ty, terrain, sum(inv["z"] for inv in inverters) / len(inverters))
    transformer = {
        "id": "MV-TX-01" if has_mv_tx else "AC-POI-01",
        "x": round(tx, 3), "y": round(ty, 3), "z": round(tz, 3),
        "mv_voltage_kv": mv_voltage_kv,
    }

    # 3. Route DC strings (-> optional combiners) -> inverters
    dc_routes: list[dict[str, Any]] = []
    combiners: list[dict[str, Any]] = []
    dc_cable_meters_by_mm2: dict[float, float] = {}
    total_dc_power_loss_w = 0.0
    max_dc_vdrop_pct = 0.0
    dc_vdrop_compliant = True
    string_assignments: list[dict[str, Any]] = []
    comb_counter = 0

    for inv, grp in zip(inverters, inv_groups):
        inv["string_count"] = len(grp)
        inv_pt = (inv["x"], inv["y"], inv["z"])
        if not grp:
            continue
        if use_combiners and len(grp) > 4:
            if not is_central_class:
                warnings.append(f"DC combiners enabled explicitly on multi-MPPT inverter {inv['id']} ({n_mppt} MPPTs); verify combiner homerun current matches MPPT input rating.")
            n_c = max(1, int(math.ceil(len(grp) / strings_per_comb)))
            cq, cr = divmod(len(grp), n_c)
            pos = 0
            for ci in range(n_c):
                csz = cq + (1 if ci < cr else 0)
                cgrp = grp[pos : pos + csz]
                pos += csz
                comb_counter += 1
                cb_x = sum(a["x"] for a in cgrp) / len(cgrp)
                cb_y = min(a["y"] for a in cgrp) - 1.0
                cb_z = _sample_z(cb_x, cb_y, terrain, sum(a["z"] for a in cgrp) / len(cgrp))
                cb_id = f"CB-{comb_counter:02d}"
                cb_pt = (round(cb_x, 3), round(cb_y, 3), round(cb_z, 3))
                combiners.append({"id": cb_id, "inverter_id": inv["id"], "string_count": len(cgrp), "x": cb_pt[0], "y": cb_pt[1], "z": cb_pt[2]})

                max_str_vd = 0.0
                str_paths = _batch_manhattan_3d(
                    [((anc["x"], anc["y"], anc["z"]), cb_pt, True) for anc in cgrp], terrain=terrain,
                )
                for anc, (pts, g_len) in zip(cgrp, str_paths):
                    l_1w = max(2.0, g_len * slack)
                    mm2, par, r_rt, vd_pct, ok_vd = _size_dc_cable(
                        length_1way_m=l_1w, i_design_a=1.25 * isc_stc, i_mp_a=imp_stc, v_mp_v=v_str_mp,
                        max_vdrop_pct=dc_max_vdrop * 0.65, rho_dc=rho_dc, derating_factor=derate,
                    )
                    total_dc_power_loss_w += (imp_stc ** 2) * r_rt
                    max_str_vd = max(max_str_vd, vd_pct)
                    dc_vdrop_compliant = dc_vdrop_compliant and ok_vd
                    dc_cable_meters_by_mm2[mm2] = dc_cable_meters_by_mm2.get(mm2, 0.0) + 2.0 * l_1w * par
                    dc_routes.append({"kind": "string", "from": f"STR-{anc['string_index']:03d}", "to": cb_id, "points": pts, "length_1way_m": round(l_1w, 2), "section_mm2": mm2, "parallel": par, "vdrop_pct": round(vd_pct, 3), "vdrop_compliant": ok_vd})
                    string_assignments.append({"string_id": f"STR-{anc['string_index']:03d}", "inverter_id": inv["id"], "combiner_id": cb_id, "x": round(anc["x"], 3), "y": round(anc["y"], 3), "z": round(anc["z"], 3), "dc_section_mm2": mm2})

                h_pts, h_glen = _manhattan_3d_path(cb_pt, inv_pt, terrain=terrain)
                h_l1w = max(2.0, h_glen * slack)
                i_cb_mp = imp_stc * len(cgrp)
                i_cb_des = 1.25 * isc_stc * len(cgrp)
                if max_mppt_i > 0.0 and i_cb_mp > max_mppt_i:
                    warnings.append(f"Combiner {cb_id} homerun Imp ({i_cb_mp:.1f} A) exceeds inverter MPPT current limit ({max_mppt_i:.1f} A).")
                h_mm2, h_par, h_rrt, h_vd, h_ok = _size_dc_cable(
                    length_1way_m=h_l1w, i_design_a=i_cb_des, i_mp_a=i_cb_mp, v_mp_v=v_str_mp,
                    max_vdrop_pct=dc_max_vdrop * 0.35, rho_dc=rho_dc, derating_factor=derate, min_section_mm2=16.0,
                )
                total_dc_power_loss_w += (i_cb_mp ** 2) * h_rrt
                comb_vd = max_str_vd + h_vd
                max_dc_vdrop_pct = max(max_dc_vdrop_pct, comb_vd)
                dc_vdrop_compliant = dc_vdrop_compliant and h_ok and (comb_vd <= dc_max_vdrop + 1e-9)
                dc_cable_meters_by_mm2[h_mm2] = dc_cable_meters_by_mm2.get(h_mm2, 0.0) + 2.0 * h_l1w * h_par
                dc_routes.append({"kind": "homerun", "from": cb_id, "to": inv["id"], "points": h_pts, "length_1way_m": round(h_l1w, 2), "section_mm2": h_mm2, "parallel": h_par, "vdrop_pct": round(h_vd, 3), "vdrop_compliant": h_ok})
        else:
            str_paths = _batch_manhattan_3d(
                [((anc["x"], anc["y"], anc["z"]), inv_pt, True) for anc in grp], terrain=terrain,
            )
            for anc, (pts, g_len) in zip(grp, str_paths):
                l_1w = max(2.0, g_len * slack)
                mm2, par, r_rt, vd_pct, ok_vd = _size_dc_cable(
                    length_1way_m=l_1w, i_design_a=1.25 * isc_stc, i_mp_a=imp_stc, v_mp_v=v_str_mp,
                    max_vdrop_pct=dc_max_vdrop, rho_dc=rho_dc, derating_factor=derate,
                )
                total_dc_power_loss_w += (imp_stc ** 2) * r_rt
                max_dc_vdrop_pct = max(max_dc_vdrop_pct, vd_pct)
                dc_vdrop_compliant = dc_vdrop_compliant and ok_vd
                dc_cable_meters_by_mm2[mm2] = dc_cable_meters_by_mm2.get(mm2, 0.0) + 2.0 * l_1w * par
                dc_routes.append({"kind": "string", "from": f"STR-{anc['string_index']:03d}", "to": inv["id"], "points": pts, "length_1way_m": round(l_1w, 2), "section_mm2": mm2, "parallel": par, "vdrop_pct": round(vd_pct, 3), "vdrop_compliant": ok_vd})
                string_assignments.append({"string_id": f"STR-{anc['string_index']:03d}", "inverter_id": inv["id"], "combiner_id": None, "x": round(anc["x"], 3), "y": round(anc["y"], 3), "z": round(anc["z"], 3), "dc_section_mm2": mm2})

    if not dc_vdrop_compliant:
        warnings.append(f"DC cable max voltage drop ({max_dc_vdrop_pct:.3f}%) exceeds target limit ({dc_max_vdrop:.2f}%) even at maximum standard cross-section/parallel runs.")

    i_array_stc = n_strings * imp_stc
    r_dc_array_mohm = (total_dc_power_loss_w / (i_array_stc ** 2)) * 1000.0 if i_array_stc > 1e-6 else 0.0
    dc_loss_stc_pct = (total_dc_power_loss_w / (p_dc_stc_kw * 1000.0)) * 100.0 if p_dc_stc_kw > 1e-6 else 0.0

    # 4. Optional Multi-Transformer MV Subfield Zoning & A* Collector Network (v0.29.0)
    mv_opt = opts.get("mv_collection")
    use_mv_net = bool(mv_opt) or (opts.get("n_mv_transformers") is not None) or (opts.get("mv_transformer_ac_kw") is not None)
    mv_plan: dict[str, Any] | None = None
    tx_pt = (transformer["x"], transformer["y"], transformer["z"])
    if use_mv_net:
        from pvsyst_auto.engineering._mv_collection import plan_mv_collection_network
        mv_cfg = mv_opt if isinstance(mv_opt, dict) else {}
        merged_excl = [
            *list(opts.get("exclusion_zones") or ()),
            *list(mv_cfg.get("exclusion_zones") or ()),
        ]
        mv_plan = plan_mv_collection_network(
            inverters=inverters,
            inv_ac_kw=inv_ac_kw,
            substation=tx_pt,
            exclusions=merged_excl or None,
            mv_voltage_kv=float(mv_cfg.get("mv_voltage_kv") or mv_voltage_kv),
            target_tx_ac_kw=float(mv_cfg.get("target_tx_ac_kw") or opts.get("mv_transformer_ac_kw") or 3125.0),
            n_subfields=mv_cfg.get("n_subfields", opts.get("n_mv_transformers")),
            topology_mode=str(mv_cfg.get("topology_mode") or opts.get("mv_topology_mode") or "daisy_chain"),
            max_tx_per_feeder=int(mv_cfg.get("max_tx_per_feeder") if mv_cfg.get("max_tx_per_feeder") is not None else (opts.get("max_tx_per_feeder") if opts.get("max_tx_per_feeder") is not None else 4)),
            mv_metal=str(mv_cfg.get("mv_metal") or opts.get("mv_metal") or "Aluminum"),
            max_mv_vdrop_pct=float(mv_cfg.get("max_mv_vdrop_pct") if mv_cfg.get("max_mv_vdrop_pct") is not None else 2.0),
            slack=float(mv_cfg.get("slack") if mv_cfg.get("slack") is not None else 1.05),
        )
        has_mv_tx = True
        mv_voltage_kv = float(mv_plan["mv_voltage_kv"])
        transformer["id"] = "MV-SUB-POI"
        transformer["mv_voltage_kv"] = mv_voltage_kv
        sf_tx_map = {t["subfield_id"]: t for t in mv_plan["mv_transformers"]}
        for inv, sf_id in zip(inverters, mv_plan["inverter_subfield_ids"]):
            inv["subfield_id"] = sf_id
            inv["mv_transformer_id"] = sf_tx_map[sf_id]["id"]

    # 4b. Route AC Inverter -> Subfield Transformer / POI & compute exact resistance-preserving PVsyst AC equivalent
    ac_routes: list[dict[str, Any]] = []
    ac_cable_meters_by_iso: dict[str, float] = {}
    i_inv_ac = (inv_ac_kw * 1000.0) / (math.sqrt(3.0) * v_ac_ll * pf)
    total_ac_loss_w = 0.0
    max_ac_vdrop_pct = 0.0
    ac_vdrop_compliant = True
    ac_sections_used: list[tuple[str, float, int, float]] = []

    if mv_plan is not None:
        sf_tx_map = {t["subfield_id"]: t for t in mv_plan["mv_transformers"]}
        ac_targets = [
            ((sf_tx_map[inv["subfield_id"]]["x"], sf_tx_map[inv["subfield_id"]]["y"], sf_tx_map[inv["subfield_id"]]["z"]),
             sf_tx_map[inv["subfield_id"]]["id"],
             max(1, int(sf_tx_map[inv["subfield_id"]]["inverter_count"])))
            for inv in inverters
        ]
    else:
        ac_targets = [(tx_pt, transformer["id"], n_inverters) for _ in inverters]

    ac_paths = _batch_manhattan_3d(
        [((inv["x"], inv["y"], inv["z"]), tgt_pt, False) for inv, (tgt_pt, _, _) in zip(inverters, ac_targets)],
        terrain=terrain,
    )
    for inv, (_, tgt_id, trench_n), (a_pts, a_glen) in zip(inverters, ac_targets, ac_paths):
        a_l1w = max(5.0, a_glen * slack)
        iso_id, a_mm2, a_par, r_ph, a_vd, a_ok = _size_ac_cable(
            length_1way_m=a_l1w, i_ac_a=i_inv_ac, v_ac_ll_v=v_ac_ll, metal=ac_metal,
            max_vdrop_pct=ac_max_vdrop, rho_ac=rho_ac, temp_factor=temp_f, base_group_factor=group_f,
            shared_trench_circuits=trench_n, explicit_grouping=explicit_grouping,
        )
        total_ac_loss_w += 3.0 * (i_inv_ac ** 2) * r_ph
        max_ac_vdrop_pct = max(max_ac_vdrop_pct, a_vd)
        ac_vdrop_compliant = ac_vdrop_compliant and a_ok
        ac_sections_used.append((iso_id, a_mm2, a_par, a_l1w))
        ac_cable_meters_by_iso[iso_id] = ac_cable_meters_by_iso.get(iso_id, 0.0) + a_l1w * a_par
        ac_routes.append({
            "from": inv["id"], "to": tgt_id, "points": a_pts,
            "length_1way_m": round(a_l1w, 2), "iso_section": iso_id, "section_mm2": a_mm2,
            "parallel": a_par, "metal": ac_metal, "vdrop_pct": round(a_vd, 3), "vdrop_compliant": a_ok,
        })

    if not ac_vdrop_compliant:
        warnings.append(f"AC collection feeder max voltage drop ({max_ac_vdrop_pct:.3f}%) exceeds target limit ({ac_max_vdrop:.2f}%) at {v_ac_ll:.0f} V; consider relocating MV substation or raising AC voltage.")

    p_ac_total_kw = n_inverters * inv_ac_kw
    ac_loss_pct = (total_ac_loss_w / (p_ac_total_kw * 1000.0)) * 100.0 if p_ac_total_kw > 1e-6 else 0.0

    # Exact resistance-preserving equivalent single-run length at dominant ISO 60228 section:
    # sum(L_i / (mm2_i * par_i)) == n_inverters * (L_eq / rep_mm2) => preserves total I^2*R AC loss to 0.00% error!
    rep_iso, rep_mm2, rep_par, _ = max(ac_sections_used, key=lambda item: (item[1], item[2]))
    sum_l_over_s = sum(l_i / (mm2_i * par_i) for _, mm2_i, par_i, l_i in ac_sections_used)
    eff_pvsyst_ac_len = max(0.1, round((rep_mm2 / len(ac_sections_used)) * sum_l_over_s, 1))

    # 5. Build Structured Electrical BOM Table with honest Vdrop status
    n_modules_total = n_strings * n_mod_ser
    n_tables = valid_table_count if valid_table_count > 0 else n_strings
    mod_label = str(electrical.get("module_name") or f"PV Module ({vmp_stc * imp_stc:.0f} Wp)")
    inv_label = str(electrical.get("inverter_name") or f"String Inverter ({inv_ac_kw:.0f} kW)")
    bess_kwh = float(electrical.get("bess_kwh") or 0.0)
    bess_pcs_kw = float(electrical.get("bess_pcs_kw") or 0.0)
    bess_coupling = str(electrical.get("bess_coupling") or "AC-Coupled")
    dc_vd_note = (
        f"Slack x{slack:.2f}, max Vdrop {max_dc_vdrop_pct:.2f}% <= {dc_max_vdrop:.1f}% (derate={derate:.2f})"
        if dc_vdrop_compliant
        else f"Slack x{slack:.2f}, WARNING max Vdrop {max_dc_vdrop_pct:.2f}% EXCEEDS {dc_max_vdrop:.1f}%"
    )
    ac_vd_note = (
        f"3-ph circuit length, max Vdrop {max_ac_vdrop_pct:.2f}% <= {ac_max_vdrop:.1f}% (derate={derate:.2f})"
        if ac_vdrop_compliant
        else f"3-ph circuit length, WARNING max Vdrop {max_ac_vdrop_pct:.2f}% EXCEEDS {ac_max_vdrop:.1f}%"
    )
    bom_items: list[dict[str, Any]] = [
        {"category": "PV Array", "item": "PV Modules", "spec": mod_label, "unit": "pcs", "quantity": n_modules_total, "note": f"{n_strings} strings x {n_mod_ser} mod/str ({p_dc_stc_kw:.2f} kWp)"},
        {"category": "Structure", "item": "Mounting Tables / Racks", "spec": str(electrical.get("mounting_type") or "PV Array Structure"), "unit": "tables", "quantity": n_tables, "note": "3D layout table count"},
        {"category": "Power Conversion", "item": "PV Inverters", "spec": inv_label, "unit": "units", "quantity": n_inverters, "note": f"Total {p_ac_total_kw:.1f} kW AC @ {v_ac_ll:.0f} V ({n_mppt} MPPT)"},
    ]
    if combiners:
        bom_items.append({"category": "DC BOS", "item": "DC Combiner Boxes", "spec": f"{strings_per_comb}-in-1 1500V DC IP65 + SPD", "unit": "units", "quantity": len(combiners), "note": "String aggregation"})
    for mm2 in sorted(dc_cable_meters_by_mm2):
        bom_items.append({
            "category": "DC Cabling", "item": f"PV1-F / H1Z2Z2-K DC Cable ({mm2:g} mm2 Cu)",
            "spec": f"1x{mm2:g} mm2 Copper (Red+Black total)", "unit": "m",
            "quantity": round(dc_cable_meters_by_mm2[mm2], 1), "note": dc_vd_note,
        })
    for iso_id in sorted(ac_cable_meters_by_iso, key=lambda s: int(s.split("_")[1])):
        mm2_v = int(iso_id.split("_")[1])
        bom_items.append({
            "category": "AC Cabling", "item": f"AC Collection Cable 3C+{mm2_v} mm2 ({ac_metal})",
            "spec": f"{iso_id} ({ac_metal}, 0.6/1kV XLPE)", "unit": "m",
            "quantity": round(ac_cable_meters_by_iso[iso_id], 1), "note": ac_vd_note,
        })
    if mv_plan is not None:
        max_tx_kva = max((t["rated_kva"] for t in mv_plan["mv_transformers"]), default=3500)
        bom_items.append({
            "category": "MV Substation", "item": "MV Step-Up Transformer Stations (Subfields)",
            "spec": f"{max_tx_kva} kVA {v_ac_ll / 1000.0:.2f}/{mv_voltage_kv:g} kV ({mv_plan['topology_mode']})",
            "unit": "units", "quantity": mv_plan["subfield_count"],
            "note": f"{mv_plan['feeder_count']} MV feeders, max Vdrop {mv_plan['max_mv_vdrop_pct']:.2f}%, loss {mv_plan['mv_loss_pct']:.2f}%",
        })
        for sec_lbl, sec_m in mv_plan["mv_cable_by_section_m"].items():
            bom_items.append({
                "category": "MV Cabling", "item": f"MV Collector Cable 3x{sec_lbl} ({mv_plan['mv_metal']})",
                "spec": f"{mv_voltage_kv:g} kV XLPE Armored ({mv_plan['mv_metal']})",
                "unit": "m", "quantity": sec_m,
                "note": f"{mv_plan['feeder_count']} feeders ({mv_plan['topology_mode']}), A* exclusion-avoiding",
            })
        if not mv_plan["all_routable"]:
            warnings.append(f"MV collection network has unroutable hops ({mv_plan['unroutable_hops']}) or blocked transformer pads ({mv_plan['pad_conflicts']}); export blocked.")
        if not mv_plan["mv_ampacity_compliant"]:
            warnings.append("MV collection feeder current exceeds maximum standard cable ampacity.")
        if not mv_plan["mv_vdrop_compliant"]:
            warnings.append(f"MV collection network max cumulative feeder voltage drop ({mv_plan['max_mv_vdrop_pct']:.3f}%) exceeds target limit.")
    elif has_mv_tx:
        tx_kva = int(math.ceil(p_ac_total_kw * 1.10 / 50.0) * 50)
        bom_items.append({
            "category": "MV Substation", "item": "MV Step-Up Transformer Station",
            "spec": f"{tx_kva} kVA {v_ac_ll / 1000.0:.2f}/{mv_voltage_kv:g} kV",
            "unit": "units", "quantity": 1, "note": "Includes LV/MV switchgear & protection",
        })

    grading_piles: dict[str, Any] | None = None
    gr_opt = opts.get("grading_piles")
    if gr_opt and tables and terrain is not None:
        from pvsyst_auto.scene._grading_piles import optimize_terrain_grading_and_piles
        gr_cfg = gr_opt if isinstance(gr_opt, dict) else {}
        grading_piles = optimize_terrain_grading_and_piles(
            tables=tables,
            terrain=terrain,
            **{k: v for k, v in gr_cfg.items() if k in {
                "pile_spacing_m", "min_reveal_m", "max_reveal_m", "embedment_m",
                "max_slope_deg", "pile_steel_kg_per_m", "earthwork_unit_cost_usd_m3", "steel_unit_cost_usd_ton",
            }},
        )
    if bess_kwh > 0.0:
        bom_items.append({
            "category": "BESS", "item": "Battery Energy Storage System",
            "spec": f"{bess_kwh:.0f} kWh / {bess_pcs_kw:.0f} kW PCS",
            "unit": "system", "quantity": 1, "note": bess_coupling,
        })
    bom_items.append({
        "category": "Protection & Earthing", "item": "MC4 Connectors & Earthing Kit",
        "spec": "IP68 MC4 pairs (2 per string) + PE bonding",
        "unit": "pairs", "quantity": n_strings * 2, "note": "String positive/negative terminations",
    })

    tco_plan: dict[str, Any] | None = None
    tco_opt = opts.get("optimize_tco")
    if tco_opt:
        from pvsyst_auto.engineering._cable_tco import optimize_cable_tco_8760
        tco_cfg = tco_opt if isinstance(tco_opt, dict) else {}
        comb_str_cnt = {cb["id"]: int(cb["string_count"]) for cb in combiners}
        ac_pf = float(tco_cfg.get("power_factor", opts.get("ac_power_factor", 0.98)))
        tco_feeders: list[dict[str, Any]] = []
        for dr in dc_routes:
            is_str = dr["kind"] == "string"
            n_s_leg = 1 if is_str else comb_str_cnt.get(dr["from"], max(1, strings_per_comb))
            vd_lim = dc_max_vdrop * (0.65 if (is_str and combiners) else (0.35 if not is_str else 1.0))
            tco_feeders.append({
                "id": f"DC:{dr['from']}->{dr['to']}",
                "length_1way_m": float(dr["length_1way_m"]),
                "i_rated_a": float(imp_stc * n_s_leg),
                "i_design_a": float(1.25 * isc_stc * n_s_leg),
                "v_nom_v": float(v_str_mp),
                "is_three_phase": False,
                "metal": "Copper",
                "parallel_runs": int(dr.get("parallel", 1)),
                "max_vdrop_pct": float(vd_lim),
                "burial_mode": "air" if is_str else "direct_buried",
                "min_section_mm2": 4.0 if is_str else 16.0,
            })
        for ar in ac_routes:
            i_ac_real = float(inv_ac_kw * 1000.0 / (math.sqrt(3.0) * v_ac_ll * max(0.5, abs(ac_pf))))
            tco_feeders.append({
                "id": f"AC:{ar['from']}->{ar['to']}",
                "length_1way_m": float(ar["length_1way_m"]),
                "i_rated_a": i_ac_real,
                "i_design_a": i_ac_real * 1.25,
                "v_nom_v": float(v_ac_ll),
                "is_three_phase": True,
                "metal": ac_metal,
                "parallel_runs": int(ar.get("parallel", 1)),
                "power_factor": ac_pf,
                "max_vdrop_pct": float(ac_max_vdrop),
                "burial_mode": "direct_buried",
                "min_section_mm2": 10.0,
            })
        tco_plan = optimize_cable_tco_8760(
            feeders=tco_feeders,
            derating=derate,
            **{k: v for k, v in tco_cfg.items() if k in {
                "load_frac_8760", "tamb_8760", "ghi_8760", "soil_rho_km_w",
                "electricity_price_usd_kwh", "discount_rate", "project_life_years", "annual_degradation",
            }},
        )

    return {
        "summary": {
            "project": str(electrical.get("project") or "PV System"),
            "module_name": mod_label,
            "inverter_name": inv_label,
            "n_modules": n_modules_total,
            "n_tables": n_tables,
            "n_strings": n_strings,
            "modules_per_string": n_mod_ser,
            "n_inverters": n_inverters,
            "n_combiners": len(combiners),
            "installed_dc_kw": round(p_dc_stc_kw, 3),
            "installed_ac_kw": round(p_ac_total_kw, 3),
            "inverter_ac_kw": round(inv_ac_kw, 3),
            "dc_ac_ratio": round(p_dc_stc_kw / p_ac_total_kw, 3) if p_ac_total_kw > 0 else 0.0,
            "has_mv_transformer": has_mv_tx,
            "mv_voltage_kv": mv_voltage_kv,
            **({"hv_voltage_kv": hv_voltage_kv} if hv_voltage_kv is not None else {}),
            "bess_kwh": bess_kwh,
            "bess_pcs_kw": bess_pcs_kw,
            "bess_coupling": bess_coupling,
            "total_dc_cable_m": round(sum(dc_cable_meters_by_mm2.values()), 1),
            "total_ac_cable_m": round(sum(ac_cable_meters_by_iso.values()), 1),
            "dc_cable_by_section_m": {f"{k:g}mm2": round(v, 1) for k, v in sorted(dc_cable_meters_by_mm2.items())},
            "ac_cable_by_section_m": {k: round(v, 1) for k, v in sorted(ac_cable_meters_by_iso.items())},
            "r_dc_array_mohm": round(r_dc_array_mohm, 3),
            "dc_loss_stc_pct": round(dc_loss_stc_pct, 3),
            "max_dc_vdrop_pct": round(max_dc_vdrop_pct, 3),
            "dc_vdrop_compliant": dc_vdrop_compliant,
            "ac_loss_pct": round(ac_loss_pct, 3),
            "max_ac_vdrop_pct": round(max_ac_vdrop_pct, 3),
            "ac_vdrop_compliant": ac_vdrop_compliant,
            "pvsyst_dc_cabling": {"mode": "resistance", "value": round(r_dc_array_mohm, 3)},
            "pvsyst_ac_cabling": {"length_m": eff_pvsyst_ac_len, "metal": ac_metal, "section": rep_iso},
            "ac_parallel_runs_rep": rep_par,
            "cable_slack_factor": slack,
            "ampacity_derating_factor": round(derate, 4),
            "v_string_mp_v": round(v_str_mp, 2),
            "v_string_oc_v": round(n_mod_ser * voc_stc, 2),
            "v_ac_ll_v": v_ac_ll,
            **({
                "mv_subfield_count": mv_plan["subfield_count"],
                "mv_feeder_count": mv_plan["feeder_count"],
                "total_mv_cable_m": mv_plan["total_mv_cable_m"],
                "mv_loss_pct": mv_plan["mv_loss_pct"],
                "max_mv_vdrop_pct": mv_plan["max_mv_vdrop_pct"],
                "mv_vdrop_compliant": mv_plan["mv_vdrop_compliant"],
            } if mv_plan is not None else {}),
        },
        **({"warnings": warnings} if warnings else {}),
        **({"mv_collection": mv_plan} if mv_plan is not None else {}),
        **({"grading_piles": grading_piles} if grading_piles is not None else {}),
        **({"cable_tco": tco_plan} if tco_plan is not None else {}),
        "bom_items": bom_items,
        "routes": {
            "strings": string_assignments,
            "combiners": combiners,
            "inverters": inverters,
            "transformer": transformer,
            "dc_routes": dc_routes,
            "ac_routes": ac_routes,
            **({
                "mv_transformers": mv_plan["mv_transformers"],
                "mv_routes": mv_plan["mv_routes"],
            } if mv_plan is not None else {}),
        },
    }

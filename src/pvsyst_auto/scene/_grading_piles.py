"""3D per-row terrain grading (Zero-Grading vs Balanced Cut-and-Fill) & pile length BOM (v0.29.0).

Uses Rust `optimize_terrain_grading_and_piles_rs` with exact 1:1 pure-Python fallback under
`PVSYST_DISABLE_RUST=1`.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


def _row_endpoints_from_table(tbl: dict[str, Any]) -> tuple[float, float, float, float, float]:
    """Extract row axis endpoints (x0, y0, x1, y1) and grading band width from a PV table dict."""
    is_tracker = tbl.get("kind") == "tracker" or any(k in tbl for k in ("axis_azimuth_deg", "axis_tilt_deg", "axis_length_m", "tracker_width_m"))
    if isinstance(tbl.get("origin_m"), (list, tuple)) and len(tbl["origin_m"]) >= 2:
        ox, oy = float(tbl["origin_m"][0]), float(tbl["origin_m"][1])
        if is_tracker:
            # Native tracker: larg_shed_m is axis length along (sin(az), cos(az)), long_shed_m is chord width
            axis_len = float(tbl.get("larg_shed_m") or tbl.get("axis_length_m") or tbl.get("length_m") or 20.0)
            chord_w = float(tbl.get("long_shed_m") or tbl.get("tracker_width_m") or tbl.get("width_m") or 2.5)
            az_r = math.radians(float(tbl.get("axis_azimuth_deg", tbl.get("azimuth_deg", 0.0))))
            dx, dy = math.sin(az_r), math.cos(az_r)
            return (ox - 0.5 * axis_len * dx, oy - 0.5 * axis_len * dy, ox + 0.5 * axis_len * dx, oy + 0.5 * axis_len * dy, max(1.5, chord_w))
        long_s = float(tbl.get("long_shed_m") or tbl.get("length_m") or tbl.get("width_m") or 20.0)
        larg_s = float(tbl.get("larg_shed_m") or tbl.get("depth_m") or 2.5)
        az_r = math.radians(float(tbl.get("azimuth_deg", 0.0)))
        dx, dy = math.cos(az_r), -math.sin(az_r)
        return (ox - 0.5 * long_s * dx, oy - 0.5 * long_s * dy, ox + 0.5 * long_s * dx, oy + 0.5 * long_s * dy, max(1.5, larg_s))
    cx = float(tbl.get("x", tbl.get("x_m", 0.0)))
    cy = float(tbl.get("y", tbl.get("y_m", 0.0)))
    if is_tracker:
        axis_len = float(tbl.get("axis_length_m") or tbl.get("larg_shed_m") or tbl.get("length_m") or 20.0)
        chord_w = float(tbl.get("tracker_width_m") or tbl.get("long_shed_m") or tbl.get("width_m") or 2.5)
        az_r = math.radians(float(tbl.get("axis_azimuth_deg", tbl.get("azimuth_deg", 0.0))))
        dx, dy = math.sin(az_r), math.cos(az_r)
        return (cx - 0.5 * axis_len * dx, cy - 0.5 * axis_len * dy, cx + 0.5 * axis_len * dx, cy + 0.5 * axis_len * dy, max(1.5, chord_w))
    w = float(tbl.get("width_m", tbl.get("length_m", 12.0)))
    d = float(tbl.get("depth_m", 3.0))
    az_r = math.radians(float(tbl.get("azimuth_deg", 0.0)))
    dx, dy = math.cos(az_r), -math.sin(az_r)
    return (cx - 0.5 * w * dx, cy - 0.5 * w * dy, cx + 0.5 * w * dx, cy + 0.5 * w * dy, max(1.5, d))


def _sample_tin_z_py(
    x: float,
    y: float,
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    tri_boxes: list[tuple[float, float, float, float]],
    default_z: float,
) -> float:
    for (a, b, c), (x0, x1, y0, y1) in zip(tris, tri_boxes):
        if x < x0 - 1e-6 or x > x1 + 1e-6 or y < y0 - 1e-6 or y > y1 + 1e-6:
            continue
        ax, ay, az = verts[a]
        bx, by, bz = verts[b]
        cx, cy, cz = verts[c]
        det = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(det) < 1e-12:
            continue
        l1 = ((by - cy) * (x - cx) + (cx - bx) * (y - cy)) / det
        l2 = ((cy - ay) * (x - cx) + (ax - cx) * (y - cy)) / det
        l3 = 1.0 - l1 - l2
        if l1 >= -1e-6 and l2 >= -1e-6 and l3 >= -1e-6:
            return l1 * az + l2 * bz + l3 * cz
    best_d2, best_z = math.inf, default_z
    for vx, vy, vz in verts:
        d2 = (x - vx) ** 2 + (y - vy) ** 2
        if d2 < best_d2:
            best_d2, best_z = d2, vz
    return best_z


def _optimize_grading_py(
    rows: list[tuple[float, float, float, float, float]],
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    pile_spacing_m: float,
    min_reveal_m: float,
    max_reveal_m: float,
    embedment_m: float,
    max_slope_deg: float,
    pile_steel_kg_per_m: float,
) -> list[tuple[int, float, int, float, float, float, float, float, float]]:
    default_z = sum(v[2] for v in verts) / len(verts)
    n_v = len(verts)
    valid_tris = [(a, b, c) for a, b, c in tris if 0 <= a < n_v and 0 <= b < n_v and 0 <= c < n_v]
    tri_boxes = [
        (min(verts[a][0], verts[b][0], verts[c][0]), max(verts[a][0], verts[b][0], verts[c][0]),
         min(verts[a][1], verts[b][1], verts[c][1]), max(verts[a][1], verts[b][1], verts[c][1]))
        for a, b, c in valid_tris
    ]
    max_tan = math.tan(math.radians(max_slope_deg))
    slopes = [0.0] if max_tan <= 1e-9 else [-max_tan + 2.0 * max_tan * k / 40.0 for k in range(41)]

    out = []
    for x0, y0, x1, y1, band_w in rows:
        raw_len = math.hypot(x1 - x0, y1 - y0)
        row_len = max(1.0, raw_len)
        ux, uy = ((x1 - x0) / raw_len, (y1 - y0) / raw_len) if raw_len > 1e-9 else (1.0, 0.0)
        px, py = -uy, ux
        n_piles = max(2, int(math.ceil(row_len / pile_spacing_m)) + 1)
        eff_sp = row_len / (n_piles - 1)
        eff_w = max(1.0, band_w)
        cross_off = 0.4 * eff_w
        ss = [(i / (n_piles - 1)) * row_len for i in range(n_piles)]
        zg = []
        zg_band = []
        for i in range(n_piles):
            t = i / (n_piles - 1)
            x, y = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
            zc = _sample_tin_z_py(x, y, verts, valid_tris, tri_boxes, default_z)
            zl = _sample_tin_z_py(x - cross_off * px, y - cross_off * py, verts, valid_tris, tri_boxes, zc)
            zr = _sample_tin_z_py(x + cross_off * px, y + cross_off * py, verts, valid_tris, tri_boxes, zc)
            zg.append(zc)
            zg_band.append((zl, zc, zr))

        best_zg_rev, best_zg_a, best_zg_b = math.inf, 0.0, 0.0
        for b in slopes:
            a_req = max(zg[i] + min_reveal_m - b * ss[i] for i in range(n_piles))
            max_rev = max((a_req + b * ss[i]) - zg[i] for i in range(n_piles))
            if max_rev < best_zg_rev - 1e-12:
                best_zg_rev, best_zg_a, best_zg_b = max_rev, a_req, b

        zg_over = b0 = b1 = b2 = b3 = 0
        zg_steel = 0.0
        for i in range(n_piles):
            rev = max(min_reveal_m, best_zg_a + best_zg_b * ss[i] - zg[i])
            if rev > max_reveal_m + 1e-6:
                zg_over += 1
            if rev <= 1.5:
                b0 += 1
            elif rev <= 2.2:
                b1 += 1
            elif rev <= 3.0:
                b2 += 1
            else:
                b3 += 1
            zg_steel += (rev + embedment_m) * pile_steel_kg_per_m

        best_earth, best_cut, best_fill, best_gr_a, best_gr_b = math.inf, 0.0, 0.0, best_zg_a, best_zg_b
        for b in slopes:
            cands = []
            sum_mid = 0.0
            for i in range(n_piles):
                lo = zg[i] + min_reveal_m - b * ss[i]
                hi = zg[i] + max_reveal_m - b * ss[i]
                cands.extend((lo, hi))
                sum_mid += 0.5 * (lo + hi)
            cands.append(sum_mid / n_piles)
            for a in cands:
                cut_s = fill_s = 0.0
                for i in range(n_piles):
                    zr = a + b * ss[i]
                    z_max_g, z_min_g = zr - min_reveal_m, zr - max_reveal_m
                    for z_pt in zg_band[i]:
                        if z_pt > z_max_g:
                            cut_s += z_pt - z_max_g
                        elif z_pt < z_min_g:
                            fill_s += z_min_g - z_pt
                tot = cut_s + fill_s
                if tot < best_earth - 1e-12:
                    best_earth = tot
                    cell_area = eff_sp * (eff_w / 3.0)
                    best_cut = cut_s * cell_area
                    best_fill = fill_s * cell_area
                    best_gr_a, best_gr_b = a, b

        gr_max_rev = gr_steel = signed_sum = 0.0
        for i in range(n_piles):
            zr = best_gr_a + best_gr_b * ss[i]
            z_max_g, z_min_g = zr - min_reveal_m, zr - max_reveal_m
            for z_pt in zg_band[i]:
                signed_sum += z_pt - max(z_min_g, min(z_max_g, z_pt))
            z_graded_c = max(z_min_g, min(z_max_g, zg[i]))
            rev = max(min_reveal_m, min(max_reveal_m, zr - z_graded_c))
            gr_max_rev = max(gr_max_rev, rev)
            gr_steel += (rev + embedment_m) * pile_steel_kg_per_m
        out.append(((n_piles, zg_over, b0, b1, b2, b3), (best_zg_rev, zg_steel, best_cut, best_fill, gr_max_rev, gr_steel, signed_sum / (n_piles * 3))))
    return out


def optimize_terrain_grading_and_piles(
    *,
    tables: list[dict[str, Any]],
    terrain: Any,
    pile_spacing_m: float = 6.0,
    min_reveal_m: float = 0.8,
    max_reveal_m: float = 2.2,
    embedment_m: float = 1.8,
    max_slope_deg: float = 12.0,
    pile_steel_kg_per_m: float = 18.5,
    earthwork_unit_cost_usd_m3: float = 8.5,
    steel_unit_cost_usd_ton: float = 1350.0,
) -> dict[str, Any]:
    """Compare Zero-Grading (pile-only) vs Balanced Cut-and-Fill BOS earthwork & pile steel BOM."""
    for nm, v in (
        ("pile_spacing_m", pile_spacing_m), ("min_reveal_m", min_reveal_m),
        ("max_reveal_m", max_reveal_m), ("embedment_m", embedment_m),
        ("max_slope_deg", max_slope_deg), ("pile_steel_kg_per_m", pile_steel_kg_per_m),
        ("earthwork_unit_cost_usd_m3", earthwork_unit_cost_usd_m3),
        ("steel_unit_cost_usd_ton", steel_unit_cost_usd_ton),
    ):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{nm} must be a finite number")
    if (
        float(pile_spacing_m) <= 0.5
        or float(min_reveal_m) < 0.0
        or float(max_reveal_m) <= float(min_reveal_m)
        or float(embedment_m) <= 0.0
        or not (0.0 <= float(max_slope_deg) <= 45.0)
        or float(pile_steel_kg_per_m) <= 0.0
        or float(earthwork_unit_cost_usd_m3) < 0.0
        or float(steel_unit_cost_usd_ton) < 0.0
    ):
        raise ValueError("Invalid pile/grading parameters")
    if not tables:
        return {"enabled": False, "backend": "none", "row_count": 0, "total_piles": 0}
    if isinstance(terrain, dict):
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in (terrain.get("vertices") or terrain.get("points") or ()) if len(p) >= 3]
        tris = [(int(t[0]), int(t[1]), int(t[2])) for t in (terrain.get("triangles") or ()) if len(t) >= 3]
    elif hasattr(terrain, "vertices"):
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in terrain.vertices]
        tris = [(int(t[0]), int(t[1]), int(t[2])) for t in getattr(terrain, "triangles", ())]
    else:
        verts = [(float(p[0]), float(p[1]), float(p[2])) for p in terrain if len(p) >= 3]
        tris = []
    if not verts:
        return {"enabled": False, "backend": "none", "row_count": 0, "total_piles": 0}

    rows = [_row_endpoints_from_table(t) for t in tables]
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "optimize_terrain_grading_and_piles_rs"):
        raw = rs.optimize_terrain_grading_and_piles_rs(
            rows, verts, tris, float(pile_spacing_m), float(min_reveal_m), float(max_reveal_m),
            float(embedment_m), float(max_slope_deg), float(pile_steel_kg_per_m),
        )
        backend = "rust_grading_piles"
    else:
        raw = _optimize_grading_py(
            rows, verts, tris, float(pile_spacing_m), float(min_reveal_m), float(max_reveal_m),
            float(embedment_m), float(max_slope_deg), float(pile_steel_kg_per_m),
        )
        backend = "python_grading_piles"

    tot_piles = sum(int(ic[0]) for ic, _ in raw)
    zg_over = sum(int(ic[1]) for ic, _ in raw)
    hist = {
        "<=1.5m": sum(int(ic[2]) for ic, _ in raw),
        "1.5-2.2m": sum(int(ic[3]) for ic, _ in raw),
        "2.2-3.0m": sum(int(ic[4]) for ic, _ in raw),
        ">3.0m": sum(int(ic[5]) for ic, _ in raw),
    }
    zg_max_rev = max(float(fv[0]) for _, fv in raw)
    zg_steel_ton = sum(float(fv[1]) for _, fv in raw) / 1000.0
    tot_cut = sum(float(fv[2]) for _, fv in raw)
    tot_fill = sum(float(fv[3]) for _, fv in raw)
    gr_max_rev = max(float(fv[4]) for _, fv in raw)
    gr_steel_ton = sum(float(fv[5]) for _, fv in raw) / 1000.0

    zg_bos_usd = zg_steel_ton * steel_unit_cost_usd_ton
    gr_bos_usd = gr_steel_ton * steel_unit_cost_usd_ton + (tot_cut + tot_fill) * earthwork_unit_cost_usd_m3
    zg_feasible = (zg_over == 0) and (zg_max_rev <= max_reveal_m + 1e-6)
    gr_feasible = gr_max_rev <= max_reveal_m + 1e-6
    if zg_feasible and gr_feasible:
        rec_strat = "zero_grading" if zg_bos_usd <= gr_bos_usd else "balanced_cut_fill"
    elif zg_feasible:
        rec_strat = "zero_grading"
    elif gr_feasible:
        rec_strat = "balanced_cut_fill"
    else:
        rec_strat = "infeasible"

    return {
        "enabled": True,
        "backend": backend,
        "earthwork_model": "cross_band_3pt_min_earthwork",
        "row_count": len(rows),
        "total_piles": tot_piles,
        "zero_grading": {
            "feasible": zg_feasible,
            "max_reveal_m": round(zg_max_rev, 3),
            "overlimit_piles": zg_over,
            "steel_ton": round(zg_steel_ton, 3),
            "estimated_bos_usd": round(zg_bos_usd, 2),
        },
        "balanced_cut_fill": {
            "feasible": gr_feasible,
            "cut_m3": round(tot_cut, 2),
            "fill_m3": round(tot_fill, 2),
            "total_earthwork_m3": round(tot_cut + tot_fill, 2),
            "net_earthwork_m3": round(tot_cut - tot_fill, 2),
            "spoil_m3": round(max(0.0, tot_cut - tot_fill), 2),
            "borrow_m3": round(max(0.0, tot_fill - tot_cut), 2),
            "max_reveal_m": round(gr_max_rev, 3),
            "steel_ton": round(gr_steel_ton, 3),
            "estimated_bos_usd": round(gr_bos_usd, 2),
        },
        "recommended_strategy": rec_strat,
        "pile_reveal_histogram": hist,
        "table_grading_m": [round(float(fv[6]), 3) for _, fv in raw],
        "table_max_reveal_m": [round(float(fv[0]), 3) for _, fv in raw],
    }

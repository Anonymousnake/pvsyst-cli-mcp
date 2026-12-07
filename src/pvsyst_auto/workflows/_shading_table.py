"""PVsyst-Grade Full-Sun-Trajectory 2D Shading Factor Table (`altitude x azimuth`) &
Fast 8,760h Bilinear Interpolation Shading Evaluator.

Powered by `rayon`-parallel Rust ``compute_shading_factor_table_rs`` &
``evaluate_8760_from_shading_table_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo

STANDARD_PVSYST_ALTITUDES_DEG: tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0)
STANDARD_PVSYST_AZIMUTHS_DEG: tuple[float, ...] = tuple(float(a) for a in range(-180, 181, 20))


def _quad_normal_and_orientation(
    c0: tuple[float, float, float], c1: tuple[float, float, float], c2: tuple[float, float, float], c3: tuple[float, float, float], pvsyst_frame: bool,
) -> tuple[tuple[float, float, float], float, float]:
    e1 = (c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2])
    e2 = (c2[0] - c0[0], c2[1] - c0[1], c2[2] - c0[2])
    e3 = (c3[0] - c0[0], c3[1] - c0[1], c3[2] - c0[2])
    nr = (e1[1] * e3[2] - e1[2] * e3[1], e1[2] * e3[0] - e1[0] * e3[2], e1[0] * e3[1] - e1[1] * e3[0])
    if sum(x * x for x in nr) <= 1e-12:
        nr = (e2[1] * e3[2] - e2[2] * e3[1], e2[2] * e3[0] - e2[0] * e3[2], e2[0] * e3[1] - e2[1] * e3[0])
    nl = math.sqrt(sum(x * x for x in nr))
    nv = (nr[0] / nl, nr[1] / nl, nr[2] / nl) if nl > 1e-12 else (0.0, 0.0, 1.0)
    if nv[2] < 0.0:
        nv = (-nv[0], -nv[1], -nv[2])
    enu = (-nv[0], -nv[1], nv[2]) if pvsyst_frame else nv
    tilt = math.degrees(math.acos(max(-1.0, min(1.0, enu[2]))))
    az = math.degrees(math.atan2(-enu[0], -enu[1])) if tilt > 0.25 else 0.0
    return nv, tilt, az


def _validate_axes(alts: list[float], azs: list[float]) -> None:
    if len(alts) < 2 or len(azs) < 2:
        raise ValueError("altitudes_deg and azimuths_deg must each have at least 2 sorted entries")
    for i, a in enumerate(alts):
        if not math.isfinite(a) or not (0.0 <= a <= 90.0) or (i > 0 and a <= alts[i - 1]):
            raise ValueError("altitudes_deg must be strictly increasing finite values in [0, 90]")
    for i, z in enumerate(azs):
        if not math.isfinite(z) or not (-180.0 <= z <= 180.0) or (i > 0 and z <= azs[i - 1]):
            raise ValueError("azimuths_deg must be strictly increasing finite values in [-180, 180]")


def compute_shading_factor_table(
    *,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    altitudes_deg: list[float] | None = None,
    azimuths_deg: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
) -> dict[str, Any]:
    """Generate a PVsyst-grade 2D `(altitude x azimuth)` linear & electrical Shading Factor Table."""
    alts = [float(a) for a in (altitudes_deg if altitudes_deg is not None else STANDARD_PVSYST_ALTITUDES_DEG)]
    azs = [float(z) for z in (azimuths_deg if azimuths_deg is not None else STANDARD_PVSYST_AZIMUTHS_DEG)]
    _validate_axes(alts, azs)
    if cell_layout not in ("half_cut", "full_cell"):
        raise ValueError("cell_layout must be 'half_cut' or 'full_cell'")
    obs = list(obstacle_tris or [])

    rs = require_rust_core()
    lin_tbl, elec_tbl, f_diff, f_alb, area = rs.compute_shading_factor_table_rs(
        table_quads, obs, alts, azs, cell_layout, bool(pvsyst_frame),
    )
    backend = "rust_shading_table"

    return {
        "enabled": True,
        "backend": backend,
        "cell_layout": cell_layout,
        "table_count": len(table_quads),
        "total_collector_area_m2": round(float(area), 2),
        "altitudes_deg": alts,
        "azimuths_deg": azs,
        "linear_table": [[round(float(v), 5) for v in row] for row in lin_tbl],
        "electrical_table": [[round(float(v), 5) for v in row] for row in elec_tbl],
        "diffuse_shading_factor": round(float(f_diff), 5),
        "albedo_shading_factor": round(float(f_alb), 5),
    }


def compute_orientation_shading_tables(
    *,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    altitudes_deg: list[float] | None = None,
    azimuths_deg: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
    orientation_tolerance_deg: float = 2.5,
) -> dict[str, Any]:
    """Build per-orientation 2D Shading Factor Tables while retaining the full scene as occluders."""
    if not table_quads:
        return compute_shading_factor_table(
            table_quads=[], obstacle_tris=obstacle_tris, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
    clusters: list[dict[str, Any]] = []
    for q in table_quads:
        _, tilt, az = _quad_normal_and_orientation(q[0], q[1], q[2], q[3], pvsyst_frame)
        matched = None
        for cl in clusters:
            d_az = abs(((az - cl["az"] + 180.0) % 360.0) - 180.0)
            if abs(tilt - cl["tilt"]) <= orientation_tolerance_deg and (tilt < 1.0 or d_az <= orientation_tolerance_deg):
                matched = cl
                break
        if matched is None:
            clusters.append({"tilt": tilt, "az": az, "quads": [q]})
        else:
            n = len(matched["quads"])
            matched["tilt"] = (matched["tilt"] * n + tilt) / (n + 1)
            matched["quads"].append(q)
    if len(clusters) == 1:
        res = compute_shading_factor_table(
            table_quads=table_quads, obstacle_tris=obstacle_tris, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
        res["tilt_deg"] = round(clusters[0]["tilt"], 2)
        res["azimuth_deg"] = round(clusters[0]["az"], 2)
        return res

    base_obs = list(obstacle_tris or [])
    orient_tables: list[dict[str, Any]] = []
    for idx, cl in enumerate(clusters):
        member_ids = {id(q) for q in cl["quads"]}
        extra_occ = list(base_obs)
        for q in table_quads:
            if id(q) not in member_ids:
                extra_occ.append((q[0], q[1], q[2]))
                extra_occ.append((q[0], q[2], q[3]))
        ot = compute_shading_factor_table(
            table_quads=cl["quads"], obstacle_tris=extra_occ, altitudes_deg=altitudes_deg,
            azimuths_deg=azimuths_deg, cell_layout=cell_layout, pvsyst_frame=pvsyst_frame,
        )
        ot["orientation_index"] = idx + 1
        ot["tilt_deg"] = round(cl["tilt"], 2)
        ot["azimuth_deg"] = round(cl["az"], 2)
        orient_tables.append(ot)

    dom = max(orient_tables, key=lambda item: item["total_collector_area_m2"])
    return {
        "enabled": True,
        "backend": dom["backend"],
        "cell_layout": cell_layout,
        "multi_orientation": True,
        "orientation_count": len(orient_tables),
        "table_count": len(table_quads),
        "total_collector_area_m2": round(sum(o["total_collector_area_m2"] for o in orient_tables), 2),
        "altitudes_deg": dom["altitudes_deg"],
        "azimuths_deg": dom["azimuths_deg"],
        "linear_table": dom["linear_table"],
        "electrical_table": dom["electrical_table"],
        "diffuse_shading_factor": dom["diffuse_shading_factor"],
        "albedo_shading_factor": dom["albedo_shading_factor"],
        "orientations": orient_tables,
    }


def evaluate_8760_from_shading_table(
    *,
    shading_table: dict[str, Any],
    latitude_deg: float,
    tilt_deg: float = 20.0,
    azimuth_deg: float = 0.0,
    albedo: float = 0.2,
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
) -> dict[str, Any]:
    """Evaluate 8,760h linear, electrical, and diffuse shading losses from a precomputed 2D Shading Factor Table."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if isinstance(albedo, bool) or not math.isfinite(float(albedo)) or not (0.0 <= float(albedo) <= 1.0):
        raise ValueError("albedo must be finite in [0, 1]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, _ = generate_clear_sky_meteo(float(latitude_deg))
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not (math.isfinite(float(gv)) and math.isfinite(float(dv))):
            raise ValueError(f"non-finite weather sample at index {h}")

    if isinstance(shading_table.get("orientations"), list) and len(shading_table["orientations"]) >= 2:
        sub_evals = []
        tot_area = tot_inc = tot_gl = tot_ge = 0.0
        backend = "rust_shading_table_eval"
        for ot in shading_table["orientations"]:
            ev = evaluate_8760_from_shading_table(
                shading_table=ot, latitude_deg=latitude_deg,
                tilt_deg=float(ot.get("tilt_deg", tilt_deg)), azimuth_deg=float(ot.get("azimuth_deg", azimuth_deg)),
                albedo=albedo, ghi_8760=ghi_8760, dhi_8760=dhi_8760,
            )
            area_o = max(1e-6, float(ot.get("total_collector_area_m2", 1.0)))
            tot_area += area_o
            tot_inc += area_o * ev["glob_inc_kwh_m2"]
            tot_gl += area_o * ev["glob_eff_linear_kwh_m2"]
            tot_ge += area_o * ev["glob_eff_electrical_kwh_m2"]
            backend = ev["backend"]
            sub_evals.append({**ev, "tilt_deg": ot.get("tilt_deg"), "azimuth_deg": ot.get("azimuth_deg"), "area_m2": area_o})
        gi, gl, ge = tot_inc / tot_area, tot_gl / tot_area, tot_ge / tot_area
        t_lin = ((gi - gl) / gi * 100.0) if gi > 1e-6 else 0.0
        t_el = ((gi - ge) / gi * 100.0) if gi > 1e-6 else 0.0
        return {
            "backend": backend,
            "multi_orientation": True,
            "orientation_evaluations": sub_evals,
            "total_linear_loss_pct": round(t_lin, 3),
            "total_electrical_loss_pct": round(t_el, 3),
            "mismatch_amplification_ratio": round((t_el / t_lin) if t_lin > 1e-6 else 1.0, 3),
            "glob_inc_kwh_m2": round(gi, 2),
            "glob_eff_linear_kwh_m2": round(gl, 2),
            "glob_eff_electrical_kwh_m2": round(ge, 2),
        }

    if isinstance(tilt_deg, bool) or not math.isfinite(float(tilt_deg)) or not (0.0 <= float(tilt_deg) <= 90.0):
        raise ValueError("tilt_deg must be finite in [0, 90]")
    if isinstance(azimuth_deg, bool) or not math.isfinite(float(azimuth_deg)) or not (-180.0 <= float(azimuth_deg) <= 180.0):
        raise ValueError("azimuth_deg must be finite in [-180, 180]")

    alts = [float(a) for a in shading_table["altitudes_deg"]]
    azs = [float(z) for z in shading_table["azimuths_deg"]]
    _validate_axes(alts, azs)
    lin_tbl = [[float(v) for v in row] for row in shading_table["linear_table"]]
    elec_tbl = [[float(v) for v in row] for row in shading_table["electrical_table"]]
    na, nz = len(alts), len(azs)
    if len(lin_tbl) != na or len(elec_tbl) != na:
        raise ValueError("Invalid shading table dimensions")
    for r in range(na):
        if len(lin_tbl[r]) != nz or len(elec_tbl[r]) != nz:
            raise ValueError("Shading table row width mismatch")
        if any(not math.isfinite(v) for v in lin_tbl[r]) or any(not math.isfinite(v) for v in elec_tbl[r]):
            raise ValueError("Shading table entries must be finite")
    fd = float(shading_table.get("diffuse_shading_factor", 0.0))
    fa = float(shading_table.get("albedo_shading_factor", 0.0))
    if not (math.isfinite(fd) and 0.0 <= fd <= 1.0 and math.isfinite(fa) and 0.0 <= fa <= 1.0):
        raise ValueError("diffuse_shading_factor and albedo_shading_factor must be finite in [0, 1]")

    rs = require_rust_core()
    b_lin, b_el, d_l, t_lin, t_el, gi, gl, ge = rs.evaluate_8760_from_shading_table_rs(
        float(latitude_deg), float(tilt_deg), float(azimuth_deg), float(albedo),
        ghi_8760, dhi_8760, alts, azs, lin_tbl, elec_tbl, fd, fa,
    )
    backend = "rust_shading_table_eval"

    return {
        "backend": backend,
        "beam_linear_loss_pct": round(float(b_lin), 3),
        "beam_electrical_loss_pct": round(float(b_el), 3),
        "diffuse_loss_pct": round(float(d_l), 3),
        "total_linear_loss_pct": round(float(t_lin), 3),
        "total_electrical_loss_pct": round(float(t_el), 3),
        "mismatch_amplification_ratio": round(float(t_el / t_lin) if t_lin > 1e-6 else 1.0, 3),
        "glob_inc_kwh_m2": round(float(gi), 2),
        "glob_eff_linear_kwh_m2": round(float(gl), 2),
        "glob_eff_electrical_kwh_m2": round(float(ge), 2),
    }

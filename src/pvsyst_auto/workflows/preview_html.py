"""Zero-server standalone single-file interactive 3D site/shadow & 8760h energy-flow HTML preview generator."""
from __future__ import annotations

import html
import json
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.native._csv_cache import get_cached_result_table
from pvsyst_auto.native.cli import result_units
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.results import IRRAD_UNIT_KIND, POWER_UNIT_KIND
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows._preview_analytics import _normalize_spot_dispatch_payload
from pvsyst_auto.workflows._preview_interact import hydrate_pvc_preview_scene, interact_inspector_html, interact_script_js, interact_toolbar_html, sanitize_table_meta


def _safe_json_for_script(obj: Any) -> str:
    """Serialize strictly valid RFC 8259 JSON safe for inline <script> embedding."""
    raw = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _extract_8760_telemetry(
    csv_paths: Path | list[Path],
    csv_weights: list[float] | None = None,
) -> dict[str, Any]:
    """Extract compact 365/366x24 heatmap grids, loss waterfall totals, and 4-season typical-day curves."""
    paths = [csv_paths] if isinstance(csv_paths, Path) else [Path(p) for p in csv_paths]
    if not paths:
        return {"available": False, "metrics": []}
    weights = [1.0] * len(paths) if csv_weights is None else [float(w) for w in csv_weights]
    if len(weights) != len(paths):
        raise ValueError("csv_weights length must match csv_paths")

    tables = []
    units_list = []
    for p in paths:
        tbl = get_cached_result_table(p, strict=False)
        if tbl is None or tbl.n_rows == 0:
            raise ValueError(f"Simulation CSV unreadable or contains no rows: {p.name}")
        tables.append(tbl)
        units_list.append(result_units(p))

    n = tables[0].n_rows
    if any(t.n_rows != n for t in tables):
        raise ValueError("Weighted multi-CSV telemetry requires identical row counts across CSVs")

    step_sec = tables[0].regular_step_sec if tables[0].regular_step_sec is not None else 3600
    dt_h = max(1e-6, step_sec / 3600.0)
    metrics_wanted = ("E_Grid", "GlobInc", "EArray", "IL_Pmax", "E_User", "EBatCh", "EBatDis")

    avail = [m for m in metrics_wanted if any(m in t.col_index for t in tables)]
    if not avail:
        return {"available": False, "metrics": []}

    def _scale_for(metric: str, unit_raw: str) -> float:
        if metric == "GlobInc":
            info = IRRAD_UNIT_KIND.get(unit_raw)
            if info is not None:
                # IRRAD_UNIT_KIND converts to kWh/m2; convert to mean W/m2 over dt_h
                k_factor, is_power = info
                return (k_factor * 1000.0) if is_power else (k_factor * 1000.0 / dt_h)
            u = unit_raw.strip().lower()
            if u == "wh/m2":
                return 1.0 / dt_h
            if u == "kwh/m2":
                return 1000.0 / dt_h
            return 1.0
        p_info = POWER_UNIT_KIND.get(unit_raw)
        if p_info is not None:
            p_scale, is_power = p_info
            return p_scale if is_power else (p_scale / dt_h)
        u = unit_raw.strip().lower()
        if u in ("mw", "mwh"):
            return 1000.0 if u == "mw" else 1000.0 / dt_h
        if u in ("w", "wh"):
            return 0.001 if u == "w" else 0.001 / dt_h
        if u == "kwh":
            return 1.0 / dt_h
        return 1.0

    # Check if timestamps include leap day (day 366)
    stamps = list(tables[0].iter_timestamps())
    n_days = 366 if any(ts.timetuple().tm_yday >= 366 for ts in stamps) else 365

    grids: dict[str, list[list[float]]] = {m: [[0.0] * 24 for _ in range(n_days)] for m in avail}
    m_counts: dict[str, list[list[int]]] = {m: [[0] * 24 for _ in range(n_days)] for m in avail}
    totals_kwh: dict[str, float] = {m: 0.0 for m in avail}
    season_sums: dict[int, dict[str, list[float]]] = {s: {m: [0.0] * 24 for m in avail} for s in range(4)}
    season_cnts: dict[int, dict[str, list[int]]] = {s: {m: [0] * 24 for m in avail} for s in range(4)}

    per_src: list[tuple[float, dict[str, Any], dict[str, float]]] = []
    for tbl, umap, w in zip(tables, units_list, weights):
        arrs = {m: tbl.column(m) for m in avail if m in tbl.col_index}
        scs = {m: _scale_for(m, umap.get(m) or "") for m in arrs}
        per_src.append((w, arrs, scs))

    w_sum_irrad = sum(w for w, arrs, _ in per_src if "GlobInc" in arrs) or 1.0

    for i, ts in enumerate(stamps):
        doy = min(n_days - 1, max(0, ts.timetuple().tm_yday - 1))
        hr = ts.hour
        m_num = ts.month
        season = 0 if m_num in (3, 4, 5) else (1 if m_num in (6, 7, 8) else (2 if m_num in (9, 10, 11) else 3))
        for m in avail:
            acc = 0.0
            got_any = False
            for w, arrs, scs in per_src:
                arr = arrs.get(m)
                if arr is None:
                    continue
                v = arr[i]
                if math.isfinite(v):
                    acc += (v * scs[m] * w) / (w_sum_irrad if m == "GlobInc" else 1.0)
                    got_any = True
            if got_any:
                grids[m][doy][hr] += acc
                m_counts[m][doy][hr] += 1
                season_sums[season][m][hr] += acc
                season_cnts[season][m][hr] += 1
                totals_kwh[m] += (acc * dt_h * 0.001) if m == "GlobInc" else (acc * dt_h)

    for m in avail:
        g_m = grids[m]
        c_m = m_counts[m]
        for doy in range(n_days):
            for hr in range(24):
                c = c_m[doy][hr]
                g_m[doy][hr] = round(g_m[doy][hr] / c, 2) if c > 0 else None

    season_names = ["Spring", "Summer", "Autumn", "Winter"]
    seasons_out: dict[str, dict[str, list[float]]] = {}
    for s_idx, s_name in enumerate(season_names):
        seasons_out[s_name] = {}
        for m in avail:
            seasons_out[s_name][m] = [
                round(season_sums[s_idx][m][hr] / season_cnts[s_idx][m][hr], 2)
                if season_cnts[s_idx][m][hr] > 0 else 0.0
                for hr in range(24)
            ]

    waterfall: list[dict[str, Any]] = []
    if "EArray" in totals_kwh:
        waterfall.append({"label": "EArray (DC)", "kwh": round(totals_kwh["EArray"], 1), "color": "#2563eb"})
    if "IL_Pmax" in totals_kwh and totals_kwh["IL_Pmax"] > 0.1:
        waterfall.append({"label": "IL_Pmax (Clip)", "kwh": round(-totals_kwh["IL_Pmax"], 1), "color": "#dc2626"})
    if "E_Grid" in totals_kwh:
        waterfall.append({"label": "E_Grid (AC)", "kwh": round(totals_kwh["E_Grid"], 1), "color": "#059669"})
    if "EBatCh" in totals_kwh and totals_kwh["EBatCh"] > 0.1:
        waterfall.append({"label": "EBatCh", "kwh": round(totals_kwh["EBatCh"], 1), "color": "#d97706"})
    if "EBatDis" in totals_kwh and totals_kwh["EBatDis"] > 0.1:
        waterfall.append({"label": "EBatDis", "kwh": round(totals_kwh["EBatDis"], 1), "color": "#7c3aed"})

    return {
        "available": True,
        "csv_name": ", ".join(p.name for p in paths),
        "rows": n,
        "days": n_days,
        "step_minutes": round(dt_h * 60.0, 2),
        "metrics": avail,
        "grids": grids,
        "totals": {k: round(v, 1) for k, v in totals_kwh.items()},
        "seasons": seasons_out,
        "waterfall": waterfall,
    }


def _finite_opt(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return round(f, 2) if math.isfinite(f) else None


def _normalize_3d_scene_payload(scene: dict[str, Any] | None, *, workspace: Path | None = None) -> dict[str, Any]:
    """Normalize site polygon, exclusions, DEM TIN mesh, PV tables/roofs, and obstacles for standalone JS 3D view."""
    sc = dict(scene or {})
    site_poly = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in (sc.get("site_polygon") or ())]
    exclusions: list[list[list[float]]] = []
    for item in (sc.get("exclusion_zones") or ()):
        poly = item.get("polygon") if isinstance(item, dict) else item
        if isinstance(poly, (list, tuple)) and len(poly) >= 3:
            exclusions.append([[round(float(p[0]), 3), round(float(p[1]), 3)] for p in poly])

    terrain_verts: list[list[float]] = []
    terrain_tris: list[list[int]] = []
    terrain_slopes: list[float] = []
    elev_range = [0.0, 0.0]

    raw_terrain = sc.get("terrain")
    raw_tm = sc.get("terrain_mesh")
    mesh_verts: list[tuple[float, float, float]] = []
    mesh_tris: list[tuple[int, int, int]] = []
    if isinstance(raw_tm, dict) and raw_tm.get("vertices") and raw_tm.get("triangles"):
        mesh_verts = [(float(v[0]), float(v[1]), float(v[2])) for v in raw_tm["vertices"]]
        mesh_tris = [(int(t[0]), int(t[1]), int(t[2])) for t in raw_tm["triangles"]]
    elif raw_tm is not None and hasattr(raw_tm, "vertices") and hasattr(raw_tm, "triangles"):
        mesh_verts = list(raw_tm.vertices)
        mesh_tris = list(raw_tm.triangles)
    elif isinstance(raw_terrain, dict):
        mesh = build_terrain_mesh(raw_terrain, workspace=workspace)
        mesh_verts, mesh_tris = list(mesh.vertices), list(mesh.triangles)
    elif isinstance(sc.get("terrain_points"), list) and len(sc["terrain_points"]) >= 3:
        mesh = build_terrain_mesh({"points": sc["terrain_points"]}, workspace=workspace)
        mesh_verts, mesh_tris = list(mesh.vertices), list(mesh.triangles)

    if mesh_verts and mesh_tris:
        terrain_verts = [[round(v[0], 2), round(v[1], 2), round(v[2], 2)] for v in mesh_verts]
        terrain_tris = [[int(a), int(b), int(c)] for a, b, c in mesh_tris]
        zs = [v[2] for v in mesh_verts]
        elev_range = [round(min(zs), 2), round(max(zs), 2)]
        for a, b, c in mesh_tris:
            va, vb, vc = mesh_verts[a], mesh_verts[b], mesh_verts[c]
            ux, uy, uz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
            vx, vy, vz = vc[0] - va[0], vc[1] - va[1], vc[2] - va[2]
            nx = uy * vz - uz * vy
            ny = uz * vx - ux * vz
            nz = ux * vy - uy * vx
            norm = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            cos_s = min(1.0, max(0.0, abs(nz) / norm))
            terrain_slopes.append(round(math.degrees(math.acos(cos_s)), 2))

    from pvsyst_auto.workflows.report_layout import _table_corners_3d

    tables: list[dict[str, Any]] = []
    shd_list = sc.get("table_shading_pct") if isinstance(sc.get("table_shading_pct"), list) else None
    grp_list = sc.get("table_mppt_group") if isinstance(sc.get("table_mppt_group"), list) else None
    grd_list = sc.get("table_grading_m") if isinstance(sc.get("table_grading_m"), list) else None
    for t_idx, tbl in enumerate(sc.get("tables") or ()):
        if not isinstance(tbl, dict):
            continue
        is_native = any(k in tbl for k in ("origin_m", "long_shed_m", "larg_shed_m", "footprint", "polygon", "kind", "axis_azimuth_deg"))
        if is_native:
            corners_3d = _table_corners_3d(tbl, t_idx)
        else:
            tx, ty, tz = float(tbl.get("x", tbl.get("x_m", 0.0))), float(tbl.get("y", tbl.get("y_m", 0.0))), float(tbl.get("z", tbl.get("z_m", 0.8)))
            tw, td = float(tbl.get("width_m", tbl.get("length_m", tbl.get("w", 10.0)))), float(tbl.get("depth_m", tbl.get("chord_m", tbl.get("d", 3.5))))
            corners_3d = _table_corners_3d({
                "origin_m": [tx + 0.5 * tw, ty, tz], "long_shed_m": tw, "larg_shed_m": td,
                "tilt_deg": float(tbl.get("tilt_deg", tbl.get("tilt", 20.0))), "azimuth_deg": float(tbl.get("azimuth_deg", tbl.get("azimuth", 0.0))),
            }, t_idx)
        entry_t: dict[str, Any] = {"corners": [[round(c[0], 3), round(c[1], 3), round(c[2], 3)] for c in corners_3d]}
        if "axis_azimuth_deg" in tbl or "axis_tilt_deg" in tbl:
            entry_t["tracker"] = True
        sv = tbl.get("shade", shd_list[t_idx] if (shd_list and t_idx < len(shd_list)) else None)
        if isinstance(sv, (int, float)) and not isinstance(sv, bool) and math.isfinite(float(sv)):
            entry_t["shade"] = round(float(sv), 3)
        gv = tbl.get("mppt_group", tbl.get("group", grp_list[t_idx] if (grp_list and t_idx < len(grp_list)) else None))
        if isinstance(gv, int) and not isinstance(gv, bool) and gv >= 0:
            entry_t["group"] = int(gv)
        grv = tbl.get("grading_m", grd_list[t_idx] if (grd_list and t_idx < len(grd_list)) else None)
        if isinstance(grv, (int, float)) and not isinstance(grv, bool) and math.isfinite(float(grv)):
            entry_t["grading_m"] = round(float(grv), 3)
        entry_t.update(sanitize_table_meta(tbl))
        tables.append(entry_t)

    obstacles: list[dict[str, Any]] = []
    for obs in (sc.get("obstacles") or ()):
        if not isinstance(obs, dict):
            continue
        obstacles.append({
            "kind": str(obs.get("kind") or obs.get("type") or "box"),
            "x": round(float(obs.get("x", obs.get("x_m", obs.get("center_x", 0.0)))), 2),
            "y": round(float(obs.get("y", obs.get("y_m", obs.get("center_y", 0.0)))), 2),
            "z": round(float(obs.get("z", obs.get("z_m", 0.0))), 2),
            "w": round(float(obs.get("width_m", obs.get("width", obs.get("dx", obs.get("radius_m", 3.0) * 2.0)))), 2),
            "d": round(float(obs.get("depth_m", obs.get("depth", obs.get("dy", obs.get("radius_m", 3.0) * 2.0)))), 2),
            "h": round(float(obs.get("height_m", obs.get("height", obs.get("dz", 5.0)))), 2),
        })

    from pvsyst_auto.scene._scene_prep_rust import pack_webgl_instances_if_rust
    webgl_packed = pack_webgl_instances_if_rust(tables, terrain_verts, terrain_tris)
    lat_raw = sc.get("latitude_deg")
    lat = float(lat_raw) if (isinstance(lat_raw, (int, float)) and not isinstance(lat_raw, bool) and math.isfinite(float(lat_raw))) else 35.0
    return {
        "site_polygon": site_poly, "exclusion_zones": exclusions,
        "terrain_verts": terrain_verts, "terrain_tris": terrain_tris, "terrain_slopes": terrain_slopes, "elev_range": elev_range,
        "tables": tables, "obstacles": obstacles, "latitude_deg": round(lat, 4), "webgl_packed": webgl_packed,
        "installed_dc_kw": _finite_opt(sc.get("installed_dc_kw")), "area_m2": _finite_opt(sc.get("area_m2")),
        "max_slope_deg": round(max(terrain_slopes), 2) if terrain_slopes else 0.0,
        "has_shading_data": any("shade" in t for t in tables), "has_mppt_groups": any("group" in t for t in tables),
        "has_grading_data": any("grading_m" in t for t in tables),
        "shade_mppt_summary": sc.get("shade_mppt_summary") if isinstance(sc.get("shade_mppt_summary"), dict) else None,
        "mv_routes": sc.get("mv_routes") if isinstance(sc.get("mv_routes"), list) else [],
        "mv_transformers": sc.get("mv_transformers") if isinstance(sc.get("mv_transformers"), list) else [],
        "civil_roads": sc.get("civil_roads") if isinstance(sc.get("civil_roads"), list) else [],
        "civil_fence": sc.get("civil_fence") if isinstance(sc.get("civil_fence"), list) else [],
    }


def resolve_report_preview_path(
    *,
    interactive_3d_name: str | None,
    workspace: Path | None,
    report_path: Path,
    excel_path: Path | None,
    overwrite: bool,
) -> Path | None:
    """Preflight companion 3D preview filename, path collisions, and overwrite policy before writing any files."""
    if interactive_3d_name is None:
        return None
    if not isinstance(interactive_3d_name, str) or not interactive_3d_name.strip():
        raise ValueError("interactive_3d_name must be a non-empty .html filename")
    safe_p = safe_filename(interactive_3d_name, ".html")
    prev_path = workspace_file(workspace, "Results", safe_p, ".html") if workspace is not None else Path(interactive_3d_name)
    r_res = report_path.resolve(strict=False)
    p_res = prev_path.resolve(strict=False)
    if p_res == r_res or str(p_res).casefold() == str(r_res).casefold():
        raise ValueError("interactive_3d_name must not collide with output_name")
    if excel_path is not None:
        e_res = excel_path.resolve(strict=False)
        if p_res == e_res or str(p_res).casefold() == str(e_res).casefold():
            raise ValueError("interactive_3d_name must not collide with excel_output_name")
    if prev_path.exists() and not overwrite:
        raise FileExistsError(f"Interactive 3D preview already exists: {prev_path.name}; choose a new name or set overwrite=true")
    return prev_path


def generate_interactive_preview_html(
    *,
    output_path: Path | None = None,
    workspace: Path | None = None,
    output_name: str | None = None,
    title: str = "PVsyst 3D Site & 8760h Energy Preview",
    scene: dict[str, Any] | None = None,
    csv_path: Path | list[Path] | None = None,
    csv_weights: list[float] | None = None,
    spot_dispatch: dict[str, Any] | None = None,
    overlays: dict[str, Any] | None = None,
    pareto_opt: dict[str, Any] | None = None,
    scada_diag: dict[str, Any] | None = None,
    tx_thermal: dict[str, Any] | None = None,
    language: str = "zh",
    gate_blocked: bool = False,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate a zero-server, 100% offline single-file HTML5 3D terrain/shadow & 8760h energy preview."""
    if output_path is None:
        if workspace is None or not output_name:
            raise ValueError("Specify either output_path or both workspace and output_name")
        output_path = workspace_file(workspace, "Results", safe_filename(output_name, ".html"), ".html")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Preview HTML already exists (set overwrite=True): {output_path.name}")

    scene_data = _normalize_3d_scene_payload(scene, workspace=workspace)
    valid_csvs: list[Path] = []
    if isinstance(csv_path, Path):
        if csv_path.is_file():
            valid_csvs = [csv_path]
    elif isinstance(csv_path, list):
        valid_csvs = [Path(p) for p in csv_path if Path(p).is_file()]
    telemetry = _extract_8760_telemetry(valid_csvs, csv_weights=csv_weights) if valid_csvs else {"available": False, "metrics": []}
    is_zh = language == "zh"

    from pvsyst_auto.workflows._preview_analytics import (
        ANALYTICS_RENDER_JS, analytics_overlay_controls_html, analytics_panes_html, analytics_tab_buttons_html,
        normalize_om_payload, normalize_pareto_payload, normalize_site_overlays, package_app_version,
    )
    spot_payload = _normalize_spot_dispatch_payload(spot_dispatch)
    ov_payload = normalize_site_overlays(overlays)
    par_payload = normalize_pareto_payload(pareto_opt, gate_blocked=bool(gate_blocked))
    om_payload = normalize_om_payload(scada_diag=scada_diag, tx_thermal=tx_thermal)
    payload_json = _safe_json_for_script({
        "scene": scene_data, "telemetry": telemetry, "spot": spot_payload,
        "overlays": ov_payload, "pareto": par_payload, "om": om_payload,
        "lang": language, "gate_blocked": bool(gate_blocked),
    })

    banner = (
        "<div class='gate-banner'>[DIAGNOSTIC ONLY] Verification Gate blocked — for engineering layout/diagnostic review only.</div>"
        if gate_blocked else ""
    )
    from pvsyst_auto.workflows._preview_webgl import MCP_APP_BRIDGE_JS, WEBGL2_RENDERER_JS as webgl2_js
    mcp_bridge_js = (
        MCP_APP_BRIDGE_JS.replace("__PVSYST_APP_VERSION__", json.dumps(package_app_version()))
        .replace("__PVSYST_SELF_NAME__", json.dumps(output_path.name))
    )
    t_3d, t_8760 = ("3D 地形、阵列与实时日照阴影", "8760h 全年发电与储能热力图") if is_zh else ("3D Site, Terrain & Solar Shadows", "8760h Generation & BESS Heatmap")
    t_spot, t_hour = ("现货电价与储能调度", "太阳时") if is_zh else ("Spot Price & BESS Dispatch", "Solar Hour")
    t_color, t_reset, t_top = ("地形着色", "重置视角", "顶视") if is_zh else ("Terrain Color", "Reset View", "Top")

    html_doc = f"""<!DOCTYPE html>
<html lang="{html.escape(language)}"><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{html.escape(title)}</title>
<style>
  :root {{ --bg:#0f172a; --panel:#1e293b; --card:#111827; --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#10b981; --warn:#f59e0b; }}
  * {{ box-sizing:border-box; }} body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); }}
  header {{ display:flex; justify-content:space-between; align-items:center; padding:14px 22px; background:linear-gradient(135deg,#0f172a,#1e3a8a); border-bottom:1px solid #334155; flex-wrap:wrap; gap:10px; }}
  header h1 {{ margin:0; font-size:18px; }} .tabs {{ display:flex; gap:8px; }}
  .tab-btn {{ background:#1e293b; color:#cbd5e1; border:1px solid #334155; padding:7px 14px; border-radius:8px; cursor:pointer; font-size:13px; font-weight:600; }}
  .tab-btn.active {{ background:var(--accent); color:#0f172a; border-color:var(--accent); }}
  .gate-banner {{ background:#7f1d1d; color:#fecaca; padding:8px 22px; font-size:13px; font-weight:700; border-bottom:1px solid #dc2626; }}
  .pane {{ display:none; padding:16px 22px; }} .pane.active {{ display:block; }}
  .toolbar {{ display:flex; flex-wrap:wrap; gap:14px; align-items:center; background:var(--panel); padding:10px 14px; border-radius:10px; margin-bottom:12px; font-size:13px; }}
  .toolbar label {{ display:flex; align-items:center; gap:6px; color:#e2e8f0; }}
  .toolbar button, .toolbar select {{ background:#0f172a; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:4px 10px; cursor:pointer; }}
  .canvas-box {{ position:relative; background:var(--card); border:1px solid #334155; border-radius:12px; overflow:hidden; }}
  #view3d {{ width:100%; height:620px; display:block; cursor:grab; }} #view3d:active {{ cursor:grabbing; }}
  .hud {{ position:absolute; top:12px; left:12px; background:rgba(15,23,42,.82); border:1px solid #334155; border-radius:8px; padding:8px 12px; font-size:12px; line-height:1.6; pointer-events:none; white-space:pre-line; }}
  .grid-2 {{ display:grid; grid-template-columns:1.5fr 1fr; gap:16px; margin-top:14px; }} @media(max-width:900px){{ .grid-2 {{ grid-template-columns:1fr; }} }}
  .card {{ background:var(--panel); border:1px solid #334155; border-radius:12px; padding:14px; }}
  .card h3 {{ margin:0 0 10px 0; font-size:14px; color:var(--accent); }}
  #heatCanvas, #seasonCanvas, #wfCanvas {{ width:100%; display:block; background:#0f172a; border-radius:8px; }}
  .tip {{ margin-top:8px; font-size:12px; color:var(--muted); min-height:18px; }}
</style></head><body>
<header>
  <h1>{html.escape(title)}</h1>
  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('tab3d', this)">{html.escape(t_3d)}</button>
    <button class="tab-btn" id="btn8760" onclick="switchTab('tab8760', this)">{html.escape(t_8760)}</button>
    <button class="tab-btn" id="btnSpot" onclick="switchTab('tabSpot', this)">{html.escape(t_spot)}</button>
    {analytics_tab_buttons_html(is_zh)}
  </div>
</header>{banner}
<section id="tab3d" class="pane active">
  <div class="toolbar">
    <label>{html.escape("日期" if is_zh else "Day")}: <input id="slDay" type="range" min="1" max="365" value="172" oninput="render3D()"/><span id="lblDay">Jun 21</span></label>
    <label>{html.escape(t_hour)}: <input id="slHour" type="range" min="5" max="19" step="0.5" value="10" oninput="render3D()"/><span id="lblHour">10.0</span></label>
    <label>{html.escape(t_color)}: <select id="selColor" onchange="render3D()"><option value="elev">Elevation (m)</option><option value="slope">Slope (deg)</option></select></label>
    <label>{html.escape("阵列着色" if is_zh else "Array Color")}: <select id="selTableColor" onchange="render3D()"><option value="array">Array</option><option value="shadow_heatmap">Shadow Heatmap (%)</option><option value="mppt_cluster">MPPT Cluster</option><option value="grading_cutfill">Cut/Fill Grading (m)</option></select></label>
    <label><input id="chkShadows" type="checkbox" checked onchange="render3D()"/> Shadows</label>
    <label><input id="chkTin" type="checkbox" checked onchange="render3D()"/> DEM TIN</label>
    {analytics_overlay_controls_html(is_zh)}{interact_toolbar_html(is_zh)}
    <label>Engine: <select id="selEngine" onchange="render3D()"><option value="auto">Auto (WebGL2)</option><option value="webgl2">WebGL2 GPU</option><option value="canvas2d">Canvas 2D</option></select></label>
    <button onclick="resetCam(false)">{html.escape(t_reset)}</button>
    <button onclick="resetCam(true)">{html.escape(t_top)}</button>
  </div>
  <div class="canvas-box"><canvas id="view3d" width="1200" height="620"></canvas><canvas id="view3dGl" width="1200" height="620" style="width:100%;height:620px;display:none;cursor:grab"></canvas><canvas id="view3dOverlay" width="1200" height="620" style="position:absolute;inset:0;width:100%;height:620px;pointer-events:none"></canvas><div class="hud" id="hud3d"></div>{interact_inspector_html(is_zh)}</div>
</section>
<section id="tab8760" class="pane">
  <div class="toolbar">
    <label>Metric: <select id="selMetric" onchange="render8760()"></select></label>
    <span id="lblTotals" style="color:#94a3b8"></span>
  </div>
  <div class="card"><h3>Annual Hourly Heatmap</h3><canvas id="heatCanvas" width="1100" height="280"></canvas><div class="tip" id="heatTip">Hover cells to inspect hourly kW / W/m2.</div></div>
  <div class="grid-2">
    <div class="card"><h3>4-Season Typical Day Profile (24h)</h3><canvas id="seasonCanvas" width="660" height="270"></canvas></div>
    <div class="card"><h3>Annual Energy Balance &amp; Losses</h3><canvas id="wfCanvas" width="440" height="270"></canvas></div>
  </div>
</section>
<section id="tabSpot" class="pane">
  <div class="toolbar">
    <label><span id="lblSpotDayRange">Day (1-365)</span>: <input id="slSpotDay" type="range" min="1" max="365" value="1" oninput="renderSpot()"/><span id="lblSpotDay">1</span></label>
    <span id="lblSpotInfo" style="color:#94a3b8"></span>
  </div>
  <div class="card"><h3>Hourly Spot Price, Signed BESS Power (kW) &amp; SOC (%)</h3><canvas id="spotCanvas" width="1100" height="360" style="width:100%;display:block;background:#0f172a;border-radius:8px"></canvas><div class="tip" id="spotTip">Coral bars mark negative spot prices; green=discharge, blue=charge, yellow=SOC%.</div></div>
</section>{analytics_panes_html(is_zh)}
<script>
const DATA = {payload_json};
function switchTab(id, btn) {{
  document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById(id).classList.add('active'); btn.classList.add('active');
  if (id === 'tab8760') render8760(); else if (id === 'tabSpot') renderSpot(); else if (id === 'tabPareto') renderPareto(); else if (id === 'tabOm') renderOm(); else render3D();
}}
// --- 3D Orbit Camera & Solar Shadow Engine (pure offline Canvas 2D, textContent-only HUD) ---
const sc = DATA.scene;
let cam = {{ yaw: -0.65, pitch: 0.62, zoom: 1.0, panX: 0, panY: 0 }};
let cx = 0, cy = 0, cz = 0, span = 100;
function tableCorners(t) {{
  return t.corners || [];
}}
(function initBounds() {{
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, minZ = 0, maxZ = 0, hasXY = false;
  function addXY(x, y, z) {{
    if (typeof x === 'number' && Number.isFinite(x) && typeof y === 'number' && Number.isFinite(y)) {{
      if (x < minX) minX = x; if (x > maxX) maxX = x; if (y < minY) minY = y; if (y > maxY) maxY = y; hasXY = true;
    }}
    if (typeof z === 'number' && Number.isFinite(z)) {{ if (z < minZ) minZ = z; if (z > maxZ) maxZ = z; }}
  }}
  (sc.site_polygon || []).forEach(p => addXY(p[0], p[1]));
  (sc.terrain_verts || []).forEach(v => addXY(v[0], v[1], v[2]));
  (sc.tables || []).forEach(t => tableCorners(t).forEach(p => addXY(p[0], p[1], p[2])));
  (sc.obstacles || []).forEach(o => {{ addXY(o.x - o.w/2, o.y - o.d/2, o.z); addXY(o.x + o.w/2, o.y + o.d/2, o.z + o.h); }});
  const ov0 = DATA.overlays;
  if (ov0) {{
    const addLn = ln => ln.forEach(p => addXY(p[0], p[1], p.length >= 3 ? p[2] : null));
    (ov0.drainage || []).forEach(addLn); (ov0.roads || []).forEach(addLn); (ov0.fence || []).forEach(p => addXY(p[0], p[1], p.length >= 3 ? p[2] : null));
    (ov0.flood_markers || []).forEach(m => addXY(m.x, m.y, m.z));
    (ov0.clashes || []).forEach(m => addXY(m.x, m.y, m.z));
    (ov0.wind_zones || []).forEach(m => addXY(m.x, m.y, m.elev));
  }}
  if (hasXY) {{
    cx = (minX + maxX) / 2; cy = (minY + maxY) / 2; cz = (minZ + maxZ) / 2;
    span = Math.max(20, maxX - minX, maxY - minY);
  }}
}})();
function resetCam(top) {{ cam = top ? {{ yaw:0, pitch:1.52, zoom:1.05, panX:0, panY:0 }} : {{ yaw:-0.65, pitch:0.62, zoom:1.0, panX:0, panY:0 }}; render3D(); }}
const cv3 = document.getElementById('view3d'), ctx3 = cv3.getContext('2d'), cv3Gl = document.getElementById('view3dGl');
{webgl2_js}
const glRenderer = (typeof createWebGL2Renderer === 'function' && cv3Gl) ? createWebGL2Renderer(cv3Gl, sc, {{ cx, cy, cz, span }}) : null;
let dragMode = null, lx = 0, ly = 0;
[cv3, cv3Gl].filter(Boolean).forEach(el => {{
  el.addEventListener('contextmenu', e => e.preventDefault());
  el.addEventListener('mousedown', e => {{ dragMode = (e.button === 2 || e.shiftKey) ? 'pan' : 'orbit'; lx = e.clientX; ly = e.clientY; }});
  el.addEventListener('wheel', e => {{ e.preventDefault(); cam.zoom = Math.max(0.25, Math.min(8.0, cam.zoom * (e.deltaY > 0 ? 0.9 : 1.11))); render3D(); }}, {{ passive:false }});
}});
window.addEventListener('mouseup', () => dragMode = null);
window.addEventListener('mousemove', e => {{
  if (!dragMode) return;
  const dx = e.clientX - lx, dy = e.clientY - ly; lx = e.clientX; ly = e.clientY;
  if (dragMode === 'orbit') {{ cam.yaw += dx * 0.008; cam.pitch = Math.max(0.08, Math.min(1.55, cam.pitch + dy * 0.008)); }}
  else {{ cam.panX += dx; cam.panY += dy; }}
  render3D();
}});

function doyToLabel(doy) {{
  const d = new Date(Date.UTC(2025, 0, Math.max(1, Math.min(365, doy))));
  return `${{['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getUTCMonth()]}} ${{d.getUTCDate()}}`;
}}
function solarVec(doy, hour, latDeg) {{
  const decl = 23.44 * Math.PI / 180 * Math.sin(2 * Math.PI * (284 + doy) / 365);
  const lat = latDeg * Math.PI / 180, ha = (hour - 12) * 15 * Math.PI / 180;
  const sinAlt = Math.sin(lat) * Math.sin(decl) + Math.cos(lat) * Math.cos(decl) * Math.cos(ha);
  const alt = Math.asin(Math.max(-1, Math.min(1, sinAlt)));
  const cosAz = (Math.sin(decl) - Math.sin(lat) * sinAlt) / Math.max(1e-6, Math.cos(lat) * Math.cos(alt));
  let az = Math.acos(Math.max(-1, Math.min(1, cosAz)));
  if (hour > 12) az = 2 * Math.PI - az;
  // PVsyst native horizontal frame: +X = West (-East), +Y = South (-North), +Z = Up
  return {{ alt, az, sx: -Math.cos(alt) * Math.sin(az), sy: -Math.cos(alt) * Math.cos(az), sz: Math.sin(alt) }};
}}
function tableFill2D(t, mode) {{
  if (mode === 'grading_cutfill' && typeof t.grading_m === 'number') return t.grading_m > 0.02 ? '#dc2626' : (t.grading_m < -0.02 ? '#2563eb' : '#64748b');
  if (mode === 'mppt_cluster' && typeof t.group === 'number') return ['#0ea5e9','#10b981','#f59e0b','#ef4444','#a855f7','#ec4899','#14b8a6','#f97316','#84cc16','#6366f1','#eab308','#06b6d4'][t.group % 12];
  if (mode === 'shadow_heatmap' && typeof t.shade === 'number') return ramp(Math.min(1, t.shade / 35.0));
  return '#1d4ed8';
}}
function project(p) {{
  const x = p[0] - cx, y = p[1] - cy, z = p[2] - cz;
  const cyw = Math.cos(cam.yaw), syw = Math.sin(cam.yaw), cp = Math.cos(cam.pitch), sp = Math.sin(cam.pitch);
  const rx = x * cyw - y * syw, ry0 = x * syw + y * cyw;
  const ry = ry0 * cp + z * sp, rz = -ry0 * sp + z * cp;
  const scf = (Math.min(cv3.width, cv3.height) * 0.72 * cam.zoom) / span;
  return [cv3.width / 2 + cam.panX + rx * scf, cv3.height / 2 + cam.panY - rz * scf, ry];
}}
function ramp(t) {{
  const c = Math.max(0, Math.min(1, t));
  const r = Math.round(30 + 215 * c), g = Math.round(110 + 110 * (1 - Math.abs(c - 0.5) * 2)), b = Math.round(190 * (1 - c));
  return `rgb(${{r}},${{g}},${{b}})`;
}}
function drawPoly(pts3, fill, stroke, lw=1) {{
  const ps = pts3.map(project);
  ctx3.beginPath(); ps.forEach((p, i) => i ? ctx3.lineTo(p[0], p[1]) : ctx3.moveTo(p[0], p[1])); ctx3.closePath();
  if (fill) {{ ctx3.fillStyle = fill; ctx3.fill(); }}
  if (stroke) {{ ctx3.strokeStyle = stroke; ctx3.lineWidth = lw; ctx3.stroke(); }}
}}
if (sc.has_shading_data && document.getElementById('selTableColor')) document.getElementById('selTableColor').value = 'shadow_heatmap';
function render3D() {{
  const doy = +document.getElementById('slDay').value, h = +document.getElementById('slHour').value;
  document.getElementById('lblDay').textContent = doyToLabel(doy); document.getElementById('lblHour').textContent = h.toFixed(1);
  const latDeg = sc.latitude_deg ?? 35;
  const sun = solarVec(doy, h, latDeg), colMode = document.getElementById('selColor').value;
  const tblColorMode = (document.getElementById('selTableColor') || {{ value: 'array' }}).value;
  const showShd = document.getElementById('chkShadows').checked && sun.sz > 0.04, showTin = document.getElementById('chkTin').checked;
  const areaTxt = sc.area_m2 !== null && sc.area_m2 !== undefined ? `${{sc.area_m2}} m2` : '-', shdNote = sc.terrain_tris.length ? ' (flat-ground shadow proj.)' : '';
  const shdSum = sc.shade_mppt_summary ? `\nBVH Shading: ${{sc.shade_mppt_summary.overall_beam_loss_pct}}% avg | MPPT groups: ${{sc.shade_mppt_summary.group_count}} (var -${{sc.shade_mppt_summary.variance_reduction_pct}}%)` : '';
  const engReq = (document.getElementById('selEngine') || {{ value: 'auto' }}).value;
  if (glRenderer && engReq !== 'canvas2d') {{
    cv3.style.display = 'none'; cv3Gl.style.display = 'block';
    const dtMs = glRenderer.render(cam, sun, {{ showTin, showShadows: showShd, colMode, tblColorMode }});
    const fps = Math.min(240, Math.round(1000 / Math.max(0.5, dtMs)));
    document.getElementById('hud3d').textContent = `Renderer: WebGL2 GPU (${{dtMs.toFixed(1)}} ms · ~${{fps}} fps) | Site: ${{areaTxt}} | Tables: ${{sc.tables.length}} | Exclusions: ${{sc.exclusion_zones.length}}\nDEM: ${{sc.terrain_tris.length}} tris (${{sc.elev_range[0]}}-${{sc.elev_range[1]}} m, max slope ${{sc.max_slope_deg}} deg)\nSun (${{doyToLabel(doy)}} ${{h.toFixed(1)}}h): Alt ${{(sun.alt*180/Math.PI).toFixed(1)}} deg / Az ${{(sun.az*180/Math.PI).toFixed(1)}} deg (Lat ${{latDeg}} deg)${{shdNote}}${{shdSum}}`;
    if (typeof renderSiteOverlays === 'function') renderSiteOverlays(); if (typeof renderTableInteractOverlay === 'function') renderTableInteractOverlay();
    return;
  }}
  if (cv3Gl) cv3Gl.style.display = 'none';
  cv3.style.display = 'block';
  const t2d0 = performance.now();
  ctx3.clearRect(0, 0, cv3.width, cv3.height);
  const faces = [];
  if (showTin && sc.terrain_tris.length) {{
    const z0 = sc.elev_range[0], dz = Math.max(0.1, sc.elev_range[1] - z0);
    sc.terrain_tris.forEach((tri, idx) => {{
      const pts = tri.map(vi => sc.terrain_verts[vi]);
      const zAvg = (pts[0][2] + pts[1][2] + pts[2][2]) / 3;
      const t = colMode === 'slope' ? (sc.terrain_slopes[idx] / 25.0) : ((zAvg - z0) / dz);
      faces.push({{ pts, depth: (project(pts[0])[2]+project(pts[1])[2]+project(pts[2])[2])/3 - 1000, fill: ramp(t), stroke: 'rgba(15,23,42,0.28)' }});
    }});
  }}
  const baseZ = sc.elev_range[0] || 0;
  function castShadow(pts) {{
    const k = Math.min(8.0, 1.0 / Math.max(0.08, sun.sz));
    return pts.map(p => {{ const dz = Math.max(0, p[2] - baseZ); return [p[0] - sun.sx * dz * k, p[1] - sun.sy * dz * k, baseZ + 0.02]; }});
  }}
  (sc.tables || []).forEach(t => {{
    const pts = tableCorners(t);
    if (showShd) faces.push({{ pts: castShadow(pts), depth: -500, fill: 'rgba(2,6,23,0.42)', stroke: null }});
    faces.push({{ pts, depth: pts.reduce((a,p)=>a+project(p)[2],0)/4, fill: tableFill2D(t, tblColorMode), stroke: '#93c5fd' }});
  }});
  (sc.obstacles || []).forEach(o => {{
    const x0 = o.x - o.w/2, x1 = o.x + o.w/2, y0 = o.y - o.d/2, y1 = o.y + o.d/2, z0 = o.z, z1 = o.z + o.h;
    const top = [[x0,y0,z1],[x1,y0,z1],[x1,y1,z1],[x0,y1,z1]];
    if (showShd) faces.push({{ pts: castShadow(top), depth: -490, fill: 'rgba(2,6,23,0.52)', stroke: null }});
    const sides = [top, [[x0,y0,z0],[x1,y0,z0],[x1,y0,z1],[x0,y0,z1]], [[x1,y0,z0],[x1,y1,z0],[x1,y1,z1],[x1,y0,z1]], [[x1,y1,z0],[x0,y1,z0],[x0,y1,z1],[x1,y1,z1]], [[x0,y1,z0],[x0,y0,z0],[x0,y0,z1],[x0,y1,z1]]];
    sides.forEach((s, si) => faces.push({{ pts: s, depth: s.reduce((a,p)=>a+project(p)[2],0)/4, fill: si ? '#64748b' : '#94a3b8', stroke: '#cbd5e1' }}));
  }});
  faces.sort((a, b) => a.depth - b.depth);
  faces.forEach(f => drawPoly(f.pts, f.fill, f.stroke, 0.8));
  if (sc.site_polygon.length >= 3) drawPoly(sc.site_polygon.map(p => [p[0], p[1], baseZ + 0.05]), null, '#22c55e', 2.2);
  (sc.exclusion_zones || []).forEach(ex => drawPoly(ex.map(p => [p[0], p[1], baseZ + 0.08]), 'rgba(239,68,68,0.28)', '#ef4444', 1.8));
  (sc.mv_routes || []).forEach(rt => {{ const pts = (rt.points || []).map(project); if (pts.length >= 2) {{ ctx3.beginPath(); pts.forEach((p, i) => i ? ctx3.lineTo(p[0], p[1]) : ctx3.moveTo(p[0], p[1])); ctx3.strokeStyle = '#f97316'; ctx3.lineWidth = 2.0; ctx3.stroke(); }} }});
  (sc.mv_transformers || []).forEach(tx => drawPoly([[tx.x-2,tx.y-1.5,tx.z||baseZ],[tx.x+2,tx.y-1.5,tx.z||baseZ],[tx.x+2,tx.y+1.5,tx.z||baseZ],[tx.x-2,tx.y+1.5,tx.z||baseZ]], 'rgba(250,204,21,0.5)', '#facc15', 1.6));
  const dt2d = performance.now() - t2d0;
  document.getElementById('hud3d').textContent = `Renderer: Canvas 2D (${{dt2d.toFixed(1)}} ms) | Site: ${{areaTxt}} | Tables: ${{sc.tables.length}} | Exclusions: ${{sc.exclusion_zones.length}}\nDEM: ${{sc.terrain_tris.length}} tris (${{sc.elev_range[0]}}-${{sc.elev_range[1]}} m, max slope ${{sc.max_slope_deg}} deg)\nSun: Alt ${{(sun.alt*180/Math.PI).toFixed(1)}} deg / Az ${{(sun.az*180/Math.PI).toFixed(1)}} deg (Lat ${{latDeg}} deg)${{shdNote}}`;
  if (typeof renderSiteOverlays === 'function') renderSiteOverlays(); if (typeof renderTableInteractOverlay === 'function') renderTableInteractOverlay();
}}
// --- 8760h Heatmap, Seasonal Typical Day & Loss Waterfall ---
const tel = DATA.telemetry;
if (!tel.available) {{ document.getElementById('btn8760').style.display = 'none'; }}
else {{
  const sel = document.getElementById('selMetric');
  tel.metrics.forEach(m => {{ const o = document.createElement('option'); o.value = m; o.textContent = m; sel.appendChild(o); }});
  document.getElementById('lblTotals').textContent = `CSV: ${{tel.csv_name}} (${{tel.rows}} rows, ${{tel.step_minutes}} min)`;
}}
function render8760() {{
  if (!tel.available) return;
  const m = document.getElementById('selMetric').value || tel.metrics[0];
  const grid = tel.grids[m]; const nDays = tel.days || grid.length; let vmax = 1e-6;
  grid.forEach(row => row.forEach(v => {{ if (v !== null && v > vmax) vmax = v; }}));
  const hc = document.getElementById('heatCanvas'), hctx = hc.getContext('2d');
  hctx.clearRect(0, 0, hc.width, hc.height);
  const padL = 42, padB = 24, cw = (hc.width - padL - 12) / nDays, ch = (hc.height - padB - 10) / 24;
  for (let d = 0; d < nDays; d++) for (let hr = 0; hr < 24; hr++) {{
    const val = grid[d][hr];
    hctx.fillStyle = (val === null || val === undefined) ? '#1e293b' : ramp(val / vmax);
    hctx.fillRect(padL + d * cw, 8 + (23 - hr) * ch, Math.ceil(cw), Math.ceil(ch));
  }}
  hctx.fillStyle = '#cbd5e1'; hctx.font = '11px sans-serif';
  [0, 6, 12, 18, 23].forEach(hr => hctx.fillText(hr + 'h', 6, 14 + (23 - hr) * ch));
  ['Jan','Mar','May','Jul','Sep','Nov'].forEach((mo, idx) => hctx.fillText(mo, padL + idx * 60 * cw, hc.height - 6));
  hc.onmousemove = e => {{
    const r = hc.getBoundingClientRect();
    const d = Math.floor(((e.clientX - r.left) * (hc.width / r.width) - padL) / cw);
    const hr = 23 - Math.floor(((e.clientY - r.top) * (hc.height / r.height) - 8) / ch);
    if (d >= 0 && d < nDays && hr >= 0 && hr < 24) {{
      const v = grid[d][hr];
      document.getElementById('heatTip').textContent = `Day ${{d + 1}}, Hour ${{hr}}:00 -> ${{m}} = ${{v === null || v === undefined ? 'missing' : v}}`;
    }}
  }};
  const scv = document.getElementById('seasonCanvas'), sctx = scv.getContext('2d');
  sctx.clearRect(0, 0, scv.width, scv.height);
  const sCols = {{ Spring:'#22c55e', Summer:'#f59e0b', Autumn:'#38bdf8', Winter:'#a855f7' }};
  let smax = 1e-6; Object.values(tel.seasons).forEach(o => (o[m] || []).forEach(v => {{ if (v > smax) smax = v; }}));
  Object.entries(tel.seasons).forEach(([sn, o], si) => {{
    const arr = o[m] || []; sctx.strokeStyle = sCols[sn]; sctx.lineWidth = 2.2; sctx.beginPath();
    arr.forEach((v, hr) => {{ const x = 44 + hr * ((scv.width - 60) / 23), y = scv.height - 28 - (v / smax) * (scv.height - 54); hr ? sctx.lineTo(x, y) : sctx.moveTo(x, y); }});
    sctx.stroke(); sctx.fillStyle = sCols[sn]; sctx.fillText(sn, 50 + si * 82, 16);
  }});
  const wcv = document.getElementById('wfCanvas'), wctx = wcv.getContext('2d');
  wctx.clearRect(0, 0, wcv.width, wcv.height);
  const wf = tel.waterfall || []; const wmax = Math.max(1, ...wf.map(x => Math.abs(x.kwh)));
  wf.forEach((item, idx) => {{
    const bw = Math.min(64, (wcv.width - 40) / Math.max(1, wf.length) - 12);
    const x = 24 + idx * (bw + 16), bh = (Math.abs(item.kwh) / wmax) * (wcv.height - 70);
    wctx.fillStyle = item.color; wctx.fillRect(x, wcv.height - 36 - bh, bw, bh);
    wctx.fillStyle = '#e2e8f0'; wctx.font = '11px sans-serif';
    wctx.fillText(item.label, x, wcv.height - 18); wctx.fillText((item.kwh/1000).toFixed(1) + ' MWh', x, wcv.height - 42 - bh);
  }});
}}
// --- Spot Price & BESS Dispatch Day Viewer ---
const spotD = DATA.spot;
if (!spotD) {{ document.getElementById('btnSpot').style.display = 'none'; }}
function renderSpot() {{
  if (!spotD) return;
  const spStep = Math.max(1, Math.round(24 / (spotD.dt_hours || 1)));
  const maxDay = Math.max(1, Math.ceil((spotD.exp_rates || []).length / spStep));
  const sl = document.getElementById('slSpotDay'); sl.max = String(maxDay);
  document.getElementById('lblSpotDayRange').textContent = `Day (1-${{maxDay}})`;
  const day = Math.min(maxDay, Math.max(1, parseInt(sl.value, 10) || 1));
  document.getElementById('lblSpotDay').textContent = String(day);
  const i0 = (day - 1) * spStep, i1 = Math.min((spotD.exp_rates || []).length, i0 + spStep);
  const exp = spotD.exp_rates.slice(i0, i1), pw = (spotD.bess_power_kw || []).slice(i0, i1), soc = (spotD.soc_pct || []).slice(i0, i1);
  const cv = document.getElementById('spotCanvas'), ctx = cv.getContext('2d');
  ctx.clearRect(0, 0, cv.width, cv.height);
  const W = cv.width, H = cv.height, pL = 56, pR = 54, pT = 26, pB = 34, pwW = W - pL - pR, pwH = H - pT - pB;
  const n = Math.max(1, exp.length), dx = pwW / n;
  const pMin = Math.min(0, ...exp), pMax = Math.max(0.05, ...exp), pRng = Math.max(1e-6, pMax - pMin);
  const kwMax = Math.max(1, ...pw.map(v => Math.abs(v)));
  const y0P = pT + pwH * (pMax / pRng), yMidKw = pT + pwH * 0.5;
  ctx.strokeStyle = '#334155'; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(pL, y0P); ctx.lineTo(W - pR, y0P); ctx.stroke();
  for (let i = 0; i < n; i++) {{
    const x = pL + i * dx;
    if (exp[i] < 0) {{ ctx.fillStyle = 'rgba(244,63,94,0.22)'; ctx.fillRect(x, pT, Math.ceil(dx), pwH); }}
    const bkw = pw[i] || 0;
    const bh = (Math.abs(bkw) / kwMax) * (pwH * 0.42);
    ctx.fillStyle = bkw >= 0 ? 'rgba(16,185,129,0.72)' : 'rgba(56,189,248,0.72)';
    ctx.fillRect(x + dx * 0.16, bkw >= 0 ? (yMidKw - bh) : yMidKw, Math.max(2, dx * 0.68), bh);
  }}
  ctx.strokeStyle = '#f8fafc'; ctx.lineWidth = 2.2; ctx.beginPath();
  exp.forEach((v, i) => {{ const x = pL + (i + 0.5) * dx, y = pT + ((pMax - v) / pRng) * pwH; i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); }});
  ctx.stroke();
  ctx.strokeStyle = '#facc15'; ctx.lineWidth = 2.0; ctx.beginPath();
  soc.forEach((v, i) => {{ const x = pL + (i + 0.5) * dx, y = pT + (1 - Math.min(100, Math.max(0, v)) / 100) * pwH; i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); }});
  ctx.stroke();
  ctx.fillStyle = '#cbd5e1'; ctx.font = '11px sans-serif';
  ctx.fillText(`Price [${{pMin.toFixed(2)}}..${{pMax.toFixed(2)}}]`, 6, 16);
  ctx.fillText('SOC %', W - 46, 16);
  document.getElementById('lblSpotInfo').textContent = `${{spotD.label || 'BESS'}} (${{spotD.strategy || 'spot'}}) | Max |P|=${{kwMax.toFixed(1)}} kW`;
}}
{ANALYTICS_RENDER_JS}
{interact_script_js(is_zh)}
render3D();
{mcp_bridge_js}
</script></body></html>"""

    return _commit_or_return_preview(
        html_doc=html_doc, output_path=output_path, scene_data=scene_data, telemetry=telemetry, write=True,
        has_site_overlays=bool(ov_payload), has_pareto_panel=bool(par_payload), has_om_panel=bool(om_payload),
    )


def _commit_or_return_preview(
    *, html_doc: str, output_path: Path, scene_data: dict[str, Any], telemetry: dict[str, Any], write: bool,
    has_site_overlays: bool = False, has_pareto_panel: bool = False, has_om_panel: bool = False,
) -> dict[str, Any]:
    if write:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html_doc, encoding="utf-8")
    return {
        "status": "generated",
        "preview_html_path": str(output_path),
        "preview_html_name": output_path.name,
        "bytes": len(html_doc.encode("utf-8")),
        "has_terrain_tin": bool(scene_data["terrain_tris"]),
        "has_8760_telemetry": bool(telemetry["available"]),
        "has_site_overlays": bool(has_site_overlays),
        "has_pareto_panel": bool(has_pareto_panel),
        "has_om_panel": bool(has_om_panel),
        "table_count": len(scene_data["tables"]),
        "exclusion_count": len(scene_data["exclusion_zones"]),
    }


def render_report_preview_html_staged(
    *,
    preview_path: Path | None,
    workspace: Path | None,
    title: str,
    layout_preview: dict[str, Any] | None,
    primary_csv_paths: list[Path] | None,
    primary_csv_weights: list[float] | None,
    spot_dispatch: dict[str, Any] | None = None,
    overlays: dict[str, Any] | None = None,
    pareto_opt: dict[str, Any] | None = None,
    scada_diag: dict[str, Any] | None = None,
    tx_thermal: dict[str, Any] | None = None,
    language: str,
    gate_blocked: bool,
) -> tuple[str | None, dict[str, Any]]:
    """Render companion 3D/8760h preview HTML fully in memory BEFORE publishing main report files."""
    if preview_path is None:
        return None, {}
    valid_csvs = [Path(p) for p in (primary_csv_paths or ()) if Path(p).is_file()]
    # Reuse generate_interactive_preview_html rendering via dry-build path by rendering into memory
    import tempfile as _tf
    with _tf.TemporaryDirectory(prefix="pvsyst_prev_stage_") as td:
        tmp_p = Path(td) / preview_path.name
        res = generate_interactive_preview_html(
            workspace=workspace,
            output_path=tmp_p,
            title=f"{title} — 3D & 8760h Preview",
            scene=layout_preview,
            csv_path=valid_csvs or None,
            csv_weights=primary_csv_weights,
            spot_dispatch=spot_dispatch,
            overlays=overlays,
            pareto_opt=pareto_opt,
            scada_diag=scada_diag,
            tx_thermal=tx_thermal,
            language=language,
            gate_blocked=gate_blocked,
            overwrite=True,
        )
        doc_txt = tmp_p.read_text(encoding="utf-8")
    meta = {
        "has_interactive_3d_preview": True,
        "interactive_3d_preview_path": str(preview_path),
        "interactive_3d_preview_name": preview_path.name,
        "interactive_3d_preview_bytes": res["bytes"],
        "interactive_3d_has_8760_telemetry": res["has_8760_telemetry"],
        "interactive_3d_table_count": res["table_count"],
        "interactive_3d_exclusion_count": res["exclusion_count"],
    }
    return doc_txt, meta


def maybe_write_report_preview_html(
    *,
    preview_path: Path | None,
    workspace: Path | None,
    title: str,
    layout_preview: dict[str, Any] | None,
    primary_csv_paths: list[Path] | None,
    primary_csv_weights: list[float] | None,
    language: str,
    gate_blocked: bool,
    overwrite: bool,
) -> dict[str, Any]:
    """Optionally emit a standalone 3D/8760h interactive preview companion file from generate_report."""
    if preview_path is None:
        return {}
    res = generate_interactive_preview_html(
        workspace=workspace,
        output_path=preview_path,
        title=f"{title} — 3D & 8760h Preview",
        scene=layout_preview,
        csv_path=primary_csv_paths,
        csv_weights=primary_csv_weights,
        language=language,
        gate_blocked=gate_blocked,
        overwrite=overwrite,
    )
    return {
        "has_interactive_3d_preview": True,
        "interactive_3d_preview_path": res["preview_html_path"],
        "interactive_3d_preview_name": res["preview_html_name"],
        "interactive_3d_preview_bytes": res["bytes"],
        "interactive_3d_has_8760_telemetry": res["has_8760_telemetry"],
        "interactive_3d_table_count": res["table_count"],
        "interactive_3d_exclusion_count": res["exclusion_count"],
        "mcp_app_resource_uri": f"ui://pvsyst/preview/{res['preview_html_name']}",
        "_meta": {"ui": {"resourceUri": f"ui://pvsyst/preview/{res['preview_html_name']}"}},
    }


def maybe_write_design_preview_html(
    *,
    preview_html_name: str | None,
    workspace: Path,
    spec: dict[str, Any],
    prep_result: dict[str, Any],
    overwrite: bool = False, solved_preview_scene: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Optionally emit a pre-simulation standalone 3D site/terrain/array preview HTML from prepare_design_project."""
    if not preview_html_name:
        return {}
    layout = dict(spec.get("ground_layout") or {})
    scene: dict[str, Any] = {}
    if layout.get("gis_name"):
        from pvsyst_auto.scene.gis_import import parse_gis_site
        parsed = parse_gis_site(
            workspace, layout["gis_name"],
            exclusion_keywords=layout.get("gis_exclusion_keywords"),
            auto_dem=bool(layout.get("auto_dem", False)),
            dem_grid_dim=int(layout.get("dem_grid_dim", 9)),
            offline=True,
        )
        scene["site_polygon"] = parsed["site_polygon"]
        scene["exclusion_zones"] = [*parsed["exclusion_zones"], *list(layout.get("exclusion_zones") or [])]
        scene["latitude_deg"] = parsed["centroid_lat"]
        scene["area_m2"] = parsed["area_m2"]
        if parsed.get("terrain_points"):
            scene["terrain_points"] = parsed["terrain_points"]
    else:
        if layout.get("site_polygon"):
            scene["site_polygon"] = layout["site_polygon"]
        if layout.get("exclusion_zones"):
            scene["exclusion_zones"] = layout["exclusion_zones"]
        if layout.get("terrain"):
            scene["terrain"] = layout["terrain"]
        w_lat = (spec.get("weather") or {}).get("latitude")
        if isinstance(w_lat, (int, float)) and not isinstance(w_lat, bool):
            scene["latitude_deg"] = float(w_lat)
    if layout.get("obstacles"):
        scene["obstacles"] = layout["obstacles"]
    prev = prep_result.get("preview") or {}
    u_sum = prep_result.get("utility_summary") or prev.get("utility_preflight") or {}
    g3d = u_sum.get("ground_3d_layout") if isinstance(u_sum, dict) else None
    if isinstance(g3d, dict) and isinstance(g3d.get("tables"), list):
        scene["tables"] = g3d["tables"]
    elif isinstance(prev.get("tables"), list):
        scene["tables"] = prev["tables"]
    if not scene.get("tables") and (solved_preview_scene or layout.get("pvc_name")): hydrate_pvc_preview_scene(workspace, layout, scene, solved_preview_scene=solved_preview_scene)
    shd_mppt = u_sum.get("shade_aware_mppt") if isinstance(u_sum, dict) else None
    if isinstance(shd_mppt, dict) and shd_mppt.get("enabled"):
        if not scene.get("tables") and isinstance(shd_mppt.get("analyzed_tables"), list):
            scene["tables"] = shd_mppt["analyzed_tables"]
        scene["table_shading_pct"], scene["table_mppt_group"] = shd_mppt.get("table_shading_pct"), shd_mppt.get("table_mppt_group")
        scene["shade_mppt_summary"] = {k: shd_mppt.get(k) for k in ("overall_beam_loss_pct", "group_count", "variance_reduction_pct")}
    ebom = prep_result.get("electrical_bom") if isinstance(prep_result.get("electrical_bom"), dict) else None
    if ebom:
        rts = ebom.get("routes") or {}
        if rts.get("mv_routes"):
            scene["mv_routes"] = rts["mv_routes"]
        if rts.get("mv_transformers"):
            scene["mv_transformers"] = rts["mv_transformers"]
        gp = ebom.get("grading_piles") or {}
        if gp.get("enabled") and isinstance(gp.get("table_grading_m"), list) and len(gp["table_grading_m"]) == len(scene.get("tables") or []):
            scene["table_grading_m"] = gp["table_grading_m"]
    scene["installed_dc_kw"] = prev.get("installed_dc_kw") or spec.get("target_dc_kw")
    res = generate_interactive_preview_html(workspace=workspace, output_name=preview_html_name, title=f"{spec.get('new_project', 'PV Design')} — 3D Pre-Sim Preview", scene=scene, overwrite=overwrite)
    return {"preview_html_path": res["preview_html_path"], "preview_html_name": res["preview_html_name"], "preview_html_bytes": res["bytes"], "preview_html_table_count": res["table_count"], "mcp_app_resource_uri": f"ui://pvsyst/preview/{res['preview_html_name']}", "_meta": {"ui": {"resourceUri": f"ui://pvsyst/preview/{res['preview_html_name']}"}}}

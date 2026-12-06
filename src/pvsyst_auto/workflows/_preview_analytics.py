"""Interactive HTML5 analytics panels & 3D/2D site audit overlay renderers for preview_html (v0.42.0).

100% offline, zero CDN dependencies, textContent-only DOM updates (XSS-safe), and bounded
payload sizes for smooth 60fps rendering across both WebGL2 and Canvas 2D modes:
1. Site Audit Overlays on Tab 1 (tab3d): DEM drainage gullies, flood risk markers,
   GA clash callouts, ASCE 7-22 wind pressure zones, and 3D/2D civil roads/fence.
2. Tab 4 (tabPareto): Interactive Pareto frontier scatter (LCOE vs IRR% vs NPV/Architecture)
   with non-dominated polyline, champion badges, and click-to-inspect candidate KPI card.
3. Tab 5 (tabOm): IEC 61724-1 multi-inverter health heatmap + IEC 60076-7 transformer
   top-oil & hot-spot temperature curve with effective custom/IEC Table 3 threshold lines.
"""
from __future__ import annotations

import html
from importlib import metadata as _importlib_metadata
import math
from typing import Any

_FALLBACK_APP_VERSION = "0.42.0"
_MAX_OVERLAY_VERTICES = 12_000
_MAX_LINE_VERTICES = 500
_MAX_FENCE_VERTICES = 2_000
_MAX_PARETO_POINTS = 600


def package_app_version() -> str:
    """Return installed pvsyst-cli-mcp version for unified MCP App ui/initialize handshakes."""
    try:
        ver = _importlib_metadata.version("pvsyst-cli-mcp")
        if ver:
            return str(ver)
    except Exception:
        pass
    return _FALLBACK_APP_VERSION


def _fin(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        f = float(val)
    except (OverflowError, ValueError, TypeError):
        return None
    return f if math.isfinite(f) else None


def _fin_round(val: Any, digits: int) -> float | None:
    f = _fin(val)
    return round(f, digits) if f is not None else None


def _normalize_spot_dispatch_payload(raw: Any) -> dict[str, Any] | None:
    """Validate optional spot-price + BESS dispatch telemetry before embedding into offline HTML."""
    if not isinstance(raw, dict):
        return None
    exp = raw.get("exp_rates")
    if not isinstance(exp, list) or not exp:
        return None
    dt_h = _fin(raw.get("dt_hours", 1.0))
    if dt_h is None or dt_h <= 0.0:
        return None
    n = len(exp)

    def _clean_series(seq: Any) -> list[float] | None:
        if seq is None or not isinstance(seq, list) or len(seq) != n:
            return None
        out: list[float] = []
        for v in seq:
            fv = _fin(v)
            if fv is None:
                return None
            out.append(fv)
        return out

    exp_c = _clean_series(exp)
    if exp_c is None:
        return None
    pw_c = _clean_series(raw.get("bess_power_kw")) if raw.get("bess_power_kw") is not None else [0.0] * n
    soc_c = _clean_series(raw.get("soc_pct")) if raw.get("soc_pct") is not None else [0.0] * n
    if pw_c is None or soc_c is None:
        return None
    return {
        "label": str(raw.get("label") or "BESS"),
        "strategy": str(raw.get("strategy") or "spot"),
        "dt_hours": dt_h,
        "exp_rates": exp_c,
        "bess_power_kw": pw_c,
        "soc_pct": soc_c,
    }


def _downsample_max_pool(series: list[Any], max_pts: int = 730) -> list[float | None]:
    """Single-series index-preserving max-pool (full precision; empty buckets -> None)."""
    if not isinstance(series, list) or not series:
        return []
    n = len(series)
    if n <= max_pts or max_pts < 2:
        return [_fin(v) for v in series]
    out: list[float | None] = []
    for k in range(max_pts):
        i0 = (k * n) // max_pts
        i1 = max(i0 + 1, ((k + 1) * n) // max_pts)
        vals = [fv for v in series[i0:i1] if (fv := _fin(v)) is not None]
        out.append(max(vals) if vals else None)
    return out


def _downsample_paired_max_pool(
    oil_raw: Any, hot_raw: Any, max_pts: int = 730,
) -> tuple[list[float | None], list[float | None]]:
    """Bucket top-oil & hot-spot over shared original sample indices preserving full-precision maxima & gaps."""
    oil_seq = oil_raw if isinstance(oil_raw, list) else []
    hot_seq = hot_raw if isinstance(hot_raw, list) else []
    n = max(len(oil_seq), len(hot_seq))
    if n == 0:
        return [], []
    if n <= max_pts or max_pts < 2:
        o_out = [_fin(oil_seq[i]) if i < len(oil_seq) else None for i in range(n)]
        h_out = [_fin(hot_seq[i]) if i < len(hot_seq) else None for i in range(n)]
        return o_out, h_out
    o_out = []
    h_out = []
    for k in range(max_pts):
        i0 = (k * n) // max_pts
        i1 = max(i0 + 1, ((k + 1) * n) // max_pts)
        o_vals = [fv for i in range(i0, min(i1, len(oil_seq))) if (fv := _fin(oil_seq[i])) is not None]
        h_vals = [fv for i in range(i0, min(i1, len(hot_seq))) if (fv := _fin(hot_seq[i])) is not None]
        o_out.append(max(o_vals) if o_vals else None)
        h_out.append(max(h_vals) if h_vals else None)
    return o_out, h_out


def _clean_pt(p: Any) -> list[float] | None:
    if not isinstance(p, (list, tuple)) or len(p) < 2:
        return None
    px, py = _fin(p[0]), _fin(p[1])
    if px is None or py is None:
        return None
    if len(p) >= 3:
        pz = _fin(p[2])
        if pz is not None:
            return [round(px, 2), round(py, 2), round(pz, 2)]
    return [round(px, 2), round(py, 2)]


def _decimate_pts(pts: list[list[float]], max_verts: int) -> tuple[list[list[float]], int]:
    """Deterministic geometry-preserving stride decimation keeping endpoints intact."""
    n = len(pts)
    if n <= max_verts or max_verts < 2:
        return pts, 0
    keep_idx = {0, n - 1}
    step = (n - 1) / float(max_verts - 1)
    for k in range(1, max_verts - 1):
        keep_idx.add(min(n - 1, int(round(k * step))))
    out = [pts[i] for i in sorted(keep_idx)]
    return out, max(0, n - len(out))


def normalize_site_overlays(
    overlays: dict[str, Any] | None = None,
    *,
    hydrology: dict[str, Any] | None = None,
    clash_audit: dict[str, Any] | None = None,
    geotech_wind: dict[str, Any] | None = None,
    civil_roads: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Normalize site-level audit overlays into a compact, 3D-Z-preserving, vertex-bounded JSON payload."""
    src = overlays if isinstance(overlays, dict) else {}
    hy = hydrology if isinstance(hydrology, dict) else (src.get("hydrology") if isinstance(src.get("hydrology"), dict) else None)
    cl = clash_audit if isinstance(clash_audit, dict) else (src.get("clash_audit") if isinstance(src.get("clash_audit"), dict) else None)
    gw = geotech_wind if isinstance(geotech_wind, dict) else (src.get("geotech_wind") if isinstance(src.get("geotech_wind"), dict) else None)
    rd = civil_roads if isinstance(civil_roads, dict) else (src.get("civil_roads") if isinstance(src.get("civil_roads"), dict) else None)

    v_budget = _MAX_OVERLAY_VERTICES
    dropped_verts = 0

    def _take_polyline(raw_pts: Any, max_line: int) -> list[list[float]] | None:
        nonlocal v_budget, dropped_verts
        if not isinstance(raw_pts, (list, tuple)):
            return None
        cleaned = [pt for p in raw_pts if (pt := _clean_pt(p)) is not None]
        if len(cleaned) < 2:
            return None
        if v_budget < 2:
            dropped_verts += len(cleaned)
            return None
        cap = min(max_line, v_budget)
        dec, drp = _decimate_pts(cleaned, cap)
        dropped_verts += drp
        v_budget -= len(dec)
        return dec

    drainage: list[list[list[float]]] = []
    flood_markers: list[dict[str, Any]] = []
    if hy is not None:
        raw_lines = hy.get("drainage_polylines")
        if not isinstance(raw_lines, list):
            raw_lines = hy.get("drainage_gullies")
        if isinstance(raw_lines, list):
            if len(raw_lines) > 400:
                dropped_verts += len(raw_lines) - 400
            for ln in raw_lines[:400]:
                pts_src = ln.get("points") if isinstance(ln, dict) else ln
                pts = _take_polyline(pts_src, _MAX_LINE_VERTICES)
                if pts is not None:
                    drainage.append(pts)
        raw_assets = hy.get("asset_risks")
        if isinstance(raw_assets, list):
            for a in raw_assets[:500]:
                if not isinstance(a, dict) or a.get("risk_level") not in ("high", "medium"):
                    continue
                ax, ay, az = _fin(a.get("x")), _fin(a.get("y")), _fin(a.get("z"))
                if ax is not None and ay is not None:
                    m: dict[str, Any] = {
                        "x": round(ax, 2), "y": round(ay, 2),
                        "risk": str(a["risk_level"]), "id": str(a.get("asset_id", "")),
                        "depth_m": _fin_round(a.get("depression_depth_m"), 3),
                    }
                    if az is not None:
                        m["z"] = round(az, 2)
                    flood_markers.append(m)

    clashes: list[dict[str, Any]] = []
    if cl is not None and isinstance(cl.get("clashes"), list):
        for c in cl["clashes"][:500]:
            if not isinstance(c, dict):
                continue
            cx, cy, cz = _fin(c.get("x")), _fin(c.get("y")), _fin(c.get("z"))
            if cx is not None and cy is not None:
                rec: dict[str, Any] = {
                    "x": round(cx, 2), "y": round(cy, 2),
                    "cat": str(c.get("category") or c.get("rule") or "clash"),
                    "tid": str(c.get("table_id", "")),
                }
                if cz is not None:
                    rec["z"] = round(cz, 2)
                clashes.append(rec)

    wind_zones: list[dict[str, Any]] = []
    if gw is not None and isinstance(gw.get("tables"), list):
        for wt in gw["tables"][:2000]:
            if not isinstance(wt, dict):
                continue
            wx, wy, wz = _fin(wt.get("x")), _fin(wt.get("y")), _fin(wt.get("z"))
            if wx is not None and wy is not None:
                wrec: dict[str, Any] = {
                    "x": round(wx, 2), "y": round(wy, 2),
                    "z": str(wt.get("wind_zone") or "interior"),
                    "emb": _fin_round(wt.get("embed_depth_m"), 2),
                    "over": bool(wt.get("bending_overstressed")),
                    "aero": bool(wt.get("aeroelastic_unstable")),
                }
                if wz is not None:
                    wrec["elev"] = round(wz, 2)
                wind_zones.append(wrec)

    roads: list[list[list[float]]] = []
    fence: list[list[float]] = []
    if rd is not None:
        raw_roads = rd.get("roads")
        if isinstance(raw_roads, list):
            if len(raw_roads) > 200:
                dropped_verts += len(raw_roads) - 200
            for r in raw_roads[:200]:
                pts_src = r.get("points") if isinstance(r, dict) else r
                pts = _take_polyline(pts_src, _MAX_LINE_VERTICES)
                if pts is not None:
                    roads.append(pts)
        raw_fence = rd.get("fence_polygon")
        if isinstance(raw_fence, list):
            f_pts = _take_polyline(raw_fence, _MAX_FENCE_VERTICES)
            if f_pts is not None:
                fence = f_pts

    if not any((drainage, flood_markers, clashes, wind_zones, roads, fence)):
        return None
    return {
        "drainage": drainage,
        "flood_markers": flood_markers,
        "clashes": clashes,
        "wind_zones": wind_zones,
        "roads": roads,
        "fence": fence,
        "truncated": dropped_verts > 0,
        "dropped_vertices": dropped_verts,
    }


def normalize_pareto_payload(pareto_opt: dict[str, Any] | None, *, gate_blocked: bool = False) -> dict[str, Any] | None:
    """Normalize Pareto optimization output for Tab 4 scatter plot; strictly suppressed under red gate."""
    if gate_blocked or not isinstance(pareto_opt, dict):
        return None
    if pareto_opt.get("status") == "suppressed_by_verification_gate":
        return None
    raw_all = pareto_opt.get("all_candidates")
    raw_front = pareto_opt.get("pareto_front")
    if not isinstance(raw_all, list) or not raw_all:
        raw_all = raw_front if isinstance(raw_front, list) else []
    if not raw_all:
        return None

    def _clean_cand(c: dict[str, Any], fallback_idx: int = 0) -> dict[str, Any] | None:
        lcoe = _fin(c.get("lcoe"))
        irr = _fin(c.get("irr_pct"))
        npv = _fin(c.get("npv"))
        if lcoe is None or irr is None or npv is None:
            return None
        ci = _fin(c.get("candidate_index"))
        rk = _fin(c.get("pareto_rank"))
        return {
            "idx": int(ci) if ci is not None else fallback_idx,
            "arch": str(c.get("architecture", "fixed_sheds")),
            "gcr": _fin_round(c.get("gcr"), 3),
            "dc_ac": _fin_round(c.get("dc_ac_ratio"), 3),
            "bess_kwh": _fin_round(c.get("bess_kwh"), 1),
            "y1_mwh": _fin_round(c.get("y1_export_mwh"), 1),
            "lcoe": round(lcoe, 5),
            "irr": round(irr, 3),
            "npv": round(npv, 1),
            "capex": _fin_round(c.get("capex_total"), 1),
            "rank": int(rk) if rk is not None else 1,
        }

    raw_ch = pareto_opt.get("champions") if isinstance(pareto_opt.get("champions"), dict) else {}
    champions: dict[str, Any] = {}
    champ_list: list[dict[str, Any]] = []
    for k in ("min_lcoe", "max_irr", "max_npv"):
        if isinstance(raw_ch.get(k), dict):
            cc = _clean_cand(raw_ch[k])
            if cc is not None:
                champions[k] = cc
                champ_list.append(cc)

    # 1) Always reserve budget for distinct champions first so every champion is clickable on the plot
    cands: list[dict[str, Any]] = []
    seen_idx: set[int] = set()
    for cc in champ_list:
        if cc["idx"] not in seen_idx and len(cands) < _MAX_PARETO_POINTS:
            seen_idx.add(cc["idx"])
            cands.append(cc)

    # 2) Clean full Pareto front & deterministically stride-sample if front exceeds remaining budget
    front_clean: list[dict[str, Any]] = []
    front_seen: set[int] = set()
    for i, c in enumerate(raw_front if isinstance(raw_front, list) else []):
        if isinstance(c, dict) and (cc := _clean_cand(c, i)) is not None and cc["idx"] not in front_seen:
            cc["rank"] = 0
            front_seen.add(cc["idx"])
            front_clean.append(cc)
    if not front_clean:
        for i, c in enumerate(raw_all):
            if isinstance(c, dict) and (cc := _clean_cand(c, i)) is not None and cc["rank"] == 0 and cc["idx"] not in front_seen:
                front_seen.add(cc["idx"])
                front_clean.append(cc)
    front_clean.sort(key=lambda c: (c["lcoe"], -c["irr"], c["idx"]))
    total_front = len(front_clean)

    rem_front = [c for c in front_clean if c["idx"] not in seen_idx]
    budget_for_front = max(0, _MAX_PARETO_POINTS - len(cands))
    if len(rem_front) > budget_for_front and budget_for_front >= 2:
        step = (len(rem_front) - 1) / float(budget_for_front - 1)
        picked = {0, len(rem_front) - 1}
        for k in range(1, budget_for_front - 1):
            picked.add(min(len(rem_front) - 1, int(round(k * step))))
        rem_front = [rem_front[i] for i in sorted(picked)]
    else:
        rem_front = rem_front[:budget_for_front]
    for cc in rem_front:
        seen_idx.add(cc["idx"])
        cands.append(cc)

    # 3) Fill any remaining scatter slots from all_candidates
    for i, c in enumerate(raw_all):
        if len(cands) >= _MAX_PARETO_POINTS:
            break
        if isinstance(c, dict) and (cc := _clean_cand(c, i)) is not None and cc["idx"] not in seen_idx:
            seen_idx.add(cc["idx"])
            cands.append(cc)
    if not cands:
        return None

    plotted_front = sorted([c for c in cands if c["rank"] == 0], key=lambda c: (c["lcoe"], -c["irr"], c["idx"]))
    ev_cnt = _fin(pareto_opt.get("evaluated_count"))
    pf_cnt = _fin(pareto_opt.get("pareto_front_count"))
    return {
        "evaluated_count": int(ev_cnt) if ev_cnt is not None else len(raw_all),
        "pareto_front_count": int(pf_cnt) if pf_cnt is not None else total_front,
        "plotted_count": len(cands),
        "plotted_front_count": len(plotted_front),
        "weather_source": str(pareto_opt.get("weather_source", "")),
        "candidates": cands,
        "front": plotted_front,
        "champions": champions,
    }


def normalize_om_payload(
    *,
    scada_diag: dict[str, Any] | None = None,
    tx_thermal: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Normalize IEC 61724-1 SCADA fleet diagnostics & IEC 60076-7 transformer thermal ageing for Tab 5."""
    scada_out: dict[str, Any] | None = None
    if isinstance(scada_diag, dict) and isinstance(scada_diag.get("inverters"), list) and scada_diag["inverters"]:
        invs = []
        for inv in scada_diag["inverters"][:512]:
            if not isinstance(inv, dict):
                continue
            invs.append({
                "name": str(inv.get("name") or inv.get("inverter_id") or f"INV-{len(invs)+1:03d}"),
                "status": str(inv.get("fault_status") or "healthy"),
                "pr": _fin_round(inv.get("temp_corrected_pr_pct"), 2),
                "avail": _fin_round(inv.get("availability_pct"), 2),
                "loss_kwh": _fin_round(inv.get("peer_energy_loss_kwh"), 1),
                "soil": _fin_round(inv.get("soiling_rate_pct_per_day"), 4),
                "z": _fin_round(inv.get("peer_z_score"), 2),
            })
        if invs:
            fs_raw = scada_diag.get("fault_summary") if isinstance(scada_diag.get("fault_summary"), dict) else {}
            scada_out = {
                "site_yield_mwh": _fin_round(scada_diag.get("site_yield_mwh"), 2),
                "site_pr_pct": _fin_round(scada_diag.get("site_temp_corrected_pr_pct"), 2),
                "site_avail_pct": _fin_round(scada_diag.get("site_availability_pct"), 2),
                "site_comp_pct": _fin_round(scada_diag.get("site_data_completeness_pct"), 2),
                "peer_loss_mwh": _fin_round(scada_diag.get("total_peer_energy_loss_mwh"), 3),
                "fault_summary": {str(k): int(fv) for k, v in fs_raw.items() if (fv := _fin(v)) is not None},
                "inverters": invs,
            }

    tx_out: dict[str, Any] | None = None
    if isinstance(tx_thermal, dict) and _fin(tx_thermal.get("peak_hotspot_c")) is not None:
        top_s, hot_s = _downsample_paired_max_pool(
            tx_thermal.get("top_oil_series_c"), tx_thermal.get("hotspot_series_c"),
        )
        oil_lim_in = _fin(tx_thermal.get("max_top_oil_limit_c"))
        hot_lim_in = _fin(tx_thermal.get("max_hotspot_limit_c"))
        tx_out = {
            "cooling": str(tx_thermal.get("cooling_mode", "ONAN")),
            "rated_kva": _fin_round(tx_thermal.get("rated_kva"), 1),
            "peak_oil_c": _fin_round(tx_thermal.get("peak_top_oil_c"), 2),
            "peak_hot_c": _fin_round(tx_thermal.get("peak_hotspot_c"), 2),
            "oil_limit_c": round(oil_lim_in, 2) if oil_lim_in is not None else 105.0,
            "hot_limit_c": round(hot_lim_in, 2) if hot_lim_in is not None else 120.0,
            "limits_explicit": (oil_lim_in is not None and hot_lim_in is not None),
            "ageing_days": _fin_round(tx_thermal.get("annual_ageing_days"), 2),
            "life_years": _fin_round(tx_thermal.get("estimated_thermal_life_years"), 2),
            "headroom_pu": _fin_round(tx_thermal.get("overload_headroom_pu"), 4),
            "compliant": bool(tx_thermal.get("thermal_compliance", False)),
            "top_oil": top_s,
            "hotspot": hot_s,
        }

    if scada_out is None and tx_out is None:
        return None
    return {"scada": scada_out, "tx": tx_out}


def analytics_tab_buttons_html(is_zh: bool) -> str:
    t_par = "Pareto 前沿优化" if is_zh else "Pareto Frontier"
    t_om = "SCADA 与变压器健康" if is_zh else "SCADA & TX Health"
    return (
        f"<button class=\"tab-btn\" id=\"btnPareto\" onclick=\"switchTab('tabPareto', this)\">{html.escape(t_par)}</button>"
        f"<button class=\"tab-btn\" id=\"btnOm\" onclick=\"switchTab('tabOm', this)\">{html.escape(t_om)}</button>"
    )


def analytics_overlay_controls_html(is_zh: bool) -> str:
    lbls = (
        ("汇水/防洪", "GA 碰撞", "风压分区", "道路/围栏")
        if is_zh else
        ("Drainage/Flood", "GA Clashes", "Wind Zones", "Roads/Fence")
    )
    return (
        f"<span id=\"ovControls\" style=\"display:none;gap:10px;align-items:center\">"
        f"<label><input id=\"chkDrainage\" type=\"checkbox\" checked onchange=\"render3D()\"/> {html.escape(lbls[0])}</label>"
        f"<label><input id=\"chkClashes\" type=\"checkbox\" checked onchange=\"render3D()\"/> {html.escape(lbls[1])}</label>"
        f"<label><input id=\"chkWindZones\" type=\"checkbox\" checked onchange=\"render3D()\"/> {html.escape(lbls[2])}</label>"
        f"<label><input id=\"chkRoads\" type=\"checkbox\" checked onchange=\"render3D()\"/> {html.escape(lbls[3])}</label>"
        f"</span>"
    )


def analytics_panes_html(is_zh: bool) -> str:
    p_hdr = "LCOE vs IRR% 多目标 Pareto 非支配前沿（点击任意候选查看配置）" if is_zh else "LCOE vs IRR% Multi-Objective Pareto Frontier (Click candidate to inspect)"
    s_hdr = "IEC 61724-1 多逆变器健康热力图" if is_zh else "IEC 61724-1 Multi-Inverter Fleet Health Heatmap"
    t_hdr = "IEC 60076-7 变压器顶层油温 / 绕组热点温升曲线" if is_zh else "IEC 60076-7 Transformer Top-Oil & Hot-Spot Thermal Profile"
    return (
        "<section id=\"tabPareto\" class=\"pane\">"
        "<div class=\"toolbar\"><span id=\"lblParetoInfo\" style=\"color:#94a3b8\"></span></div>"
        "<div class=\"grid-2\">"
        f"<div class=\"card\"><h3>{html.escape(p_hdr)}</h3><canvas id=\"paretoCanvas\" width=\"760\" height=\"420\" style=\"width:100%;display:block;background:#0f172a;border-radius:8px;cursor:crosshair\"></canvas><div class=\"tip\" id=\"paretoTip\"></div></div>"
        "<div class=\"card\"><h3>Candidate &amp; Champions</h3><pre id=\"paretoDetail\" style=\"margin:0;white-space:pre-wrap;font-size:12px;line-height:1.6;color:#e2e8f0\"></pre></div>"
        "</div></section>"
        "<section id=\"tabOm\" class=\"pane\">"
        "<div class=\"toolbar\"><span id=\"lblOmInfo\" style=\"color:#94a3b8\"></span></div>"
        f"<div class=\"card\" id=\"cardScada\"><h3>{html.escape(s_hdr)}</h3><canvas id=\"scadaCanvas\" width=\"1100\" height=\"260\" style=\"width:100%;display:block;background:#0f172a;border-radius:8px\"></canvas><div class=\"tip\" id=\"scadaTip\"></div></div>"
        f"<div class=\"card\" id=\"cardTx\" style=\"margin-top:14px\"><h3>{html.escape(t_hdr)}</h3><canvas id=\"txCanvas\" width=\"1100\" height=\"260\" style=\"width:100%;display:block;background:#0f172a;border-radius:8px\"></canvas><div class=\"tip\" id=\"txTip\"></div></div>"
        "</section>"
    )


ANALYTICS_RENDER_JS = r"""
// --- v0.42.0 Site Audit Overlays (one-time spatial-grid DEM draping + cached 3D coords for 60fps orbit) ---
const ovD = DATA.overlays;
const ovCv = document.getElementById('view3dOverlay');
const ovCtx = ovCv ? ovCv.getContext('2d') : null;
if (ovD && document.getElementById('ovControls')) {
  document.getElementById('ovControls').style.display = 'inline-flex';
}
function fmtVal(v, suf) { return (v === null || v === undefined) ? 'N/A' : (String(v) + (suf || '')); }
const _ovCache = (function initOverlayCache() {
  if (!ovD) return null;
  const bz = (sc.elev_range && sc.elev_range[0]) ? sc.elev_range[0] : 0;
  const tris = sc.terrain_tris || [], verts = sc.terrain_verts || [];
  let grid = null, gMinX = 0, gMinY = 0, gInvX = 1, gInvY = 1, gN = 32;
  if (tris.length && verts.length) {
    let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
    for (let i = 0; i < verts.length; i++) {
      const vx = verts[i][0], vy = verts[i][1];
      if (vx < x0) x0 = vx; if (vx > x1) x1 = vx; if (vy < y0) y0 = vy; if (vy > y1) y1 = vy;
    }
    gMinX = x0; gMinY = y0;
    gInvX = gN / Math.max(1e-6, x1 - x0); gInvY = gN / Math.max(1e-6, y1 - y0);
    grid = Array.from({ length: gN * gN }, () => []);
    for (let i = 0; i < tris.length; i++) {
      const a = verts[tris[i][0]], b = verts[tris[i][1]], c = verts[tris[i][2]];
      const c0 = Math.max(0, Math.min(gN - 1, Math.floor((Math.min(a[0], b[0], c[0]) - gMinX) * gInvX)));
      const c1 = Math.max(0, Math.min(gN - 1, Math.floor((Math.max(a[0], b[0], c[0]) - gMinX) * gInvX)));
      const r0 = Math.max(0, Math.min(gN - 1, Math.floor((Math.min(a[1], b[1], c[1]) - gMinY) * gInvY)));
      const r1 = Math.max(0, Math.min(gN - 1, Math.floor((Math.max(a[1], b[1], c[1]) - gMinY) * gInvY)));
      for (let r = r0; r <= r1; r++) for (let col = c0; col <= c1; col++) grid[r * gN + col].push(i);
    }
  }
  function sampleZ(x, y) {
    if (!grid) return bz;
    const col = Math.floor((x - gMinX) * gInvX), row = Math.floor((y - gMinY) * gInvY);
    if (col < 0 || col >= gN || row < 0 || row >= gN) return bz;
    const bucket = grid[row * gN + col];
    for (let k = 0; k < bucket.length; k++) {
      const tri = tris[bucket[k]], a = verts[tri[0]], b = verts[tri[1]], c = verts[tri[2]];
      const den = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1]);
      if (Math.abs(den) < 1e-9) continue;
      const u = ((b[1] - c[1]) * (x - c[0]) + (c[0] - b[0]) * (y - c[1])) / den;
      const v = ((c[1] - a[1]) * (x - c[0]) + (a[0] - c[0]) * (y - c[1])) / den;
      const w = 1 - u - v;
      if (u >= -1e-4 && v >= -1e-4 && w >= -1e-4) return u * a[2] + v * b[2] + w * c[2];
    }
    return bz;
  }
  const wp = (x, y, zOpt, dz) => [x, y, ((typeof zOpt === 'number' && Number.isFinite(zOpt)) ? zOpt : sampleZ(x, y)) + dz];
  return {
    roads: (ovD.roads || []).map(ln => ln.map(p => wp(p[0], p[1], p.length >= 3 ? p[2] : null, 0.12))),
    fence: (ovD.fence || []).map(p => wp(p[0], p[1], p.length >= 3 ? p[2] : null, 0.14)),
    drainage: (ovD.drainage || []).map(ln => ln.map(p => wp(p[0], p[1], p.length >= 3 ? p[2] : null, 0.15))),
    flood_markers: (ovD.flood_markers || []).map(m => ({ pt: wp(m.x, m.y, m.z, 0.2), risk: m.risk })),
    wind_zones: (ovD.wind_zones || []).map(w => ({ pt: wp(w.x, w.y, w.elev, 0.22), z: w.z, over: w.over, aero: w.aero })),
    clashes: (ovD.clashes || []).map(c => ({ pt: wp(c.x, c.y, c.z, 0.25) })),
    truncated: !!ovD.truncated,
    dropped_vertices: ovD.dropped_vertices || 0,
  };
})();
function renderSiteOverlays() {
  if (!ovCtx || !ovCv) return;
  ovCtx.clearRect(0, 0, ovCv.width, ovCv.height);
  if (!_ovCache) return;
  const showDr = document.getElementById('chkDrainage') && document.getElementById('chkDrainage').checked;
  const showCl = document.getElementById('chkClashes') && document.getElementById('chkClashes').checked;
  const showWz = document.getElementById('chkWindZones') && document.getElementById('chkWindZones').checked;
  const showRd = document.getElementById('chkRoads') && document.getElementById('chkRoads').checked;
  if (showRd) {
    _ovCache.roads.forEach(ln => {
      const ps = ln.map(project);
      ovCtx.beginPath(); ps.forEach((p, i) => i ? ovCtx.lineTo(p[0], p[1]) : ovCtx.moveTo(p[0], p[1]));
      ovCtx.strokeStyle = 'rgba(203,213,225,0.85)'; ovCtx.lineWidth = 2.4; ovCtx.stroke();
    });
    if (_ovCache.fence.length >= 3) {
      const ps = _ovCache.fence.map(project);
      ovCtx.beginPath(); ps.forEach((p, i) => i ? ovCtx.lineTo(p[0], p[1]) : ovCtx.moveTo(p[0], p[1]));
      ovCtx.closePath(); ovCtx.setLineDash([6, 4]); ovCtx.strokeStyle = '#fbbf24'; ovCtx.lineWidth = 1.6; ovCtx.stroke(); ovCtx.setLineDash([]);
    }
  }
  if (showDr) {
    _ovCache.drainage.forEach(ln => {
      const ps = ln.map(project);
      ovCtx.beginPath(); ps.forEach((p, i) => i ? ovCtx.lineTo(p[0], p[1]) : ovCtx.moveTo(p[0], p[1]));
      ovCtx.strokeStyle = '#38bdf8'; ovCtx.lineWidth = 2.0; ovCtx.stroke();
    });
    _ovCache.flood_markers.forEach(m => {
      const p = project(m.pt);
      ovCtx.beginPath(); ovCtx.arc(p[0], p[1], m.risk === 'high' ? 7 : 5, 0, Math.PI * 2);
      ovCtx.fillStyle = m.risk === 'high' ? 'rgba(56,189,248,0.85)' : 'rgba(125,211,252,0.65)'; ovCtx.fill();
      ovCtx.strokeStyle = '#0284c7'; ovCtx.lineWidth = 1.8; ovCtx.stroke();
    });
  }
  if (showWz) {
    const wzCol = { corner: 'rgba(249,115,22,0.88)', perimeter: 'rgba(250,204,21,0.75)', interior: 'rgba(52,211,153,0.45)' };
    _ovCache.wind_zones.forEach(w => {
      const p = project(w.pt);
      ovCtx.beginPath(); ovCtx.arc(p[0], p[1], w.z === 'corner' ? 5.5 : (w.z === 'perimeter' ? 4.2 : 2.8), 0, Math.PI * 2);
      ovCtx.fillStyle = wzCol[w.z] || wzCol.interior; ovCtx.fill();
      if (w.over || w.aero) { ovCtx.strokeStyle = '#ef4444'; ovCtx.lineWidth = 1.8; ovCtx.stroke(); }
    });
  }
  if (showCl) {
    _ovCache.clashes.forEach(c => {
      const p = project(c.pt);
      ovCtx.strokeStyle = '#ef4444'; ovCtx.lineWidth = 2.2;
      ovCtx.strokeRect(p[0] - 6, p[1] - 6, 12, 12);
    });
  }
  if (_ovCache.truncated) {
    ovCtx.fillStyle = 'rgba(245,158,11,0.9)'; ovCtx.font = '11px sans-serif';
    ovCtx.fillText(`Overlays decimated (${_ovCache.dropped_vertices} vertices omitted under display budget)`, 14, ovCv.height - 12);
  }
}

// --- v0.42.0 Tab 4: Interactive Pareto Frontier Scatter ---
const parD = DATA.pareto;
if (!parD && document.getElementById('btnPareto')) document.getElementById('btnPareto').style.display = 'none';
let parPts = [];
function fmtCand(label, c) {
  if (!c) return '';
  return `${label}: #${c.idx} (${c.arch}) | GCR=${fmtVal(c.gcr)} DC/AC=${fmtVal(c.dc_ac)} BESS=${fmtVal(c.bess_kwh, ' kWh')}\n  Y1=${fmtVal(c.y1_mwh, ' MWh')} | LCOE=${c.lcoe} | IRR=${c.irr}% | NPV=${c.npv}`;
}
function renderPareto(selIdx) {
  if (!parD) return;
  const cv = document.getElementById('paretoCanvas'), ctx = cv.getContext('2d');
  ctx.clearRect(0, 0, cv.width, cv.height);
  const cands = parD.candidates || [];
  if (!cands.length) return;
  const W = cv.width, H = cv.height, pL = 62, pR = 24, pT = 26, pB = 42, pw = W - pL - pR, ph = H - pT - pB;
  let lMin = Infinity, lMax = -Infinity, iMin = Infinity, iMax = -Infinity;
  for (let k = 0; k < cands.length; k++) {
    if (cands[k].lcoe < lMin) lMin = cands[k].lcoe;
    if (cands[k].lcoe > lMax) lMax = cands[k].lcoe;
    if (cands[k].irr < iMin) iMin = cands[k].irr;
    if (cands[k].irr > iMax) iMax = cands[k].irr;
  }
  if (lMax <= lMin) lMax = lMin + 1e-4;
  if (iMax <= iMin) iMax = iMin + 0.5;
  const px = v => pL + ((v - lMin) / (lMax - lMin)) * pw;
  const py = v => pT + (1 - (v - iMin) / (iMax - iMin)) * ph;
  ctx.strokeStyle = '#334155'; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(pL, pT); ctx.lineTo(pL, H - pB); ctx.lineTo(W - pR, H - pB); ctx.stroke();
  const front = parD.front || [];
  if (front.length >= 2) {
    ctx.strokeStyle = '#38bdf8'; ctx.lineWidth = 2.0; ctx.setLineDash([5, 3]); ctx.beginPath();
    front.forEach((c, k) => k ? ctx.lineTo(px(c.lcoe), py(c.irr)) : ctx.moveTo(px(c.lcoe), py(c.irr)));
    ctx.stroke(); ctx.setLineDash([]);
  }
  const archCol = { fixed_sheds: '#38bdf8', single_axis_tracker: '#10b981', east_west_dome: '#f59e0b' };
  parPts = cands.map(c => ({ x: px(c.lcoe), y: py(c.irr), c }));
  parPts.forEach(pt => {
    const isF = pt.c.rank === 0, isSel = pt.c.idx === selIdx;
    ctx.beginPath(); ctx.arc(pt.x, pt.y, isSel ? 8 : (isF ? 6 : 4), 0, Math.PI * 2);
    ctx.fillStyle = archCol[pt.c.arch] || '#a855f7';
    ctx.globalAlpha = isF || isSel ? 0.95 : 0.45; ctx.fill(); ctx.globalAlpha = 1.0;
    if (isF || isSel) { ctx.strokeStyle = isSel ? '#facc15' : '#f8fafc'; ctx.lineWidth = isSel ? 2.5 : 1.4; ctx.stroke(); }
  });
  ctx.fillStyle = '#cbd5e1'; ctx.font = '11px sans-serif';
  ctx.fillText(`LCOE [${lMin.toFixed(4)} .. ${lMax.toFixed(4)}]`, pL + pw * 0.35, H - 10);
  ctx.fillText(`IRR ${iMax.toFixed(1)}%`, 6, pT + 6);
  ctx.fillText(`IRR ${iMin.toFixed(1)}%`, 6, H - pB);
  const plNote = (parD.plotted_count && parD.plotted_count < parD.evaluated_count) ? ` (plotted ${parD.plotted_count}/${parD.evaluated_count}, front ${parD.plotted_front_count}/${parD.pareto_front_count})` : '';
  document.getElementById('lblParetoInfo').textContent = `Evaluated: ${parD.evaluated_count} | Pareto Front: ${parD.pareto_front_count}${plNote}${parD.weather_source ? ' | Weather: ' + parD.weather_source : ''}`;
  const ch = parD.champions || {};
  const lines = [fmtCand('Min LCOE', ch.min_lcoe), fmtCand('Max IRR', ch.max_irr), fmtCand('Max NPV', ch.max_npv)].filter(Boolean);
  if (selIdx !== undefined) {
    const sc0 = cands.find(x => x.idx === selIdx);
    if (sc0) lines.unshift(fmtCand('Selected', sc0), '---');
  }
  document.getElementById('paretoDetail').textContent = lines.join('\n\n');
  cv.onclick = cv.onmousemove = e => {
    const r = cv.getBoundingClientRect();
    const mx = (e.clientX - r.left) * (W / r.width), my = (e.clientY - r.top) * (H / r.height);
    let best = null, bd = 18;
    parPts.forEach(pt => { const d = Math.hypot(pt.x - mx, pt.y - my); if (d < bd) { bd = d; best = pt; } });
    if (best) {
      document.getElementById('paretoTip').textContent = `#${best.c.idx} ${best.c.arch} | GCR=${fmtVal(best.c.gcr)} DC/AC=${fmtVal(best.c.dc_ac)} | LCOE=${best.c.lcoe} | IRR=${best.c.irr}% | NPV=${best.c.npv}`;
      if (e.type === 'click') renderPareto(best.c.idx);
    }
  };
}

// --- v0.42.0 Tab 5: SCADA Inverter Health Heatmap & IEC 60076-7 Transformer Curve ---
const omD = DATA.om;
if (!omD && document.getElementById('btnOm')) document.getElementById('btnOm').style.display = 'none';
function renderOm() {
  if (!omD) return;
  const info = [];
  const scCard = document.getElementById('cardScada'), txCard = document.getElementById('cardTx');
  if (omD.scada) {
    scCard.style.display = 'block';
    const sd = omD.scada;
    info.push(`SCADA: PR=${fmtVal(sd.site_pr_pct, '%')} | Avail=${fmtVal(sd.site_avail_pct, '%')} | Yield=${fmtVal(sd.site_yield_mwh, ' MWh')} | PeerLoss=${fmtVal(sd.peer_loss_mwh, ' MWh')}`);
    const cv = document.getElementById('scadaCanvas'), ctx = cv.getContext('2d');
    ctx.clearRect(0, 0, cv.width, cv.height);
    const invs = sd.inverters || [];
    const cols = Math.max(1, Math.min(16, Math.ceil(Math.sqrt(invs.length * 2.5))));
    const rows = Math.max(1, Math.ceil(invs.length / cols));
    const pad = 12, cw = (cv.width - pad * 2) / cols, ch = (cv.height - pad * 2 - 22) / rows;
    const stCol = { healthy:'#10b981', telemetry_dropout:'#64748b', outage_or_trip:'#ef4444', severe_clipping:'#f59e0b', string_fault_or_derate:'#f97316', soiling_drift:'#eab308', unassessed:'#475569' };
    invs.forEach((inv, idx) => {
      const r = Math.floor(idx / cols), c = idx % cols;
      const x = pad + c * cw + 2, y = pad + r * ch + 2, w = Math.max(4, cw - 4), h = Math.max(4, ch - 4);
      ctx.fillStyle = stCol[inv.status] || '#64748b'; ctx.fillRect(x, y, w, h);
      if (w >= 46 && h >= 18) { ctx.fillStyle = '#0f172a'; ctx.font = '10px sans-serif'; ctx.fillText(inv.name.slice(0, 10), x + 4, y + 13); }
    });
    cv.onmousemove = e => {
      const rc = cv.getBoundingClientRect();
      const c = Math.floor(((e.clientX - rc.left) * (cv.width / rc.width) - pad) / cw);
      const r = Math.floor(((e.clientY - rc.top) * (cv.height / rc.height) - pad) / ch);
      const idx = r * cols + c;
      if (c >= 0 && c < cols && idx >= 0 && idx < invs.length) {
        const inv = invs[idx];
        document.getElementById('scadaTip').textContent = `${inv.name} [${inv.status}] | PR=${fmtVal(inv.pr, '%')} | Avail=${fmtVal(inv.avail, '%')} | PeerLoss=${fmtVal(inv.loss_kwh, ' kWh')} | Soil=${fmtVal(inv.soil, '%/d')} | z=${fmtVal(inv.z)}`;
      }
    };
  } else if (scCard) scCard.style.display = 'none';

  if (omD.tx) {
    txCard.style.display = 'block';
    const tx = omD.tx;
    info.push(`TX (${tx.cooling} ${fmtVal(tx.rated_kva, ' kVA')}): PeakHot=${fmtVal(tx.peak_hot_c, ' C')} | Ageing=${fmtVal(tx.ageing_days, ' d/yr')} | Life=${fmtVal(tx.life_years, ' yr')} | Headroom=${fmtVal(tx.headroom_pu, ' pu')} | Compliant=${tx.compliant}`);
    const cv = document.getElementById('txCanvas'), ctx = cv.getContext('2d');
    ctx.clearRect(0, 0, cv.width, cv.height);
    const W = cv.width, H = cv.height, pL = 52, pR = 20, pT = 20, pB = 28, pw = W - pL - pR, ph = H - pT - pB;
    const hot = tx.hotspot || [], oil = tx.top_oil || [];
    const oilLim = typeof tx.oil_limit_c === 'number' ? tx.oil_limit_c : 105;
    const hotLim = typeof tx.hot_limit_c === 'number' ? tx.hot_limit_c : 120;
    const refTag = tx.limits_explicit ? '' : ' (ref)';
    let tMax = Math.max(hotLim + 10, oilLim + 10, (tx.peak_hot_c || 0) + 10, (tx.peak_oil_c || 0) + 10);
    let tMin = 0;
    for (let i = 0; i < hot.length; i++) if (typeof hot[i] === 'number') { if (hot[i] + 5 > tMax) tMax = hot[i] + 5; if (hot[i] < tMin) tMin = hot[i]; }
    for (let i = 0; i < oil.length; i++) if (typeof oil[i] === 'number') { if (oil[i] + 5 > tMax) tMax = oil[i] + 5; if (oil[i] < tMin) tMin = oil[i]; }
    const py = v => pT + (1 - (v - tMin) / Math.max(1, tMax - tMin)) * ph;
    [[hotLim, '#ef4444', `${hotLim} C Hot-Spot Limit${refTag}`], [oilLim, '#f59e0b', `${oilLim} C Top-Oil Limit${refTag}`]].forEach(([lim, col, lbl]) => {
      const y = py(lim);
      ctx.strokeStyle = col; ctx.setLineDash([6, 4]); ctx.lineWidth = 1.4;
      ctx.beginPath(); ctx.moveTo(pL, y); ctx.lineTo(W - pR, y); ctx.stroke(); ctx.setLineDash([]);
      ctx.fillStyle = col; ctx.font = '11px sans-serif'; ctx.fillText(lbl, pL + 6, y - 4);
    });
    const nShared = Math.max(oil.length, hot.length);
    const drawLine = (arr, col) => {
      if (nShared < 2) return;
      ctx.strokeStyle = col; ctx.fillStyle = col; ctx.lineWidth = 2.0; ctx.beginPath();
      let pen = false, segLen = 0, lastX = 0, lastY = 0;
      const isolated = [];
      for (let i = 0; i < arr.length; i++) {
        const v = arr[i];
        if (typeof v !== 'number' || !Number.isFinite(v)) {
          if (segLen === 1) isolated.push([lastX, lastY]);
          pen = false; segLen = 0; continue;
        }
        const x = pL + (i / (nShared - 1)) * pw, y = py(v);
        if (!pen) { ctx.moveTo(x, y); pen = true; segLen = 1; } else { ctx.lineTo(x, y); segLen++; }
        lastX = x; lastY = y;
      }
      if (segLen === 1) isolated.push([lastX, lastY]);
      ctx.stroke();
      isolated.forEach(([ix, iy]) => { ctx.beginPath(); ctx.arc(ix, iy, 2.8, 0, Math.PI * 2); ctx.fill(); });
    };
    drawLine(oil, '#38bdf8'); drawLine(hot, '#fb7185');
    if (nShared < 2) {
      ctx.fillStyle = '#94a3b8'; ctx.font = '12px sans-serif';
      ctx.fillText('Summary KPIs only (set return_series=true for 8760h thermal curve)', pL + 16, H / 2);
    }
    document.getElementById('txTip').textContent = `Peak Top-Oil: ${fmtVal(tx.peak_oil_c, ' C')} (blue, lim ${oilLim} C${refTag}) | Peak Hot-Spot: ${fmtVal(tx.peak_hot_c, ' C')} (coral, lim ${hotLim} C${refTag}) | Ageing: ${fmtVal(tx.ageing_days, ' d/yr')} | Est. Life: ${fmtVal(tx.life_years, ' yr')} | Headroom: ${fmtVal(tx.headroom_pu, ' pu')}`;
  } else if (txCard) txCard.style.display = 'none';
  document.getElementById('lblOmInfo').textContent = info.join('   ||   ');
}
"""

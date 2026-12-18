"""Offline interactive 3D table picking, solstice/equinox shadow animation, and orientation/MPPT highlight filter.

Injected into preview_html.py so both WebGL2 GPU and Canvas 2D engines share identical
click-to-inspect diagnostics without adding external CDN dependencies or bloating payload bytes.
"""
from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any


def sanitize_table_meta(tbl: dict[str, Any]) -> dict[str, Any]:
    """Return strictly JSON-safe (finite numeric / clean string) table inspector metadata."""
    out: dict[str, Any] = {}
    name = tbl.get("name")
    if isinstance(name, str) and name.strip():
        out["name"] = name.strip()[:120]
    for ik in ("orientation_id", "module_count", "series_modules"):
        v = tbl.get(ik)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[ik] = int(v)
    for fk in ("tilt_deg", "azimuth_deg"):
        v = tbl.get(fk)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            out[fk] = round(float(v), 2)
    return out


def hydrate_pvc_preview_scene(
    workspace: Path,
    layout: dict[str, Any],
    scene: dict[str, Any],
    *,
    solved_preview_scene: dict[str, Any] | None = None,
) -> None:
    """Populate 3D preview scene directly from SolvedDesign (preferred) or fallback to parsing layout['pvc_name']."""
    if isinstance(solved_preview_scene, dict) and solved_preview_scene.get("tables"):
        if not scene.get("tables"):
            scene["tables"] = list(solved_preview_scene["tables"])
        if not scene.get("obstacles") and solved_preview_scene.get("obstacles"):
            scene["obstacles"] = list(solved_preview_scene["obstacles"])
        if not scene.get("terrain_points") and not scene.get("terrain") and len(solved_preview_scene.get("terrain_points") or ()) >= 3:
            scene["terrain_points"] = list(solved_preview_scene["terrain_points"])
        return
    pvc_name = layout.get("pvc_name")
    if not pvc_name or scene.get("tables"):
        return
    from pvsyst_auto.scene.cad_import import parse_pvc_141
    from pvsyst_auto.scene.pvc_clustering import cluster_fixed_pvc_orientations

    lat = scene.get("latitude_deg")
    site_lat = float(lat) if isinstance(lat, (int, float)) and not isinstance(lat, bool) and math.isfinite(float(lat)) else None
    parsed = parse_pvc_141(
        workspace,
        str(pvc_name),
        pvc_subset=layout.get("pvc_subset"),
        coordinate_system=str(layout.get("pvc_coordinate_system") or "gis_enu"),
        site_latitude=site_lat,
    )
    tables = [dict(t) for t in (parsed.get("tables") or ())]
    if tables and parsed.get("scene_kind") == "fixed":
        tol = layout.get("pvc_orientation_tolerance_deg")
        if tol is not None:
            tables, _ = cluster_fixed_pvc_orientations(
                tables,
                float(tol),
                is_south=(site_lat is not None and site_lat < 0.0),
            )
        else:
            for t in tables:
                t.setdefault("orientation_id", 1)
    elif tables:
        for t in tables:
            t.setdefault("orientation_id", 1)
    if tables:
        scene["tables"] = tables
    if not scene.get("obstacles") and parsed.get("obstacles"):
        scene["obstacles"] = list(parsed["obstacles"])
    if not scene.get("terrain_points") and not scene.get("terrain") and len(parsed.get("terrain_points") or ()) >= 3:
        scene["terrain_points"] = list(parsed["terrain_points"])


def interact_toolbar_html(is_zh: bool) -> str:
    t_win = "冬至" if is_zh else "Winter"
    t_eq = "春分" if is_zh else "Equinox"
    t_sum = "夏至" if is_zh else "Summer"
    t_play = "▶ 阴影动画" if is_zh else "▶ Play Sun"
    t_flt = "高亮筛选" if is_zh else "Highlight"
    t_all = "全部" if is_zh else "None"
    return (
        f'<span style="display:inline-flex;gap:4px;align-items:center">'
        f'<button type="button" id="btnSolWinter" onclick="setSolstice(355)">{html.escape(t_win)}</button>'
        f'<button type="button" id="btnSolEquinox" onclick="setSolstice(80)">{html.escape(t_eq)}</button>'
        f'<button type="button" id="btnSolSummer" onclick="setSolstice(172)">{html.escape(t_sum)}</button>'
        f'<button type="button" id="btnPlaySun" onclick="toggleSunAnim()">{html.escape(t_play)}</button>'
        f'</span>'
        f'<label>{html.escape(t_flt)}: <select id="selHighlightFilter" onchange="render3D()">'
        f'<option value="">{html.escape(t_all)}</option></select></label>'
    )


def interact_inspector_html(is_zh: bool) -> str:
    t_title = "组件表排错卡（点击 3D 阵列表查看）" if is_zh else "Table Inspector (Click any 3D table)"
    return (
        f'<div id="tblInspector" style="display:none;position:absolute;right:12px;bottom:12px;'
        f'min-width:230px;max-width:320px;background:rgba(15,23,42,0.92);border:1px solid #22d3ee;'
        f'border-radius:10px;padding:10px 12px;color:#e2e8f0;font-size:12px;line-height:1.55;'
        f'box-shadow:0 8px 24px rgba(0,0,0,0.45);z-index:6">'
        f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">'
        f'<strong style="color:#38bdf8">{html.escape(t_title)}</strong>'
        f'<button type="button" onclick="clearPickedTable()" '
        f'style="padding:1px 6px;font-size:11px;margin-left:8px">×</button></div>'
        f'<pre id="tblInspectorBody" style="margin:0;white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:11.5px"></pre>'
        f'</div>'
    )


def interact_script_js(is_zh: bool) -> str:
    lbl_play = "▶ 阴影动画" if is_zh else "▶ Play Sun"
    lbl_pause = "⏸ 暂停" if is_zh else "⏸ Pause"
    return f"""
// --- Interactive Solstice Animation, Orientation/MPPT Highlight & 3D Table Picking ---
let _sunTimer = null;
let _pickedTableIdx = -1;
let _downX = 0, _downY = 0;

function setSolstice(doy) {{
  const el = document.getElementById('slDay');
  if (el) {{ el.value = String(doy); render3D(); }}
}}

function toggleSunAnim() {{
  const btn = document.getElementById('btnPlaySun');
  if (_sunTimer) {{
    clearInterval(_sunTimer); _sunTimer = null;
    if (btn) btn.textContent = {lbl_play!r};
    return;
  }}
  if (btn) btn.textContent = {lbl_pause!r};
  const hr = document.getElementById('slHour');
  _sunTimer = setInterval(() => {{
    if (!hr) return;
    let v = parseFloat(hr.value) + 0.5;
    if (v > 19.0) v = 5.0;
    hr.value = v.toFixed(1);
    render3D();
  }}, 120);
}}

function _populateHighlightFilter() {{
  const sel = document.getElementById('selHighlightFilter');
  if (!sel || !Array.isArray(sc.tables)) return;
  const orients = new Set(), mppts = new Set();
  sc.tables.forEach(t => {{
    if (t && t.orientation_id !== undefined && t.orientation_id !== null) orients.add(String(t.orientation_id));
    const mg = t ? (t.group ?? t.mppt_group) : null;
    if (mg !== undefined && mg !== null) mppts.add(String(mg));
  }});
  Array.from(orients).sort((a, b) => Number(a) - Number(b)).forEach(oid => {{
    const opt = document.createElement('option');
    opt.value = 'orient:' + oid; opt.textContent = 'Orient #' + oid; sel.appendChild(opt);
  }});
  Array.from(mppts).sort((a, b) => Number(a) - Number(b)).forEach(mg => {{
    const opt = document.createElement('option');
    opt.value = 'mppt:' + mg; opt.textContent = 'MPPT #' + mg; sel.appendChild(opt);
  }});
}}
_populateHighlightFilter();

function _pointInPoly2D(px, py, poly) {{
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {{
    const xi = poly[i][0], yi = poly[i][1], xj = poly[j][0], yj = poly[j][1];
    if (((yi > py) !== (yj > py)) && (px < (xj - xi) * (py - yi) / ((yj - yi) || 1e-9) + xi)) inside = !inside;
  }}
  return inside;
}}

function _formatTableInspector(t, idx) {{
  const lines = [];
  if (t.has_contact) lines.push('Contact / collision');
  if (t.string_ids) lines.push((t.verified ? 'Verified' : 'Planned')+' strings: '+t.string_ids.join(', ')+' | Subarray: '+t.subarray_id);
  lines.push('Table: ' + (t.name || t.id || ('#' + (idx + 1))));
  if (t.orientation_id !== undefined && t.orientation_id !== null) lines.push('Orientation ID: #' + t.orientation_id);
  const tilt = t.tilt_deg ?? t.tilt, az = t.azimuth_deg ?? t.azimuth;
  if (tilt !== undefined || az !== undefined) lines.push('Tilt / Azim: ' + (tilt ?? '-') + ' deg / ' + (az ?? '-') + ' deg');
  const mods = t.module_count ?? ((t.module_rows && t.module_columns) ? (t.module_rows * t.module_columns) : null);
  if (mods !== null && mods !== undefined) lines.push('Modules: ' + mods);
  if (t.series_modules !== undefined && t.series_modules !== null) lines.push('Series / String: ' + t.series_modules + 'S');
  const mgVal = t.group ?? t.mppt_group;
  if (mgVal !== undefined && mgVal !== null) lines.push('MPPT Cluster: #' + mgVal);
  const shdVal = t.shade ?? t.shadow_loss_pct;
  if (shdVal !== undefined && shdVal !== null) lines.push('Annual Shadow: ' + Number(shdVal).toFixed(2) + '%');
  const grdVal = t.grading_m ?? t.cut_fill_m;
  if (grdVal !== undefined && grdVal !== null) lines.push('Cut/Fill: ' + Number(grdVal).toFixed(2) + ' m');
  const pts = tableCorners(t);
  if (pts.length) {{
    const zAvg = pts.reduce((a, p) => a + (p[2] || 0), 0) / pts.length;
    lines.push('Elevation: ' + zAvg.toFixed(2) + ' m');
  }}
  return lines.join('\\n');
}}

function clearPickedTable() {{
  _pickedTableIdx = -1;
  const box = document.getElementById('tblInspector');
  if (box) box.style.display = 'none';
  render3D();
}}

function _pickTableAtClientPos(el, clientX, clientY) {{
  if (!Array.isArray(sc.tables) || !sc.tables.length) return;
  const rect = el.getBoundingClientRect();
  const px = (clientX - rect.left) * (cv3.width / Math.max(1, rect.width));
  const py = (clientY - rect.top) * (cv3.height / Math.max(1, rect.height));
  let hitIdx = -1, bestDepth = -Infinity;
  for (let i = 0; i < sc.tables.length; i++) {{
    const pts3 = tableCorners(sc.tables[i]);
    if (pts3.length < 3) continue;
    const proj = pts3.map(project);
    if (_pointInPoly2D(px, py, proj)) {{
      const depth = proj.reduce((a, p) => a + p[2], 0) / proj.length;
      if (depth > bestDepth) {{ bestDepth = depth; hitIdx = i; }}
    }}
  }}
  _pickedTableIdx = hitIdx;
  const box = document.getElementById('tblInspector');
  const body = document.getElementById('tblInspectorBody');
  if (hitIdx >= 0 && box && body) {{
    body.textContent = _formatTableInspector(sc.tables[hitIdx], hitIdx);
    box.style.display = 'block';
  }} else if (box) {{
    box.style.display = 'none';
  }}
  render3D();
}}

[cv3, cv3Gl].filter(Boolean).forEach(el => {{
  el.addEventListener('mousedown', e => {{ _downX = e.clientX; _downY = e.clientY; }});
  el.addEventListener('mouseup', e => {{
    if (e.button === 0 && Math.hypot(e.clientX - _downX, e.clientY - _downY) < 5) {{
      _pickTableAtClientPos(el, e.clientX, e.clientY);
    }}
  }});
}});

function renderTableInteractOverlay() {{
  const ov = document.getElementById('view3dOverlay');
  if (!ov || !Array.isArray(sc.tables)) return;
  const octx = ov.getContext('2d');
  if (!octx) return;
  const north = sc.coordinate_audit;
  if (north) {{
    const tip = project([cx+north.true_north_vector_xy[0],cy+north.true_north_vector_xy[1],cz]), mid = project([cx,cy,cz]);
    const dx=tip[0]-mid[0], dy=tip[1]-mid[1], size=Math.hypot(dx,dy)||1;
    octx.save(); octx.translate(65,70); octx.strokeStyle='#22d3ee'; octx.fillStyle='#22d3ee';
    octx.beginPath(); octx.moveTo(0,0); octx.lineTo(30*dx/size,30*dy/size); octx.stroke();
    octx.fillText('True North',32*dx/size-20,32*dy/size); octx.restore();
    document.getElementById('hud3d').textContent += '\\n'+north.input_frame+' -> '+north.scene_frame+' | Applied azimuth: '+(north.applied_azimuth_deg ?? '-')+' deg';
  }}
  const flt = (document.getElementById('selHighlightFilter') || {{ value: '' }}).value;
  if (flt) {{
    const parts = flt.split(':'), kind = parts[0], target = parts[1];
    octx.save();
    octx.strokeStyle = '#f59e0b'; octx.lineWidth = 2.0; octx.fillStyle = 'rgba(245,158,11,0.22)';
    sc.tables.forEach(t => {{
      const val = kind === 'orient' ? t.orientation_id : (t.group ?? t.mppt_group);
      if (val !== undefined && val !== null && String(val) === target) {{
        const ps = tableCorners(t).map(project);
        if (ps.length >= 3) {{
          octx.beginPath(); ps.forEach((p, i) => i ? octx.lineTo(p[0], p[1]) : octx.moveTo(p[0], p[1])); octx.closePath();
          octx.fill(); octx.stroke();
        }}
      }}
    }});
    octx.restore();
  }}
  if (_pickedTableIdx >= 0 && _pickedTableIdx < sc.tables.length) {{
    const ps = tableCorners(sc.tables[_pickedTableIdx]).map(project);
    if (ps.length >= 3) {{
      octx.save();
      octx.strokeStyle = '#22d3ee'; octx.lineWidth = 3.0; octx.fillStyle = 'rgba(34,211,238,0.28)';
      octx.beginPath(); ps.forEach((p, i) => i ? octx.lineTo(p[0], p[1]) : octx.moveTo(p[0], p[1])); octx.closePath();
      octx.fill(); octx.stroke();
      octx.restore();
    }}
  }}
}}
"""

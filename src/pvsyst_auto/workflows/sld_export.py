"""Zero-dependency Electrical Single-Line Diagram (SLD) generator in vector SVG and AC1015 ASCII DXF.

Generates clean IEC/IEEE-style electrical schematics directly from project/variant topology and
``electrical_bom`` metadata: PV Strings -> Combiners (optional) -> Inverters -> LV AC Bus ->
Optional BESS PCS -> MV Step-Up Transformer -> Utility Grid Point of Interconnection (POI).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.scene.dxf_export import DxfWriter

_SLD_DXF_LAYERS: tuple[tuple[str, int, str], ...] = (
    ("0", 7, "CONTINUOUS"),
    ("SLD_PV", 5, "CONTINUOUS"),
    ("SLD_DC", 2, "CONTINUOUS"),
    ("SLD_INVERTER", 3, "CONTINUOUS"),
    ("SLD_AC", 140, "CONTINUOUS"),
    ("SLD_BESS", 6, "CONTINUOUS"),
    ("SLD_GRID", 1, "CONTINUOUS"),
    ("SLD_TEXT", 7, "CONTINUOUS"),
    ("SLD_TITLEBLOCK", 8, "CONTINUOUS"),
)


def _normalize_topology(topology: dict[str, Any], electrical_bom: dict[str, Any] | None = None) -> dict[str, Any]:
    bom_sum = (electrical_bom or {}).get("summary") or {}
    pvs_ac = bom_sum.get("pvsyst_ac_cabling") or {}
    n_strings = int(topology.get("n_strings") or bom_sum.get("n_strings") or 1)
    n_mod_ser = int(topology.get("modules_per_string") or bom_sum.get("modules_per_string") or 20)
    n_inverters = int(topology.get("n_inverters") or bom_sum.get("n_inverters") or 1)
    n_combiners = int(topology.get("n_combiners") if topology.get("n_combiners") is not None else bom_sum.get("n_combiners") or 0)
    dc_kw = float(topology.get("installed_dc_kw") or bom_sum.get("installed_dc_kw") or 0.0)
    ac_kw = float(topology.get("installed_ac_kw") or bom_sum.get("installed_ac_kw") or 0.0)
    inv_ac_kw = float(topology.get("inverter_ac_kw") or (ac_kw / max(1, n_inverters)))
    v_ac = float(topology.get("v_ac_ll_v") or bom_sum.get("v_ac_ll_v") or (800.0 if inv_ac_kw >= 150.0 else 400.0))
    if "has_mv_transformer" in topology:
        has_mv = bool(topology["has_mv_transformer"])
    elif "has_mv_transformer" in bom_sum:
        has_mv = bool(bom_sum["has_mv_transformer"])
    else:
        has_mv = dc_kw >= 500.0
    mv_col = (electrical_bom or {}).get("mv_collection") or {}
    if mv_col.get("mv_voltage_kv") is not None:
        mv_kv = float(mv_col["mv_voltage_kv"])
        has_mv = True
    else:
        mv_kv = float(topology.get("mv_voltage_kv") or bom_sum.get("mv_voltage_kv") or (10.0 if dc_kw < 5000.0 else 35.0))
    hv_raw = topology.get("hv_voltage_kv") if topology.get("hv_voltage_kv") is not None else bom_sum.get("hv_voltage_kv")
    hv_kv = float(hv_raw) if hv_raw is not None else None
    bess_kwh = float(topology.get("bess_kwh") if topology.get("bess_kwh") is not None else (bom_sum.get("bess_kwh") or 0.0))
    bess_pcs_kw = float(topology.get("bess_pcs_kw") if topology.get("bess_pcs_kw") is not None else (bom_sum.get("bess_pcs_kw") or 0.0))
    dc_sec_map = bom_sum.get("dc_cable_by_section_m") or {}
    dc_sec_label = ", ".join(f"{k} ({v:.0f}m)" for k, v in dc_sec_map.items()) if dc_sec_map else "PV1-F 4/6mm2 Cu"
    ac_sec_label = f"{pvs_ac.get('section', 'ISO60228_50')} {pvs_ac.get('metal', 'Copper')} ({bom_sum.get('total_ac_cable_m', 0.0):.0f}m)" if pvs_ac else "AC XLPE Cable"
    mv_sf_cnt = int(mv_col.get("subfield_count") or bom_sum.get("mv_subfield_count") or (1 if has_mv else 0))
    mv_fdr_cnt = int(mv_col.get("feeder_count") or bom_sum.get("mv_feeder_count") or 0)
    mv_cable_m = float(mv_col.get("total_mv_cable_m") or bom_sum.get("total_mv_cable_m") or 0.0)
    mv_loss_pct = float(mv_col.get("mv_loss_pct") or bom_sum.get("mv_loss_pct") or 0.0)
    return {
        "project": str(topology.get("project") or bom_sum.get("project") or "PV System"),
        "module_name": str(topology.get("module_name") or bom_sum.get("module_name") or "PV Module"),
        "inverter_name": str(topology.get("inverter_name") or bom_sum.get("inverter_name") or f"Inverter {inv_ac_kw:.0f}kW"),
        "n_strings": n_strings,
        "modules_per_string": n_mod_ser,
        "n_modules": int(topology.get("n_modules") or bom_sum.get("n_modules") or (n_strings * n_mod_ser)),
        "n_inverters": n_inverters,
        "n_combiners": n_combiners,
        "installed_dc_kw": dc_kw,
        "installed_ac_kw": ac_kw,
        "inverter_ac_kw": inv_ac_kw,
        "v_ac_ll_v": v_ac,
        "v_string_mp_v": float(topology.get("v_string_mp_v") or bom_sum.get("v_string_mp_v") or 800.0),
        "v_string_oc_v": float(topology.get("v_string_oc_v") or bom_sum.get("v_string_oc_v") or 960.0),
        "r_dc_array_mohm": float(bom_sum.get("r_dc_array_mohm") or 0.0),
        "dc_loss_stc_pct": float(bom_sum.get("dc_loss_stc_pct") or 0.0),
        "ac_loss_pct": float(bom_sum.get("ac_loss_pct") or 0.0),
        "dc_cable_label": dc_sec_label,
        "ac_cable_label": ac_sec_label,
        "has_mv_transformer": has_mv,
        "mv_voltage_kv": mv_kv,
        "mv_subfield_count": mv_sf_cnt,
        "mv_feeder_count": mv_fdr_cnt,
        "total_mv_cable_m": mv_cable_m,
        "mv_loss_pct": mv_loss_pct,
        "hv_voltage_kv": hv_kv,
        "bess_kwh": bess_kwh,
        "bess_pcs_kw": bess_pcs_kw,
        "bess_coupling": str(topology.get("bess_coupling") or bom_sum.get("bess_coupling") or "AC-Coupled"),
    }


def render_sld_svg(
    *,
    title: str,
    topology: dict[str, Any],
    electrical_bom: dict[str, Any] | None = None,
) -> str:
    """Render a crisp standalone IEC/IEEE-style Single-Line Diagram SVG string."""
    t = _normalize_topology(topology, electrical_bom)
    w, h = 1160, 560
    esc = _xml_escape
    has_cb = t["n_combiners"] > 0
    has_bess = t["bess_kwh"] > 0.0
    has_mv = t["has_mv_transformer"]

    # Horizontal block centers (left -> right)
    x_pv = 95
    x_cb = 265 if has_cb else None
    x_inv = 440 if has_cb else 340
    x_bus = 640 if has_cb else 580
    x_tx = 830 if has_mv else None
    x_grid = 1030
    y_main = 220

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" font-family="Segoe UI, Arial, sans-serif">',
        '<rect x="0" y="0" width="1160" height="560" fill="#ffffff"/>',
        '<rect x="14" y="14" width="1132" height="532" fill="none" stroke="#1e293b" stroke-width="2"/>',
        # Header bar
        '<rect x="14" y="14" width="1132" height="44" fill="#0f172a"/>',
        f'<text x="30" y="42" fill="#ffffff" font-size="18" font-weight="700">{esc(title)}</text>',
        f'<text x="1130" y="40" fill="#94a3b8" font-size="12" text-anchor="end">{esc(t["project"])} | {t["installed_dc_kw"]:.2f} kWp DC / {t["installed_ac_kw"]:.2f} kW AC</text>',
    ]

    def line(x1: float, y1: float, x2: float, y2: float, color: str = "#1e293b", sw: float = 2.2, dash: str = "") -> None:
        da = f' stroke-dasharray="{dash}"' if dash else ""
        parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{color}" stroke-width="{sw}"{da}/>')

    def box(cx: float, cy: float, bw: float, bh: float, fill: str, stroke: str, label: str, sub1: str, sub2: str = "") -> None:
        x0, y0 = cx - bw / 2, cy - bh / 2
        parts.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="6" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
        parts.append(f'<text x="{cx:.1f}" y="{cy - 10:.1f}" fill="#0f172a" font-size="13" font-weight="700" text-anchor="middle">{esc(label)}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{cy + 9:.1f}" fill="#334155" font-size="11" text-anchor="middle">{esc(sub1)}</text>')
        if sub2:
            parts.append(f'<text x="{cx:.1f}" y="{cy + 25:.1f}" fill="#475569" font-size="10" text-anchor="middle">{esc(sub2)}</text>')

    # 1. PV Array Block
    box(
        x_pv, y_main, 140, 86, "#eff6ff", "#2563eb",
        "PV ARRAY",
        f"{t['n_strings']} str x {t['modules_per_string']} mod",
        f"{t['installed_dc_kw']:.1f} kWp ({t['v_string_mp_v']:.0f}Vmp)",
    )
    # 2. Combiner (optional)
    if has_cb and x_cb is not None:
        line(x_pv + 70, y_main, x_cb - 58, y_main, "#d97706")
        parts.append(f'<text x="{(x_pv + 70 + x_cb - 58) / 2:.1f}" y="{y_main - 8}" fill="#b45309" font-size="10" text-anchor="middle">DC Strings</text>')
        box(
            x_cb, y_main, 116, 76, "#fffbeb", "#d97706",
            "DC COMBINERS",
            f"{t['n_combiners']} units (IP65)",
            "Fuse + Type II SPD",
        )
        line(x_cb + 58, y_main, x_inv - 70, y_main, "#d97706")
        parts.append(f'<text x="{(x_cb + 58 + x_inv - 70) / 2:.1f}" y="{y_main - 8}" fill="#b45309" font-size="10" text-anchor="middle">DC Bus</text>')
    else:
        line(x_pv + 70, y_main, x_inv - 70, y_main, "#d97706")
        parts.append(f'<text x="{(x_pv + 70 + x_inv - 70) / 2:.1f}" y="{y_main - 10}" fill="#b45309" font-size="10" text-anchor="middle">DC {t["dc_loss_stc_pct"]:.2f}% ({t["r_dc_array_mohm"]:.1f} mOhm)</text>')

    # 3. Inverter Bank
    box(
        x_inv, y_main, 140, 86, "#ecfdf5", "#059669",
        f"INVERTERS x{t['n_inverters']}",
        f"{t['inverter_ac_kw']:.0f} kW ea ({t['installed_ac_kw']:.0f} kW)",
        f"DC/AC -> {t['v_ac_ll_v']:.0f}V 3-Ph",
    )
    # DC/AC diagonal divider cue
    line(x_inv - 62, y_main + 36, x_inv - 42, y_main + 24, "#059669", 1.5)

    # 4. AC Collection -> LV Busbar
    line(x_inv + 70, y_main, x_bus, y_main, "#1d4ed8")
    parts.append(f'<text x="{(x_inv + 70 + x_bus) / 2:.1f}" y="{y_main - 10}" fill="#1d4ed8" font-size="10" text-anchor="middle">AC {t["ac_loss_pct"]:.2f}%</text>')
    # Breaker symbol on AC feeder
    bx = (x_inv + 70 + x_bus) / 2
    parts.append(f'<rect x="{bx - 7:.1f}" y="{y_main - 7:.1f}" width="14" height="14" fill="#ffffff" stroke="#1d4ed8" stroke-width="1.8"/>')
    # Vertical LV Busbar
    line(x_bus, y_main - 70, x_bus, y_main + (135 if has_bess else 70), "#0f172a", 4.5)
    lv_bus_lbl = f"SUBFIELD LV BUSES x{t['mv_subfield_count']} ({t['v_ac_ll_v']:.0f}V)" if t.get("mv_subfield_count", 1) > 1 else f"LV AC BUS ({t['v_ac_ll_v']:.0f}V)"
    parts.append(f'<text x="{x_bus:.1f}" y="{y_main - 78:.1f}" fill="#0f172a" font-size="11" font-weight="700" text-anchor="middle">{esc(lv_bus_lbl)}</text>')

    # 5. Optional BESS branch (DC-Coupled on DC bus before Inverter; AC-Coupled on LV AC bus)
    is_dc_bess = has_bess and ("dc" in t["bess_coupling"].lower())
    if has_bess:
        y_bess = y_main + 120
        if is_dc_bess:
            x_dc_tap = (x_cb + 58 + x_inv - 70) / 2 if (has_cb and x_cb is not None) else (x_pv + 70 + x_inv - 70) / 2
            line(x_dc_tap, y_main, x_dc_tap, y_bess, "#7c3aed")
            line(x_dc_tap, y_bess, x_dc_tap + 45, y_bess, "#7c3aed")
            box(
                x_dc_tap + 120, y_bess, 150, 74, "#f5f3ff", "#7c3aed",
                "BESS + DC/DC",
                f"{t['bess_kwh']:.0f} kWh / {t['bess_pcs_kw']:.0f} kW",
                t["bess_coupling"],
            )
        else:
            line(x_bus, y_bess, x_bus + 75, y_bess, "#7c3aed")
            box(
                x_bus + 150, y_bess, 150, 74, "#f5f3ff", "#7c3aed",
                "BESS + PCS",
                f"{t['bess_kwh']:.0f} kWh / {t['bess_pcs_kw']:.0f} kW",
                t["bess_coupling"],
            )

    # 6. Optional MV / MV+HV Step-Up Transformer
    hv_kv = t.get("hv_voltage_kv")
    poi_label = f"{hv_kv:g} kV HV" if (has_mv and hv_kv) else (f"{t['mv_voltage_kv']:g} kV MV" if has_mv else f"{t['v_ac_ll_v']:.0f} V LV")
    if has_mv and x_tx is not None:
        line(x_bus, y_main, x_tx - 38, y_main, "#1d4ed8")
        parts.append(f'<circle cx="{x_tx - 14:.1f}" cy="{y_main:.1f}" r="24" fill="#f8fafc" stroke="#0f172a" stroke-width="2.2"/>')
        parts.append(f'<circle cx="{x_tx + 14:.1f}" cy="{y_main:.1f}" r="24" fill="none" stroke="#dc2626" stroke-width="2.2"/>')
        tx_hdr = (
            f"MV TRANSFORMERS x{t['mv_subfield_count']}"
            if t.get("mv_subfield_count", 1) > 1
            else ("MV/HV TRANSFORMERS" if hv_kv else "MV TRANSFORMER")
        )
        tx_sub = f"{t['v_ac_ll_v'] / 1000.0:.2f} / {t['mv_voltage_kv']:g} / {hv_kv:g} kV" if hv_kv else f"{t['v_ac_ll_v'] / 1000.0:.2f} / {t['mv_voltage_kv']:g} kV"
        if t.get("mv_feeder_count", 0) > 0:
            tx_sub += f" ({t['mv_feeder_count']}F, {t['total_mv_cable_m']:.0f}m, {t['mv_loss_pct']:.2f}%)"
        parts.append(f'<text x="{x_tx:.1f}" y="{y_main - 34:.1f}" fill="#0f172a" font-size="12" font-weight="700" text-anchor="middle">{esc(tx_hdr)}</text>')
        parts.append(f'<text x="{x_tx:.1f}" y="{y_main + 42:.1f}" fill="#334155" font-size="11" text-anchor="middle">{esc(tx_sub)}</text>')
        line(x_tx + 38, y_main, x_grid - 65, y_main, "#dc2626")
        parts.append(f'<text x="{(x_tx + 38 + x_grid - 65) / 2:.1f}" y="{y_main - 10}" fill="#dc2626" font-size="10" text-anchor="middle">{esc(poi_label)}</text>')
    else:
        line(x_bus, y_main, x_grid - 65, y_main, "#1d4ed8")

    # 7. Utility Grid / Point of Interconnection
    box(
        x_grid, y_main, 130, 80, "#fef2f2", "#dc2626",
        "GRID / POI",
        poi_label,
        "Bi-Dir Revenue Meter",
    )

    # Footer / Engineering Schedule Table
    parts.append('<rect x="28" y="420" width="1104" height="112" rx="4" fill="#f8fafc" stroke="#cbd5e1" stroke-width="1.2"/>')
    rows = [
        ("PV Module", f"{t['module_name']} ({t['n_modules']} pcs, {t['n_strings']} str x {t['modules_per_string']})", "DC Cabling", t["dc_cable_label"]),
        ("Inverter", f"{t['inverter_name']} x {t['n_inverters']} ({t['installed_ac_kw']:.1f} kW AC)", "AC Cabling", t["ac_cable_label"]),
        ("DC/AC Ratio", f"{(t['installed_dc_kw'] / t['installed_ac_kw']):.3f}" if t["installed_ac_kw"] > 0 else "N/A", "Ohmic Losses", f"DC {t['dc_loss_stc_pct']:.2f}% ({t['r_dc_array_mohm']:.2f} mOhm) | AC {t['ac_loss_pct']:.2f}%"),
    ]
    for idx, (k1, v1, k2, v2) in enumerate(rows):
        ry = 448 + idx * 32
        parts.append(f'<text x="44" y="{ry}" fill="#0f172a" font-size="11" font-weight="700">{esc(k1)}:</text>')
        parts.append(f'<text x="145" y="{ry}" fill="#334155" font-size="11">{esc(v1)}</text>')
        parts.append(f'<text x="600" y="{ry}" fill="#0f172a" font-size="11" font-weight="700">{esc(k2)}:</text>')
        parts.append(f'<text x="705" y="{ry}" fill="#334155" font-size="11">{esc(v2)}</text>')

    parts.append("</svg>\n")
    return "\n".join(parts)


def render_sld_dxf(
    *,
    title: str,
    topology: dict[str, Any],
    electrical_bom: dict[str, Any] | None = None,
) -> str:
    """Render the same Single-Line Diagram as an AC1015 ASCII DXF vector schematic."""
    t = _normalize_topology(topology, electrical_bom)
    w = DxfWriter(layers=_SLD_DXF_LAYERS)
    has_cb = t["n_combiners"] > 0
    has_bess = t["bess_kwh"] > 0.0
    has_mv = t["has_mv_transformer"]

    # Outer border (schematic units = mm-like schematic space 0..240 x 0..120)
    w.add_lwpolyline("SLD_TITLEBLOCK", [(0.0, 0.0), (240.0, 0.0), (240.0, 120.0), (0.0, 120.0)], closed=True)
    w.add_text("SLD_TEXT", title, 6.0, 111.0, height=3.8)
    w.add_text("SLD_TEXT", f"{t['project']} | {t['installed_dc_kw']:.2f} kWp DC / {t['installed_ac_kw']:.2f} kW AC", 6.0, 105.0, height=2.2)
    w.add_line("SLD_TITLEBLOCK", (0.0, 102.0, 0.0), (240.0, 102.0, 0.0))

    y = 66.0

    def rect(layer: str, cx: float, cy: float, bw: float, bh: float, l1: str, l2: str) -> None:
        w.add_lwpolyline(layer, [(cx - bw / 2, cy - bh / 2), (cx + bw / 2, cy - bh / 2), (cx + bw / 2, cy + bh / 2), (cx - bw / 2, cy + bh / 2)], closed=True)
        w.add_text("SLD_TEXT", l1, cx - bw / 2 + 1.5, cy + 2.0, height=2.1)
        w.add_text("SLD_TEXT", l2, cx - bw / 2 + 1.5, cy - 3.5, height=1.7)

    # PV Array
    rect("SLD_PV", 24.0, y, 32.0, 18.0, "PV ARRAY", f"{t['n_strings']}s x {t['modules_per_string']}m")
    if has_cb:
        w.add_line("SLD_DC", (40.0, y, 0.0), (54.0, y, 0.0))
        rect("SLD_DC", 66.0, y, 24.0, 16.0, "COMBINER", f"{t['n_combiners']} units")
        w.add_line("SLD_DC", (78.0, y, 0.0), (92.0, y, 0.0))
        x_inv = 108.0
    else:
        w.add_line("SLD_DC", (40.0, y, 0.0), (74.0, y, 0.0))
        x_inv = 90.0

    # Inverters
    rect("SLD_INVERTER", x_inv, y, 32.0, 18.0, f"INV x{t['n_inverters']}", f"{t['installed_ac_kw']:.0f} kW AC")
    x_bus = x_inv + 34.0
    w.add_line("SLD_AC", (x_inv + 16.0, y, 0.0), (x_bus, y, 0.0))
    # LV Busbar
    w.add_line("SLD_AC", (x_bus, y - 22.0, 0.0), (x_bus, y + 18.0, 0.0))
    lv_dxf_lbl = f"SF LV BUS x{t['mv_subfield_count']} {t['v_ac_ll_v']:.0f}V" if t.get("mv_subfield_count", 1) > 1 else f"LV BUS {t['v_ac_ll_v']:.0f}V"
    w.add_text("SLD_TEXT", lv_dxf_lbl, x_bus - 8.0, y + 20.0, height=1.8)

    is_dc_bess = has_bess and ("dc" in t["bess_coupling"].lower())
    if has_bess:
        yb = y - 22.0
        if is_dc_bess:
            x_dc = 85.0 if has_cb else 58.0
            w.add_line("SLD_BESS", (x_dc, y, 0.0), (x_dc, yb, 0.0))
            w.add_line("SLD_BESS", (x_dc, yb, 0.0), (x_dc + 12.0, yb, 0.0))
            rect("SLD_BESS", x_dc + 28.0, yb, 32.0, 14.0, "BESS+DCDC", f"{t['bess_kwh']:.0f}kWh/{t['bess_pcs_kw']:.0f}kW")
        else:
            w.add_line("SLD_BESS", (x_bus, yb, 0.0), (x_bus + 16.0, yb, 0.0))
            rect("SLD_BESS", x_bus + 32.0, yb, 32.0, 14.0, "BESS+PCS", f"{t['bess_kwh']:.0f}kWh/{t['bess_pcs_kw']:.0f}kW")

    hv_kv = t.get("hv_voltage_kv")
    if has_mv:
        x_tx = x_bus + 32.0
        w.add_line("SLD_AC", (x_bus, y, 0.0), (x_tx - 9.0, y, 0.0))
        w.add_circle("SLD_AC", x_tx - 3.5, y, 5.5)
        w.add_circle("SLD_GRID", x_tx + 3.5, y, 5.5)
        tx_lbl = (
            f"MV TX x{t['mv_subfield_count']} {t['mv_voltage_kv']:g}kV ({t['mv_feeder_count']}F)"
            if t.get("mv_subfield_count", 1) > 1
            else (f"TX {t['mv_voltage_kv']:g}/{hv_kv:g}kV" if hv_kv else f"MV TX {t['mv_voltage_kv']:g}kV")
        )
        w.add_text("SLD_TEXT", tx_lbl, x_tx - 10.0, y + 8.5, height=1.8)
        w.add_line("SLD_GRID", (x_tx + 9.0, y, 0.0), (204.0, y, 0.0))
    else:
        w.add_line("SLD_AC", (x_bus, y, 0.0), (204.0, y, 0.0))

    poi_txt = f"{hv_kv:g}kV" if (has_mv and hv_kv) else (f"{t['mv_voltage_kv']:g}kV" if has_mv else f"{t['v_ac_ll_v']:.0f}V")
    rect("SLD_GRID", 218.0, y, 28.0, 16.0, "GRID POI", poi_txt)

    # Summary strip
    w.add_line("SLD_TITLEBLOCK", (0.0, 24.0, 0.0), (240.0, 24.0, 0.0))
    w.add_text("SLD_TEXT", f"DC: {t['dc_cable_label']} | Loss {t['dc_loss_stc_pct']:.2f}% ({t['r_dc_array_mohm']:.2f} mOhm)", 6.0, 15.0, height=2.0)
    w.add_text("SLD_TEXT", f"AC: {t['ac_cable_label']} | Loss {t['ac_loss_pct']:.2f}%", 6.0, 7.0, height=2.0)
    return w.to_string()


def export_sld(
    *,
    workspace: Path,
    output_name: str,
    title: str = "Electrical Single-Line Diagram (SLD)",
    topology: dict[str, Any],
    electrical_bom: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Export an Electrical Single-Line Diagram (.svg or .dxf) under workspace/Results/."""
    lower = output_name.strip().lower()
    ext = ".dxf" if lower.endswith(".dxf") else ".svg"
    target = workspace_file(workspace, "Results", safe_filename(output_name, ext), ext)
    if target.exists() and not overwrite:
        raise FileExistsError(f"SLD output already exists: {target.name}; set overwrite=True or use a new filename")

    norm = _normalize_topology(topology, electrical_bom)
    if ext == ".dxf":
        content = render_sld_dxf(title=title, topology=norm, electrical_bom=electrical_bom)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="ascii", errors="replace")
    else:
        content = render_sld_svg(title=title, topology=norm, electrical_bom=electrical_bom)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    return {
        "sld_path": str(target),
        "sld_name": target.name,
        "format": ext.lstrip("."),
        "bytes": target.stat().st_size,
        "topology": {
            "n_strings": norm["n_strings"],
            "modules_per_string": norm["modules_per_string"],
            "n_modules": norm["n_modules"],
            "n_inverters": norm["n_inverters"],
            "n_combiners": norm["n_combiners"],
            "installed_dc_kw": norm["installed_dc_kw"],
            "installed_ac_kw": norm["installed_ac_kw"],
            "has_mv_transformer": norm["has_mv_transformer"],
            "bess_kwh": norm["bess_kwh"],
        },
    }


def maybe_export_report_sld(
    *,
    workspace: Path | None,
    sld_output_name: str | None,
    title: str,
    electrical_bom: dict[str, Any] | None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Optionally export an SLD (.svg or .dxf) alongside generate_report when requested."""
    if not sld_output_name or workspace is None:
        return {}
    bom_sum = (electrical_bom or {}).get("summary") or {}
    res = export_sld(
        workspace=workspace, output_name=sld_output_name, title=f"{title} — SLD",
        topology=bom_sum, electrical_bom=electrical_bom, overwrite=overwrite,
    )
    return {
        "has_sld": True,
        "sld_path": res["sld_path"],
        "sld_name": res["sld_name"],
        "sld_format": res["format"],
        "sld_bytes": res["bytes"],
    }

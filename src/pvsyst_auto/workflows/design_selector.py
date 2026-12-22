"""Greenfield multi-architecture design selector (Sheds vs Single-Axis Tracker vs E-W Dome)."""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._economics_monthly import prepare_calendar
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.review import discover_design_inputs
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.scene.dome import dome_footprint_depth_m
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import polygon_area, usable_rects_for_parcel, validate_exclusion_zones
from pvsyst_auto.scene.reader import plan_ground_polygon_layout, validate_site_polygon
from pvsyst_auto.scene.tracker_layout import plan_tracker_polygon_layout
from pvsyst_auto.weather.acquisition import download_weather
from pvsyst_auto.weather.preparation import prepare_weather
from pvsyst_auto.contracts.outcomes import DesignSelectorResult
from pvsyst_auto.modeling.rank import complete_ranking, prepare_ranking, verified_grid_energy_kwh
from pvsyst_auto.workflows._selector_gate import evaluate_selector_candidate_gate, select_gated_winner
from pvsyst_auto.workflows.design import REMOTE_WEATHER_MODES, simulate_design
from pvsyst_auto.workflows.design_selector_roof import (
    DEFAULT_ROOF_ARCH_COSTS, build_roof_candidate, classify_roof_rejection, default_roof_presets,
    execute_roof_candidate, is_roof_architecture, preflight_roof_candidate,
)
from pvsyst_auto.workflows._selector_report import build_selector_comparison_report
from pvsyst_auto.workflows.utility_validation import _ond_pnom_kw, _pan_physical_fields

DEFAULT_ARCH_COSTS: dict[str, dict[str, float]] = {
    "ground_sheds": {"capex_per_kw_dc": 3200.0, "opex_per_kw_year": 45.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
    "ground_tracker": {"capex_per_kw_dc": 3600.0, "opex_per_kw_year": 58.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
    "ground_dome": {"capex_per_kw_dc": 3050.0, "opex_per_kw_year": 42.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
}
MAX_CANDIDATES = 12


def _normalize_site(workspace: Path, site: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    exclusions = list(site.get("exclusion_zones") or [])
    obstacles = list(site.get("obstacles") or [])
    terrain = copy.deepcopy(site.get("terrain")) if site.get("terrain") is not None else None

    if site.get("site_polygon") is not None:
        poly = validate_site_polygon(site["site_polygon"])
        source_mode = "site_polygon"
    elif site.get("planes") is not None:
        from pvsyst_auto.workflows.design_selector_roof import normalize_multiplane_selector_site
        return normalize_multiplane_selector_site(site, exclusions=exclusions, obstacles=obstacles, terrain=terrain, workspace=workspace)
    elif site.get("dxf_name") is not None:
        parsed = parse_ascii_dxf(
            workspace,
            site["dxf_name"],
            dxf_layers=site.get("dxf_layers"),
            unit_scale=site.get("dxf_unit_scale"),
        )
        poly = validate_site_polygon(parsed["site_polygon"])
        if parsed.get("exclusion_zones"):
            exclusions = [*parsed["exclusion_zones"], *exclusions]
        if parsed.get("obstacles"):
            obstacles = [*parsed["obstacles"], *obstacles]
        if terrain is None and len(parsed.get("terrain_points") or ()) >= 3:
            terrain = {
                "name": f"DXF_{Path(site['dxf_name']).stem}"[:40],
                "points": parsed["terrain_points"],
                "drape_tables": True,
                "follow_slope": True,
            }
        source_mode = "dxf"
    elif site.get("gis_name") is not None:
        from pvsyst_auto.scene.gis_import import apply_gis_to_selector_site
        raw_poly, exclusions, terrain, site, source_mode = apply_gis_to_selector_site(workspace, site, exclusions, terrain, dry_run=dry_run)
        poly = validate_site_polygon(raw_poly)
    elif site.get("site_dimensions_m") is not None:
        dims = site["site_dimensions_m"]
        L, W = float(dims["length_m"]), float(dims["width_m"])
        poly = [[0.0, 0.0], [L, 0.0], [L, W], [0.0, W]]
        source_mode = "site_dimensions_m"
    else:
        area = float(site["site_area_m2"])
        side = math.sqrt(area)
        poly = [[0.0, 0.0], [side, 0.0], [side, side], [0.0, side]]
        source_mode = "site_area_m2"

    excl_norm = validate_exclusion_zones(exclusions) if exclusions else None
    lat = site.get("latitude_deg")
    default_tilt = round(min(38.0, max(12.0, abs(float(lat)) * 0.78)), 1) if lat is not None else 22.0
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    area_m2 = round(polygon_area(poly), 2)
    bbox_w, bbox_d = max(xs) - min(xs), max(ys) - min(ys)
    ux = {round(x, 6) for x in xs}
    uy = {round(y, 6) for y in ys}
    is_rect = len(poly) == 4 and len(ux) == 2 and len(uy) == 2 and abs(bbox_w * bbox_d - polygon_area(poly)) < 1e-3
    setback_m = float(site.get("setback_m", 2.0))
    return {
        "source_mode": source_mode,
        "site_polygon": poly,
        "site_area_m2": area_m2,
        "bbox_width_m": bbox_w,
        "bbox_depth_m": bbox_d,
        "origin_xy": (min(xs), min(ys)),
        "is_rectangle": is_rect,
        "usable_rects": None,
        "setback_m": setback_m,
        "exclusion_zones": excl_norm,
        "obstacles": obstacles or None,
        "terrain": terrain,
        "base_slope_deg": float(site.get("base_slope_deg", 0.0)),
        "default_tilt_deg": default_tilt,
        "gis_warnings": list(site.get("_gis_warnings") or ()),
        "dropped_parcel_count": int(site.get("_gis_dropped_parcels") or 0),
    }


def _default_presets(architectures: list[str], include_density: bool, default_tilt: float) -> list[dict[str, Any]]:
    presets: list[dict[str, Any]] = []
    for arch in architectures:
        if arch == "ground_sheds":
            presets.append({
                "label": "Sheds_Standard", "architecture": "ground_sheds",
                "tilt_deg": default_tilt, "azimuth_deg": 0.0, "gcr": 0.42, "module_rows": 2,
                "module_orientation": "portrait",
            })
            if include_density:
                presets.append({
                    "label": "Sheds_Dense", "architecture": "ground_sheds",
                    "tilt_deg": max(10.0, round(default_tilt - 4.0, 1)), "azimuth_deg": 0.0, "gcr": 0.56,
                    "module_rows": 2, "module_orientation": "portrait",
                })
        elif arch == "ground_tracker":
            presets.append({
                "label": "Tracker_Standard", "architecture": "ground_tracker",
                "azimuth_deg": 0.0, "gcr": 0.40, "module_rows": 1, "backtracking": True,
                "module_orientation": "portrait",
            })
            if include_density:
                presets.append({
                    "label": "Tracker_Wide", "architecture": "ground_tracker",
                    "azimuth_deg": 0.0, "gcr": 0.32, "module_rows": 1, "backtracking": True,
                    "module_orientation": "portrait",
                })
        elif arch == "ground_dome":
            presets.append({
                "label": "Dome_EW", "architecture": "ground_dome",
                "tilt_deg": 10.0, "azimuth_deg": -90.0, "gcr": 0.80, "top_spacing_m": 0.20,
                "module_rows": 1, "module_orientation": "portrait",
            })
        elif is_roof_architecture(arch):
            presets.extend(default_roof_presets([arch], include_density, default_tilt))
    return presets


def _pack_candidate(
    preset: dict[str, Any], *, site_ctx: dict[str, Any], pan_mw: float, pan_ml: float, n_mod_serie: int | None = None
) -> dict[str, Any]:
    arch = preset["architecture"]
    orient = preset.get("module_orientation") or "portrait"
    rows = int(preset.get("module_rows") or (1 if arch in ("ground_tracker", "ground_dome") else 2))
    cell_w, cell_h = (pan_mw, pan_ml) if orient == "portrait" else (pan_ml, pan_mw)
    larg_shed = rows * cell_h + max(0, rows - 1) * 0.02
    gcr = float(preset.get("gcr") or (0.80 if arch == "ground_dome" else (0.40 if arch == "ground_tracker" else 0.42)))

    if arch == "ground_dome":
        tilt = float(preset.get("tilt_deg") if preset.get("tilt_deg") is not None else 10.0)
        azim = float(preset.get("azimuth_deg") if preset.get("azimuth_deg") is not None else -90.0)
        gap = float(preset.get("top_spacing_m") if preset.get("top_spacing_m") is not None else 0.20)
        footprint = dome_footprint_depth_m(larg_shed, tilt, gap)
        pitch = float(preset.get("pitch_m") or round(max(footprint + 0.55, (2.0 * larg_shed) / gcr), 3))
        if pitch <= footprint:
            raise ValueError(f"{preset['label']}: pitch_m ({pitch:.2f} m) must exceed dome footprint ({footprint:.2f} m)")
        layout = plan_ground_polygon_layout(
            site_ctx["site_polygon"], tilt_deg=tilt, azimuth_deg=azim, pitch_m=pitch,
            module_width_m=pan_mw, module_length_m=pan_ml, module_rows=rows, module_orientation=orient,
            setback_m=site_ctx["setback_m"], max_table_columns=preset.get("max_table_columns"),
            base_slope_deg=site_ctx["base_slope_deg"], proj_depth_override_m=footprint,
            exclusion_zones=site_ctx["exclusion_zones"],
        )
        site_modules = 2 * int(layout["total_modules"])
        return {
            "layout": layout, "site_modules": site_modules, "face_mult": 2,
            "tilt_deg": tilt, "azimuth_deg": azim, "pitch_m": pitch, "top_spacing_m": gap,
            "table_depth_m": footprint, "cell_w_m": cell_w, "table_pitch_m": larg_shed,
            "larg_shed_m": larg_shed, "pan_mw": pan_mw, "pan_ml": pan_ml,
            "module_rows": rows, "module_orientation": orient, "gcr_effective": round(layout.get("gcr", gcr), 4),
        }

    if arch == "ground_tracker":
        axis_az = float(preset.get("azimuth_deg") if preset.get("azimuth_deg") is not None else 0.0)
        pitch = float(preset.get("pitch_m") or round(max(larg_shed + 0.8, larg_shed / gcr), 3))
        bt = True if preset.get("backtracking") is None else bool(preset["backtracking"])
        layout = plan_tracker_polygon_layout(
            site_ctx["site_polygon"], axis_azimuth_deg=axis_az, pitch_ew_m=pitch,
            module_width_m=pan_mw, module_length_m=pan_ml, module_rows=rows, module_orientation=orient,
            setback_m=site_ctx["setback_m"], max_table_columns=preset.get("max_table_columns"),
            n_mod_serie=n_mod_serie, exclusion_zones=site_ctx["exclusion_zones"],
        )
        return {
            "layout": layout, "site_modules": int(layout["total_modules"]), "face_mult": 1,
            "tilt_deg": None, "azimuth_deg": axis_az, "pitch_m": pitch, "backtracking": bt,
            "table_depth_m": larg_shed, "cell_w_m": cell_w,
            "larg_shed_m": larg_shed, "pan_mw": pan_mw, "pan_ml": pan_ml,
            "module_rows": rows, "module_orientation": orient, "gcr_effective": round(layout.get("gcr", gcr), 4),
        }

    # ground_sheds
    tilt = float(preset.get("tilt_deg") if preset.get("tilt_deg") is not None else site_ctx["default_tilt_deg"])
    azim = float(preset.get("azimuth_deg") if preset.get("azimuth_deg") is not None else 0.0)
    proj_d = larg_shed * math.cos(math.radians(tilt))
    pitch = float(preset.get("pitch_m") or round(max(proj_d + 0.6, larg_shed / gcr), 3))
    layout = plan_ground_polygon_layout(
        site_ctx["site_polygon"], tilt_deg=tilt, azimuth_deg=azim, pitch_m=pitch,
        module_width_m=pan_mw, module_length_m=pan_ml, module_rows=rows, module_orientation=orient,
        setback_m=site_ctx["setback_m"], max_table_columns=preset.get("max_table_columns"),
        base_slope_deg=site_ctx["base_slope_deg"], exclusion_zones=site_ctx["exclusion_zones"],
    )
    return {
        "layout": layout, "site_modules": int(layout["total_modules"]), "face_mult": 1,
        "tilt_deg": tilt, "azimuth_deg": azim, "pitch_m": pitch,
        "table_depth_m": proj_d, "cell_w_m": cell_w,
        "larg_shed_m": larg_shed, "pan_mw": pan_mw, "pan_ml": pan_ml,
        "module_rows": rows, "module_orientation": orient, "gcr_effective": round(layout.get("gcr", gcr), 4),
    }


def _factor_regular_3d_grid(
    target_per_face: int, *, preferred_rows: int, preferred_cols: int, max_sheds: int,
    usable_row_span_m: float, usable_col_span_m: float, pitch_m: float, table_depth_m: float, cell_w_m: float,
    max_cols: int = 500, tracker_series: int | None = None,
) -> tuple[int, int, int] | None:
    """Factor `target_per_face` into `(sheds, rows, cols)` fitting cleanly within usable parcel bounds and limits."""
    if target_per_face < 1 or max_cols < 1:
        return None
    eff_max_cols = min(500, int(max_cols))
    for rows in (preferred_rows, 1):
        if target_per_face % rows != 0:
            continue
        rem = target_per_face // rows
        col_div = (tracker_series // math.gcd(tracker_series, rows)) if (tracker_series and tracker_series > 0) else 1
        best: tuple[int, int, int, int] | None = None
        for sheds in range(1, min(rem, 1000) + 1):
            if rem % sheds != 0:
                continue
            cols = rem // sheds
            if not (1 <= cols <= eff_max_cols) or (cols % col_div != 0):
                continue
            req_row_span = (sheds - 1) * pitch_m + table_depth_m
            req_col_span = cols * cell_w_m + max(0, cols - 1) * 0.02
            if req_row_span > usable_row_span_m + 1e-6 or req_col_span > usable_col_span_m + 1e-6:
                continue
            score = abs(cols - preferred_cols) + abs(sheds - max_sheds)
            if best is None or score < best[0]:
                best = (score, sheds, rows, cols)
        if best is not None:
            return best[1], best[2], best[3]
    return None


def _build_ground_layout_spec(
    arch: str, *, pack: dict[str, Any], electrical_modules: int, site_ctx: dict[str, Any],
    max_table_columns: int | None, n_mod_serie: int | None = None,
) -> dict[str, Any]:
    """Build ground_layout dict for simulate_design guaranteeing scene_modules == electrical_modules inside parcel bounds."""
    base: dict[str, Any] = {
        "pitch_m": pack["pitch_m"],
        "module_rows": pack["module_rows"],
        "module_orientation": pack["module_orientation"],
        "setback_m": site_ctx["setback_m"],
    }
    if arch != "ground_tracker":
        base["base_slope_deg"] = site_ctx["base_slope_deg"]
    elif site_ctx["base_slope_deg"] != 0.0:
        base["pitch_slope_deg"] = site_ctx["base_slope_deg"]
    if site_ctx["obstacles"] is not None:
        base["obstacles"] = site_ctx["obstacles"]
    if site_ctx["terrain"] is not None:
        base["terrain"] = site_ctx["terrain"]
    if max_table_columns is not None:
        base["max_table_columns"] = max_table_columns
    if arch == "ground_tracker":
        base["axis_azimuth_deg"] = pack["azimuth_deg"]
        base["backtracking"] = pack.get("backtracking", True)
    if arch == "ground_dome":
        base["top_spacing_m"] = pack.get("top_spacing_m", 0.20)

    # 1) Exact match with full polygon layout -> pass real polygon directly!
    if electrical_modules == pack["site_modules"]:
        base["model_mode"] = "3d"
        base["site_polygon"] = site_ctx["site_polygon"]
        if site_ctx["exclusion_zones"] is not None:
            base["exclusion_zones"] = site_ctx["exclusion_zones"]
        return base

    # 2) Regular rectangular 3D grid placed strictly inside a setback-safe, exclusion-free world sub-rectangle
    if site_ctx.get("usable_rects") is None:
        site_ctx["usable_rects"] = usable_rects_for_parcel(
            site_ctx["site_polygon"],
            setback_m=site_ctx["setback_m"],
            exclusions=site_ctx["exclusion_zones"],
            is_rect=site_ctx["is_rectangle"],
            bbox_w=site_ctx["bbox_width_m"],
            bbox_d=site_ctx["bbox_depth_m"],
        )
    per_face = electrical_modules // pack["face_mult"]
    tables = pack["layout"].get("tables") or []
    pref_cols = int(tables[0]["module_columns"]) if tables else 20
    eff_max_cols = min(500, int(max_table_columns)) if max_table_columns is not None else 500
    az_deg = float(pack.get("azimuth_deg") or 0.0)
    az_rad = math.radians(az_deg)
    ox_p, oy_p = site_ctx.get("origin_xy", (0.0, 0.0))
    origin_zero_rect = (
        site_ctx["is_rectangle"] and not site_ctx["exclusion_zones"] and abs(ox_p) < 1e-6 and abs(oy_p) < 1e-6
    )
    usable_rects = site_ctx["usable_rects"] or []
    slope_shift = 0.0
    slope_cos = 1.0
    if arch != "ground_tracker" and site_ctx["base_slope_deg"] != 0.0:
        slope_rad = math.radians(site_ctx["base_slope_deg"])
        slope_cos = max(1e-6, math.cos(slope_rad))
        tilt_rad = math.radians(float(pack.get("tilt_deg") or 0.0))
        slope_shift = abs(float(pack["larg_shed_m"]) * math.sin(tilt_rad) * math.sin(slope_rad))
    for x0, y0, x1, y1 in usable_rects:
        rw, rd = x1 - x0, y1 - y0
        row_along_x = (
            abs(math.cos(az_rad)) >= abs(math.sin(az_rad))
            if arch == "ground_tracker"
            else abs(math.sin(az_rad)) >= abs(math.cos(az_rad))
        )
        usable_row_span, usable_col_span = (rw, rd) if row_along_x else (rd, rw)
        factored = _factor_regular_3d_grid(
            per_face, preferred_rows=pack["module_rows"], preferred_cols=pref_cols, max_sheds=max(1, len(tables)),
            usable_row_span_m=usable_row_span, usable_col_span_m=max(0.0, (usable_col_span - slope_shift) / slope_cos),
            pitch_m=pack["pitch_m"], table_depth_m=pack["table_depth_m"], cell_w_m=pack["cell_w_m"],
            max_cols=eff_max_cols, tracker_series=int(n_mod_serie) if (arch == "ground_tracker" and n_mod_serie) else None,
        )
        if factored is None:
            continue
        sheds, rows, cols = factored
        req_row_span = (sheds - 1) * pack["pitch_m"] + pack["table_depth_m"]
        req_col_span = (cols * pack["cell_w_m"] + max(0, cols - 1) * 0.02) * slope_cos + slope_shift
        span_x, span_y = (req_row_span, req_col_span) if row_along_x else (req_col_span, req_row_span)
        if span_x > rw + 1e-6 or span_y > rd + 1e-6:
            continue
        if not origin_zero_rect:
            sub_x1 = min(x1, x0 + span_x)
            sub_y1 = min(y1, y0 + span_y)
            sub_poly = [[x0, y0], [sub_x1, y0], [sub_x1, sub_y1], [x0, sub_y1]]
            try:
                if arch == "ground_tracker":
                    chk = plan_tracker_polygon_layout(
                        sub_poly, axis_azimuth_deg=az_deg, pitch_ew_m=pack["pitch_m"],
                        module_width_m=pack["pan_mw"], module_length_m=pack["pan_ml"],
                        module_rows=rows, module_orientation=pack["module_orientation"],
                        setback_m=0.0, max_table_columns=cols, n_mod_serie=n_mod_serie,
                        exclusion_zones=site_ctx["exclusion_zones"],
                    )
                else:
                    chk = plan_ground_polygon_layout(
                        sub_poly, tilt_deg=float(pack["tilt_deg"]), azimuth_deg=az_deg, pitch_m=pack["pitch_m"],
                        module_width_m=pack["pan_mw"], module_length_m=pack["pan_ml"],
                        module_rows=rows, module_orientation=pack["module_orientation"],
                        setback_m=0.0, max_table_columns=cols, base_slope_deg=site_ctx["base_slope_deg"],
                        proj_depth_override_m=pack["table_depth_m"] if arch == "ground_dome" else None,
                        exclusion_zones=site_ctx["exclusion_zones"],
                    )
            except ValueError:
                continue
            if int(chk["total_modules"]) != per_face:
                continue
            base["model_mode"] = "3d"
            base["site_polygon"] = sub_poly
            base["setback_m"] = 0.0
            base["module_rows"] = rows
            base["max_table_columns"] = cols
            if site_ctx["exclusion_zones"] is not None:
                base["exclusion_zones"] = site_ctx["exclusion_zones"]
            return base
        base["model_mode"] = "3d"
        base["shed_count"] = sheds
        base["module_rows"] = rows
        base["module_columns"] = cols
        return base

    # 3) For ground_sheds / ground_tracker, unlimited mode stays valid without overflowing polygon bounds
    if arch != "ground_dome":
        base.pop("terrain", None); base.pop("obstacles", None)
        base["model_mode"] = "unlimited"
        base["shed_count"] = max(2, pack["layout"].get("row_count", 10))
        base["module_columns"] = min(eff_max_cols, max(4, pref_cols))
        return base

    # 4) ground_dome always requires 3D; allow 1-row table only when anchored cleanly inside a usable sub-rectangle
    if 1 <= per_face <= eff_max_cols:
        req_col_span = (per_face * pack["cell_w_m"] + max(0, per_face - 1) * 0.02) * slope_cos + slope_shift
        row_along_x = abs(math.sin(az_rad)) >= abs(math.cos(az_rad))
        for x0, y0, x1, y1 in usable_rects:
            rw, rd = x1 - x0, y1 - y0
            usable_row_span, usable_col_span = (rw, rd) if row_along_x else (rd, rw)
            if pack["table_depth_m"] <= usable_row_span + 1e-6 and req_col_span <= usable_col_span + 1e-6:
                span_x, span_y = (pack["table_depth_m"], req_col_span) if row_along_x else (req_col_span, pack["table_depth_m"])
                if not origin_zero_rect:
                    sub_x1, sub_y1 = min(x1, x0 + span_x), min(y1, y0 + span_y)
                    sub_poly = [[x0, y0], [sub_x1, y0], [sub_x1, sub_y1], [x0, sub_y1]]
                    try:
                        chk = plan_ground_polygon_layout(
                            sub_poly, tilt_deg=float(pack["tilt_deg"]), azimuth_deg=az_deg, pitch_m=pack["pitch_m"],
                            module_width_m=pack["pan_mw"], module_length_m=pack["pan_ml"],
                            module_rows=1, module_orientation=pack["module_orientation"],
                            setback_m=0.0, max_table_columns=per_face, base_slope_deg=site_ctx["base_slope_deg"],
                            proj_depth_override_m=pack["table_depth_m"],
                            exclusion_zones=site_ctx["exclusion_zones"],
                        )
                    except ValueError:
                        continue
                    if int(chk["total_modules"]) != per_face:
                        continue
                    base["model_mode"] = "3d"
                    base["site_polygon"] = sub_poly
                    base["setback_m"] = 0.0
                    base["module_rows"] = 1
                    base["max_table_columns"] = per_face
                    if site_ctx["exclusion_zones"] is not None:
                        base["exclusion_zones"] = site_ctx["exclusion_zones"]
                    return base
                base["model_mode"] = "3d"
                base["shed_count"] = 1
                base["module_rows"] = 1
                base["module_columns"] = per_face
                return base
    raise ValueError(f"Downsized dome array ({electrical_modules} modules) cannot fit cleanly into usable 3D parcel bounds")


def _cost_for_candidate(arch: str, dc_kw: float, cost_cfg: dict[str, float]) -> tuple[float, float]:
    capex = float(cost_cfg.get("fixed_capex", 0.0)) + dc_kw * float(cost_cfg["capex_per_kw_dc"])
    opex = dc_kw * float(cost_cfg.get("opex_per_kw_year", 0.0)) + capex * (float(cost_cfg.get("opex_pct_capex", 0.0)) / 100.0)
    return round(capex, 2), round(opex, 2)


from pvsyst_auto.weather.shared import prepare_shared_weather as _prepare_shared_weather


def _link_report_previews(report, *collections):
    names = {item["label"]: item["preview_html_name"] for item in (report or {}).get("candidate_previews", ())}
    for candidates in collections:
        for candidate in candidates:
            if candidate["label"] in names:
                candidate["preview_html_name"] = names[candidate["label"]]


@complete_ranking
def compare_design_options(
    cli, store, *, spec: dict[str, Any], dry_run: bool = True, confirm: bool = False, force_rerun: bool = False, progress: Any = None,
) -> DesignSelectorResult:
    """Compare Sheds, Tracker, and Dome architectures on one parcel under AC, budget, and area constraints."""
    result: dict[str, Any] = {
        "operation": "compare_design_options", "status": "blocked", "dry_run": dry_run,
        "issues": [], "warnings": [], "candidates": [], "rejected_candidates": [],
        "comparison_table": [], "recommended_design": None,
    }
    if type(dry_run) is not bool or type(confirm) is not bool or type(force_rerun) is not bool:
        result["issues"].append("dry_run, confirm, and force_rerun must be strict booleans")
        return result
    if not dry_run and not confirm:
        result["issues"].append("Set dry_run=false and confirm=true together to execute simulations")
        return result

    calendar_cfg = spec.get("calendar")
    if calendar_cfg is not None:
        prepare_calendar(calendar_cfg, spec.get("financial"), spec.get("tariff"), [])

    cad_coverage = None

    def normalize_site(*args, **kwargs):
        nonlocal cad_coverage
        ctx = _normalize_site(*args, **kwargs)
        cad_coverage = ctx.get("cad_coverage")
        return ctx

    try:
        from pvsyst_auto.workflows._design_plan import plan_design_options
        planned = plan_design_options(
            store,
            spec=spec,
            dry_run=dry_run,
            helpers={
                "DEFAULT_ARCH_COSTS": DEFAULT_ARCH_COSTS,
                "MAX_CANDIDATES": MAX_CANDIDATES,
                "_normalize_site": normalize_site,
                "_default_presets": _default_presets,
                "_pack_candidate": _pack_candidate,
                "_build_ground_layout_spec": _build_ground_layout_spec,
                "_cost_for_candidate": _cost_for_candidate,
            },
        )
        result = planned["result"]
        if cad_coverage is not None and "site_summary" in result:
            result["site_summary"]["cad_coverage"] = cad_coverage
        if planned["status"] != "ready":
            return result
        prefix = planned["prefix"]
        year = planned["year"]
        surviving = planned["surviving"]
        rejected = planned["rejected"]

        # Preflight every surviving candidate order-independently so invalid combos are rejected instead of masking valid ones
        if dry_run:
            preflight_ok: list[dict[str, Any]] = []
            last_issues: list[Any] = []
            planned_indices = {}
            for idx, cand in enumerate(surviving, 1):
                planned_indices[cand["label"]] = idx
                c_dry = (
                    preflight_roof_candidate(cli, store, cand, weather=dict(spec["weather"]), allow_window_creation=spec.get("allow_window_creation"))
                    if cand.get("kind") == "roof"
                    else simulate_design(cli, store, spec={**cand["simulate_spec"], "weather": dict(spec["weather"])}, dry_run=True, allow_window_creation=spec.get("allow_window_creation"))
                )
                if c_dry.get("status") in ("ready", "ready_for_weather"):
                    preflight_ok.append({k: v for k, v in cand.items() if k not in ("simulate_spec", "house_request")})
                    for w in c_dry.get("warnings") or ():
                        if w not in result["warnings"]:
                            result["warnings"].append(w)
                else:
                    c_issues = c_dry.get("issues") or ["Candidate dry-run preflight failed"]
                    last_issues = list(c_issues)
                    rejected.append({"label": cand["label"], "architecture": cand["architecture"], "code": "PREFLIGHT_BLOCKED", "reason": str(c_issues)})
            result["candidates"] = preflight_ok
            if not preflight_ok:
                result["status"] = "blocked"
                result["issues"].extend(last_issues or ["All candidate designs failed preflight"])
                return result
            if spec.get("report") is not None:
                result["report"] = build_selector_comparison_report(
                    workspace=store.workspace, store=store, spec=spec,
                    candidates=[dict(c, selector_index=planned_indices[c["label"]]) for c in preflight_ok],
                    gate_result={}, economics=None, dry_run=True)
                _link_report_previews(result["report"], preflight_ok)
            result["status"] = "ready"
            return result
        result["candidates"] = [{k: v for k, v in c.items() if k not in ("simulate_spec", "house_request")} for c in surviving]

        # Execute: prepare shared weather ONCE, simulate all surviving candidates, then rank unified economics.
        shared_weather, w_warnings, w_artifacts = _prepare_shared_weather(
            cli, acquire=download_weather, prepare=prepare_weather, project_prefix=prefix, year=year, weather=spec["weather"],
            allow_window_creation=spec.get("allow_window_creation"),
        )
        result["warnings"].extend(w_warnings)
        result["shared_weather"] = w_artifacts

        from pvsyst_auto.workflows.progress import run_or_resume_design_candidate
        econ_scenarios, sim_by_label, resumed_count = [], {}, 0
        gates_by_label = {}
        for idx_c, c in enumerate(surviving, start=1):
            if progress is not None: progress.report(idx_c - 1, len(surviving) + 1, f"[{idx_c}/{len(surviving)}] Simulating {c['label']} ({c['architecture']})")
            report_cfg = spec.get("report") or {}
            preview_requested = report_cfg.get("include_3d_layout") or report_cfg.get("interactive_3d_name")

            def run_candidate():
                if c.get("kind") == "roof":
                    return execute_roof_candidate(cli, store, c, shared_weather=shared_weather,
                                                  allow_window_creation=spec.get("allow_window_creation"))
                scene = {}
                res = simulate_design(cli, store, spec={**c["simulate_spec"], "weather": shared_weather},
                                      dry_run=False, allow_window_creation=spec.get("allow_window_creation"),
                                      **({"preview_scene_out": scene} if preview_requested else {}))
                scene.pop("_effective_spec", None)
                return {**res, "scene_preview": scene} if scene else res

            sim, was_resumed = run_or_resume_design_candidate(
                store.workspace, cli=cli, store=store, scope="compare_design_options", force_rerun=force_rerun,
                cache_payload={"label": c["label"], "kind": c.get("kind"), "spec": c.get("house_request") if c.get("kind") == "roof" else c.get("simulate_spec"), "weather": shared_weather},
                runner=run_candidate,
                extract_csv=lambda r: ((r.get("artifacts") or {}).get("simulate") or {}).get("csv") if isinstance(r, dict) else None,
            )
            resumed_count += int(was_resumed)
            if sim.get("status") not in ("completed", "needs_review"):
                rejected.append({
                    "label": c["label"], "architecture": c["architecture"], "code": "SIMULATION_FAILED",
                    "reason": str(sim.get("issues") or sim.get("error") or sim.get("status")),
                })
                continue
            metrics = sim.get("metrics") or {}
            y1_kwh = verified_grid_energy_kwh(metrics)
            sim_art = (sim.get("artifacts") or {}).get("simulate") or {}
            csv_path_str = sim_art.get("csv")
            gates_by_label[c["label"]] = evaluate_selector_candidate_gate(
                {**sim, "label": c["label"]}, store=store, project=c["project"],
                variant=sim_art.get("variant") or "VC0", csv_path=Path(csv_path_str) if csv_path_str else None,
            )
            sim_by_label[c["label"]] = {
                **{k: v for k, v in c.items() if k not in ("simulate_spec", "house_request")},
                "sim_status": sim["status"],
                "warnings": sim.get("warnings") or [],
                "year1_energy_kwh": round(y1_kwh, 2),
                "specific_yield_kwh_per_kwp": round(y1_kwh / c["installed_dc_kw"], 2) if c["installed_dc_kw"] > 0 else 0.0,
                "pr_percent": metrics.get("pr_percent"),
                "csv_path": csv_path_str, "variant": sim_art.get("variant") or "VC0",
                "pdf_path": sim_art.get("pdf"),
                "manifest_path": sim_art.get("manifest"), "selector_index": idx_c,
                "house_run_manifest": (sim.get("house_run_manifest") or sim_art.get("house_run_manifest")
                                       or (sim_art.get("manifest") if c.get("kind") == "roof" else None)),
                "layout_preview": (sim.get("layout_preview") or sim.get("scene_preview")
                                   or sim_art.get("layout_preview") or sim_art.get("scene_preview")
                                   or (sim.get("utility_summary") or {}).get("ground_3d_layout")),
            }
            econ_item: dict[str, Any] = {
                "label": c["label"], "installed_dc_kw": c["installed_dc_kw"],
                "capex_total": c["capex_total"], "annual_opex": c["annual_opex"],
            }
            if csv_path_str:
                econ_item["csv_path"] = Path(csv_path_str)
            else:
                econ_item["annual_yield_kwh"] = y1_kwh
            econ_scenarios.append(econ_item)

        if not econ_scenarios:
            result["status"] = "failed"
            result["issues"].append("All surviving candidates failed simulation")
            return result

        rank_by = spec.get("rank_by", "npv")
        econ_rank_arg = rank_by if rank_by in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
        econ = evaluate_economics(
            workspace=store.workspace, scenarios=econ_scenarios,
            financial=spec["financial"], tariff=spec["tariff"], rank_by=econ_rank_arg,
            **({"calendar": calendar_cfg} if calendar_cfg is not None else {}),
        )
        econ_by_lbl = {row["label"]: row["financials"] for row in econ["scenarios"]}

        table_rows: list[dict[str, Any]] = []
        for lbl, info in sim_by_label.items():
            fin = econ_by_lbl[lbl]
            table_rows.append({
                "label": lbl, "architecture": info["architecture"], "project": info["project"],
                "binding_constraint": info["binding_constraint"], "gcr": info["gcr"], "pitch_m": info["pitch_m"],
                "installed_dc_kw": info["installed_dc_kw"], "installed_ac_kw": info["installed_ac_kw"],
                "dc_ac_ratio": info["dc_ac_ratio"], "year1_energy_kwh": info["year1_energy_kwh"],
                "specific_yield_kwh_per_kwp": info["specific_yield_kwh_per_kwp"], "pr_percent": info["pr_percent"],
                "capex_total": info["capex_total"], "annual_opex": info["annual_opex"],
                "lcoe": fin["lcoe"], "npv": fin["npv"], "irr_pct": fin["irr_pct"],
                "simple_payback_years": fin["simple_payback_years"], "discounted_payback_years": fin["discounted_payback_years"],
                **({"calendar_summary": fin["calendar_summary"]} if fin.get("calendar_summary") else {}),
                "year1_net_benefit": fin["year1_net_benefit"], "sim_status": info["sim_status"],
            })

        def _metric_val(row: dict[str, Any]) -> float | None:
            key = {"irr": "irr_pct", "annual_yield_kwh": "year1_energy_kwh", "specific_yield": "specific_yield_kwh_per_kwp"}.get(rank_by, rank_by)
            val = row.get(key)
            return float(val) if (val is not None and math.isfinite(val)) else None

        def _sort_key(row: dict[str, Any]) -> tuple[int, float]:
            val = _metric_val(row)
            if val is None:
                return (1, 0.0)
            return (0, val) if rank_by in ("lcoe", "simple_payback_years") else (0, -val)

        any_defined = any(_metric_val(row) is not None for row in table_rows)
        table_rows.sort(key=_sort_key)
        for rank_idx, row in enumerate(table_rows, start=1):
            row["rank"] = rank_idx if any_defined else None

        best, decision = select_gated_winner(
            table_rows, gates_by_label, rank_by=rank_by, any_defined=any_defined,
        )
        result.update(evidence_gate=decision.to_dict(), numeric_top_design=table_rows[0] if any_defined else None,
                      diagnostic_only=decision.diagnostic_only)
        if decision.top_blocked_by_gate:
            result["warnings"].append(decision.reason)
        if not any_defined:
            result["warnings"].append(f"Metric '{rank_by}' is undefined for all simulated candidates; no winner selected.")
        simulated = {row["label"] for row in table_rows}
        planned_labels = [c["label"] for c in result.get("candidates") or ()]
        unsimulated = list(dict.fromkeys(label for label in [*planned_labels, *(result.get("unverified_labels") or ())]
                                         if label not in simulated))
        comparison_scope = dict(unsimulated_labels=unsimulated, simulated_count=len(table_rows),
                                planned_count=len(planned_labels), top_blocked_by_gate=decision.top_blocked_by_gate)
        report_failed = False
        try:
            report_res = build_selector_comparison_report(
                workspace=store.workspace, store=store, spec=spec,
                candidates=[{**sim_by_label[row["label"]], **row} for row in table_rows],
                gate_result=result["evidence_gate"], economics=econ, dry_run=False, comparison_scope=comparison_scope)
            _link_report_previews(report_res, result["candidates"], table_rows)
        except (ValueError, OSError, KeyError, TypeError, ImportError) as exc:
            report_failed = True
            result["warnings"].append(f"HTML report generation failed: {exc}")
            report_res = {"status": "failed", "issues": [str(exc)]}

        needs_rev = report_failed or decision.top_blocked_by_gate or any(row["sim_status"] == "needs_review" for row in table_rows)
        if progress is not None: progress.report(len(surviving) + 1, len(surviving) + 1, f"Completed comparison ({len(table_rows)} simulated, {resumed_count} resumed)")
        result.update(status="needs_review" if needs_rev else "completed", rank_by=rank_by, resumed_candidates=resumed_count, currency=econ.get("currency"), recommended_design=best, comparison_table=table_rows, economics_summary=econ, report=report_res, rejected_candidates=rejected)
        return result
    except (ValueError, FileNotFoundError, FileExistsError, OSError, KeyError, TypeError) as exc:
        result["issues"].append(str(exc))
        return result

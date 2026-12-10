"""Greenfield multi-architecture design selector (Sheds vs Single-Axis Tracker vs E-W Dome)."""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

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
from pvsyst_auto.workflows._types import DesignSelectorResult
from pvsyst_auto.modeling.rank import complete_ranking, prepare_ranking, verified_grid_energy_kwh
from pvsyst_auto.workflows.design import REMOTE_WEATHER_MODES, simulate_design
from pvsyst_auto.workflows.design_selector_roof import (
    DEFAULT_ROOF_ARCH_COSTS, build_roof_candidate, classify_roof_rejection, default_roof_presets,
    execute_roof_candidate, is_roof_architecture, preflight_roof_candidate,
)
from pvsyst_auto.workflows.report import generate_report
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


def _prepare_shared_weather(
    cli, *, project_prefix: str, year: int, weather: dict[str, Any], allow_window_creation: bool | None = None
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Prepare weather once for all surviving candidates and return existing weather reference."""
    mode = weather["mode"]
    if mode in ("existing", "synthetic_from_site"):
        return dict(weather), [], {"mode": mode, "reused": True}
    warnings: list[str] = []
    sit_name = weather.get("sit_name") or f"{project_prefix}_shared.SIT"
    met_name = weather.get("met_name") or f"{project_prefix}_shared.MET"
    country_code = weather.get("country_code") or ""
    artifacts: dict[str, Any] = {"sit_name": sit_name, "met_name": met_name}
    if mode in REMOTE_WEATHER_MODES:
        suffix = "openmeteo" if mode == "open_meteo" else mode
        csv_name = weather.get("csv_name") or f"{project_prefix}_{suffix}.csv"
        dl_kwargs: dict[str, Any] = dict(
            csv_name=csv_name, year=year, location_id=weather.get("location_id"),
            latitude=weather.get("latitude"), longitude=weather.get("longitude"),
            site_name=weather.get("site_label") or "", altitude=weather.get("altitude"),
            country_code=country_code, timezone_name=weather.get("timezone_name") or "",
            temperature_method=weather.get("temperature_method") or "endpoint_mean",
            strict_dhi=bool(weather.get("strict_dhi", False)), dry_run=False,
        )
        if mode != "open_meteo":
            dl_kwargs["provider"] = {"nasa_power": "nasa_power", "pvgis": "pvgis", "nrel_psm": "nrel_psm"}.get(mode, mode)
        dl = download_weather(cli.workspace, **dl_kwargs)
        if dl.get("status") not in ("downloaded", "prepared", "ready", "needs_review"):
            raise ValueError("Shared weather acquisition failed: " + str(dl.get("issues")))
        csv_name = (dl.get("created_files", {}).get("csv") or {}).get("name") or csv_name
        acq_place = dl.get("location") or dl.get("site") or {}
        if not country_code and isinstance(acq_place, dict) and acq_place.get("country_code"):
            country_code = str(acq_place["country_code"])
        artifacts["download"] = dl.get("artifacts")
        warnings.extend(dl.get("warnings") or ())
    else:
        csv_name = weather["csv_name"]
    prep = prepare_weather(
        cli, csv_name=csv_name, year=year, sit_name=sit_name, met_name=met_name,
        country_code=country_code,
        time_basis=weather.get("time_basis") or "local_standard_interval_start",
        dry_run=False, allow_window_creation=allow_window_creation,
    )
    if prep.get("status") not in ("prepared", "created", "ready", "needs_review"):
        raise ValueError("Shared weather preparation failed: " + str(prep.get("issues")))
    warnings.extend(prep.get("warnings") or ())
    artifacts["prepare"] = prep.get("artifacts")
    manifest_path = (prep.get("artifacts") or {}).get("manifest")
    existing_ref: dict[str, Any] = {"mode": "existing", "sit_name": sit_name, "met_name": met_name}
    if manifest_path:
        existing_ref["weather_manifest_name"] = Path(str(manifest_path)).name
    if weather.get("fetch_horizon") is not None:
        existing_ref["fetch_horizon"] = bool(weather["fetch_horizon"])
    return existing_ref, warnings, artifacts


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

    try:
        prefix = spec["project_prefix"]
        year = int(spec["year"])
        overflow_policy = spec.get("overflow_policy", "cap")
        site_ctx = _normalize_site(store.workspace, spec["site"], dry_run=dry_run)
        result["warnings"].extend(site_ctx.get("gis_warnings") or ())
        result["site_summary"] = {
            "source_mode": site_ctx["source_mode"], "site_area_m2": site_ctx["site_area_m2"], "setback_m": site_ctx["setback_m"],
            "exclusion_count": len(site_ctx["exclusion_zones"] or ()), "obstacle_count": len(site_ctx["obstacles"] or ()),
            **({"dropped_parcel_count": site_ctx["dropped_parcel_count"]} if site_ctx.get("dropped_parcel_count") else {}),
        }

        # Discover module and inverter once
        mod, inv = spec["module"], spec["inverter"]
        disc = discover_design_inputs(
            store,
            pan_name=mod.get("file_name") or "", ond_name=inv.get("file_name") or "",
            module_manufacturer=mod.get("manufacturer") or "", module_model=mod.get("model") or "",
            inverter_manufacturer=inv.get("manufacturer") or "", inverter_model=inv.get("model") or "",
        )
        resolved = disc.get("resolved_components") or disc.get("selected") or {}
        if "PAN" not in resolved or "OND" not in resolved:
            raise ValueError("Could not resolve PAN/OND components: " + str(disc.get("issues")))
        pan_info, ond_info = resolved["PAN"], resolved["OND"]
        pan_name, ond_name = Path(pan_info["name"]).name, Path(ond_info["name"]).name
        pan_fields = _pan_physical_fields(store, pan_info)
        w_vals = pan_fields.get("Width") or pan_fields.get("LargApp") or []
        h_vals = pan_fields.get("Height") or pan_fields.get("LongApp") or []
        pan_mw = float(w_vals[0]) if w_vals else 0.0
        pan_ml = float(h_vals[0]) if h_vals else 0.0
        if not (math.isfinite(pan_mw) and pan_mw > 0 and math.isfinite(pan_ml) and pan_ml > 0):
            raise ValueError(f"Module {pan_name} lacks positive physical Width/Height in .PAN")
        pan_w = float((pan_info["electrical"]["fields"].get("PNom") or {}).get("value") or 0.0)
        if pan_w <= 0:
            raise ValueError(f"Module {pan_name} lacks positive PNom in .PAN")
        ond_ac_kw = _ond_pnom_kw(ond_info["electrical"])

        presets = (
            [dict(c) for c in spec["custom_candidates"]]
            if spec.get("custom_candidates") is not None
            else _default_presets(list(spec.get("architectures") or ["ground_sheds", "ground_tracker", "ground_dome"]),
                                  bool(spec.get("include_density_variants", True)), site_ctx["default_tilt_deg"])
        )
        if not 1 <= len(presets) <= MAX_CANDIDATES:
            raise ValueError(f"Candidate count ({len(presets)}) must lie in 1..{MAX_CANDIDATES}")

        rank_by_val = spec.get("rank_by", "npv")
        econ_rank_arg = rank_by_val if rank_by_val in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
        # Preflight economics/tariff schema up front before dry_run=ready or any simulation starts
        evaluate_economics(
            workspace=store.workspace,
            scenarios=[{
                "label": "Preflight", "installed_dc_kw": 100.0,
                "capex_total": 100000.0, "annual_opex": 1000.0, "annual_yield_kwh": 100000.0,
            }],
            financial=spec["financial"], tariff=spec["tariff"], rank_by=econ_rank_arg,
        )

        arch_costs = {**DEFAULT_ARCH_COSTS, **DEFAULT_ROOF_ARCH_COSTS, **(spec.get("architecture_costs") or {})}
        grid_ac_limit = float(spec["grid_ac_limit_kw"]) if spec.get("grid_ac_limit_kw") is not None else None
        max_budget = float(spec["max_budget"]) if spec.get("max_budget") is not None else None
        auto_cfg = dict(spec.get("auto_sizing") or {})
        auto_max_ratio = float(auto_cfg.get("max_dc_ac_ratio", 1.25))
        auto_min_ratio = float(auto_cfg.get("min_dc_ac_ratio", 0.85))
        allow_asym = bool(auto_cfg.get("allow_asymmetric_mppt", True)) if auto_cfg.get("allow_asymmetric_mppt") is not None else True

        surviving: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []

        for idx_c, preset in enumerate(presets, start=1):
            label, arch = str(preset["label"]).strip(), preset["architecture"]
            cost_cfg = arch_costs[arch]
            if is_roof_architecture(arch):
                try:
                    surviving.append(build_roof_candidate(
                        preset, idx_c=idx_c, prefix=prefix, year=year, site_spec=spec["site"], site_ctx=site_ctx, store=store,
                        pan_name=pan_name, ond_name=ond_name, pan_mw=pan_mw, pan_ml=pan_ml, pan_w=pan_w, ond_ac_kw=ond_ac_kw,
                        cost_cfg=cost_cfg, grid_ac_limit=grid_ac_limit, max_budget=max_budget, overflow_policy=overflow_policy,
                        auto_cfg=auto_cfg, report_language=spec.get("report_language", "en"), losses_cfg=spec.get("losses"),
                        transformers_cfg=spec.get("transformers"), bifacial_cfg=spec.get("bifacial"), weather_mode=spec["weather"].get("mode", "existing"),
                    ))
                except ValueError as exc:
                    rej_code, rej_reason = classify_roof_rejection(str(exc))
                    rejected.append({"label": label, "architecture": arch, "code": rej_code, "reason": rej_reason})
                continue
            try:
                pack = _pack_candidate(preset, site_ctx=site_ctx, pan_mw=pan_mw, pan_ml=pan_ml)
            except ValueError as exc:
                rejected.append({"label": label, "architecture": arch, "code": "INSUFFICIENT_SITE_AREA", "reason": str(exc)})
                continue

            site_max_dc_kw = round(pack["site_modules"] * pan_w / 1000.0, 4)
            if grid_ac_limit is not None:
                max_ac_invs = math.floor((grid_ac_limit + 1e-6) / ond_ac_kw) * ond_ac_kw
                ac_cap_dc_kw = max_ac_invs * auto_max_ratio
            else:
                ac_cap_dc_kw = math.inf
            if max_budget is not None:
                rem_budget = max_budget - float(cost_cfg.get("fixed_capex", 0.0))
                budget_cap_dc_kw = (rem_budget / float(cost_cfg["capex_per_kw_dc"])) if rem_budget > 0 else 0.0
            else:
                budget_cap_dc_kw = math.inf

            if overflow_policy == "reject":
                if grid_ac_limit is not None and site_max_dc_kw > ac_cap_dc_kw + 1e-6:
                    rejected.append({"label": label, "architecture": arch, "code": "EXCEEDS_GRID_AC_LIMIT",
                                     "reason": f"Site DC {site_max_dc_kw:.1f} kWp exceeds whole-inverter grid AC cap {ac_cap_dc_kw:.1f} kWp (limit {grid_ac_limit:.1f} kW)"})
                    continue
                if max_budget is not None and (float(cost_cfg.get("fixed_capex", 0.0)) + site_max_dc_kw * float(cost_cfg["capex_per_kw_dc"])) > max_budget + 1e-6:
                    rejected.append({"label": label, "architecture": arch, "code": "OVER_BUDGET",
                                     "reason": f"Site DC CAPEX exceeds max_budget ({max_budget:,.0f})"})
                    continue

            eff_target_dc = min(site_max_dc_kw, ac_cap_dc_kw, budget_cap_dc_kw)
            if eff_target_dc <= 0:
                code = (
                    "EXCEEDS_GRID_AC_LIMIT" if (grid_ac_limit is not None and ac_cap_dc_kw <= 0)
                    else ("OVER_BUDGET" if max_budget is not None and budget_cap_dc_kw <= 0 else "INSUFFICIENT_SITE_AREA")
                )
                rejected.append({"label": label, "architecture": arch, "code": code, "reason": "No positive capacity within constraints"})
                continue

            binding = "site_area"
            if abs(eff_target_dc - ac_cap_dc_kw) < 1e-6 and ac_cap_dc_kw < site_max_dc_kw - 1e-6:
                binding = "grid_ac_limit"
            if abs(eff_target_dc - budget_cap_dc_kw) < 1e-6 and budget_cap_dc_kw < min(site_max_dc_kw, ac_cap_dc_kw) - 1e-6:
                binding = "budget"

            # Size within discrete inverter / string bounds and verify whole-string tracker & post-sizing caps
            sized = None
            eff_pack = pack
            ground_layout: dict[str, Any] | None = None
            layout_err: str | None = None
            for scale in (1.0, 0.97, 0.94, 0.90, 0.86, 0.82, 0.77, 0.72, 0.66, 0.60, 0.50, 0.42):
                attempt = suggest_sizing(
                    store, pan_name=pan_name, ond_name=ond_name,
                    target_dc_kw=max(0.1, eff_target_dc * scale),
                    voltage_standard=auto_cfg.get("voltage_standard", "IEC"),
                    min_ambient_c=auto_cfg.get("min_ambient_c", -10.0),
                    min_operating_c=auto_cfg.get("min_operating_c", 0.0),
                    max_operating_c=auto_cfg.get("max_operating_c", 65.0),
                    min_dc_ac_ratio=auto_min_ratio, max_dc_ac_ratio=auto_max_ratio,
                    capacity_tolerance_pct=15.0 if scale < 1.0 else float(auto_cfg.get("capacity_tolerance_pct", 10.0)),
                    allow_asymmetric_mppt=(allow_asym and arch != "ground_dome"),
                    require_even_strings=(arch == "ground_dome"),
                )
                if attempt.get("status") != "ready":
                    continue
                rec_try = attempt["recommended"]
                if grid_ac_limit is not None and float(rec_try["installed_ac_kw"]) > grid_ac_limit + 1e-6:
                    continue
                if max_budget is not None:
                    capex_try, _ = _cost_for_candidate(arch, float(rec_try["installed_dc_kw"]), cost_cfg)
                    if capex_try > max_budget + 1e-6:
                        continue
                pack_try = pack
                if arch == "ground_tracker":
                    try:
                        pack_try = _pack_candidate(
                            preset, site_ctx=site_ctx, pan_mw=pan_mw, pan_ml=pan_ml,
                            n_mod_serie=int(rec_try["series_modules"]),
                        )
                    except ValueError:
                        continue
                if int(rec_try["module_count"]) > pack_try["site_modules"]:
                    continue
                try:
                    layout_try = _build_ground_layout_spec(
                        arch, pack=pack_try, electrical_modules=int(rec_try["module_count"]),
                        site_ctx=site_ctx, max_table_columns=preset.get("max_table_columns"),
                        n_mod_serie=int(rec_try["series_modules"]),
                    )
                except ValueError as exc:
                    layout_err = str(exc)
                    continue
                sized = attempt
                eff_pack = pack_try
                ground_layout = layout_try
                break

            if sized is None or ground_layout is None:
                code = "EXCEEDS_GRID_AC_LIMIT" if grid_ac_limit is not None and ond_ac_kw > grid_ac_limit else (
                    "OVER_BUDGET" if max_budget is not None else "INSUFFICIENT_SITE_AREA"
                )
                rejected.append({"label": label, "architecture": arch, "code": code,
                                 "reason": layout_err or f"No discrete string/inverter sizing satisfies constraints (target={eff_target_dc:.1f} kWp)"})
                continue

            rec = sized["recommended"]
            dc_kw = float(rec["installed_dc_kw"])
            ac_kw = float(rec["installed_ac_kw"])
            ratio_rec = float(rec["dc_ac_ratio"])
            capex_total, annual_opex = _cost_for_candidate(arch, dc_kw, cost_cfg)
            slug = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in label)
            proj_name = f"{prefix}_{idx_c:02d}_{slug}.PRJ"
            pinned_cap = {
                **sized["capacity"],
                "target_dc_kw": dc_kw,
                "capacity_tolerance_pct": 0.01,
                "min_dc_ac_ratio": round(max(0.5, ratio_rec - 0.002), 4),
                "max_dc_ac_ratio": round(min(3.0, ratio_rec + 0.002), 4),
            }
            cand_spec: dict[str, Any] = {
                "scope": arch, "new_project": proj_name, "year": year, "target_dc_kw": dc_kw,
                "sizing_mode": "strict", "capacity": pinned_cap, "module": mod, "inverter": inv,
                "ground_layout": ground_layout, "report_language": spec.get("report_language", "en"),
                **({"shade_aware_mppt": True, **({"shade_mppt_groups": spec["shade_mppt_groups"]} if spec.get("shade_mppt_groups") else {})} if spec.get("shade_aware_mppt") else {}),
            }
            if eff_pack.get("tilt_deg") is not None:
                cand_spec["tilt"] = eff_pack["tilt_deg"]
            if eff_pack.get("azimuth_deg") is not None:
                cand_spec["azimuth"] = eff_pack["azimuth_deg"]
            for opt in ("bifacial", "transformers", "losses"):
                if spec.get(opt) is not None:
                    cand_spec[opt] = spec[opt]
            surviving.append({
                "label": label, "architecture": arch, "project": proj_name,
                "binding_constraint": binding, "site_max_dc_kw": site_max_dc_kw,
                "site_max_modules": eff_pack["site_modules"], "gcr": eff_pack["gcr_effective"], "pitch_m": eff_pack["pitch_m"],
                "installed_dc_kw": dc_kw, "installed_ac_kw": ac_kw, "dc_ac_ratio": ratio_rec,
                "module_count": int(rec["module_count"]), "inverter_count": int(rec["inverter_count"]),
                "capex_total": capex_total, "annual_opex": annual_opex, "simulate_spec": cand_spec,
            })

        result["rejected_candidates"] = rejected
        if not surviving:
            result["candidates"] = []
            result["status"] = "blocked"
            result["issues"].append("All candidate designs were rejected or exceeded site/AC/budget constraints")
            return result
        surviving = prepare_ranking(result, surviving, spec, workspace=store.workspace)

        # Preflight every surviving candidate order-independently so invalid combos are rejected instead of masking valid ones
        if dry_run:
            preflight_ok: list[dict[str, Any]] = []
            last_issues: list[Any] = []
            for cand in surviving:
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
            result["status"] = "ready"
            return result
        result["candidates"] = [{k: v for k, v in c.items() if k not in ("simulate_spec", "house_request")} for c in surviving]

        # Execute: prepare shared weather ONCE, simulate all surviving candidates, then rank unified economics.
        shared_weather, w_warnings, w_artifacts = _prepare_shared_weather(
            cli, project_prefix=prefix, year=year, weather=spec["weather"],
            allow_window_creation=spec.get("allow_window_creation"),
        )
        result["warnings"].extend(w_warnings)
        result["shared_weather"] = w_artifacts

        from pvsyst_auto.workflows._progress_checkpoint import run_or_resume_design_candidate
        econ_scenarios, sim_by_label, resumed_count = [], {}, 0
        for idx_c, c in enumerate(surviving, start=1):
            if progress is not None: progress.report(idx_c - 1, len(surviving) + 1, f"[{idx_c}/{len(surviving)}] Simulating {c['label']} ({c['architecture']})")
            sim, was_resumed = run_or_resume_design_candidate(
                store.workspace, scope="compare_design_options", force_rerun=force_rerun,
                cache_payload={"label": c["label"], "kind": c.get("kind"), "spec": c.get("house_request") if c.get("kind") == "roof" else c.get("simulate_spec"), "weather": shared_weather},
                runner=(lambda _c=c: execute_roof_candidate(cli, store, _c, shared_weather=shared_weather, allow_window_creation=spec.get("allow_window_creation")) if _c.get("kind") == "roof" else simulate_design(cli, store, spec={**_c["simulate_spec"], "weather": shared_weather}, dry_run=False, allow_window_creation=spec.get("allow_window_creation"))),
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
            sim_by_label[c["label"]] = {
                **{k: v for k, v in c.items() if k not in ("simulate_spec", "house_request")},
                "sim_status": sim["status"],
                "warnings": sim.get("warnings") or [],
                "year1_energy_kwh": round(y1_kwh, 2),
                "specific_yield_kwh_per_kwp": round(y1_kwh / c["installed_dc_kw"], 2) if c["installed_dc_kw"] > 0 else 0.0,
                "pr_percent": metrics.get("pr_percent"),
                "csv_path": csv_path_str, "variant": sim_art.get("variant") or "VC0",
                "pdf_path": sim_art.get("pdf"),
                "manifest_path": sim_art.get("manifest"),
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

        best = table_rows[0] if any_defined else None
        if not any_defined:
            result["warnings"].append(f"Metric '{rank_by}' is undefined for all simulated candidates; no winner selected.")
        report_res = None
        report_failed = False
        if spec.get("report") is not None:
            rep = spec["report"]
            out_name = rep.get("output_name") or f"{prefix}_design_comparison.html"
            rep_scenarios = [
                {
                    "label": row["label"], "csv_name": Path(sim_by_label[row["label"]]["csv_path"]).name,
                    "project": row["project"], "variant": sim_by_label[row["label"]].get("variant") or "VC0", "installed_dc_kw": row["installed_dc_kw"],
                    "capex_total": row["capex_total"], "annual_opex": row["annual_opex"],
                }
                for row in table_rows if sim_by_label[row["label"]].get("csv_path")
            ]
            if rep_scenarios:
                try:
                    report_res = generate_report(
                        workspace=store.workspace, store=store, output_name=out_name,
                        title=rep.get("title") or f"Greenfield Architecture Comparison ({prefix})",
                        scenarios=rep_scenarios, financial=spec["financial"], tariff=spec["tariff"],
                        language=rep.get("language", spec.get("report_language", "en")),
                        plotlyjs=rep.get("plotlyjs", "cdn"), rank_by=rank_by,
                        overwrite=bool(rep.get("overwrite", False)), dry_run=False,
                        excel_output_name=rep.get("excel_output_name"),
                    )
                except (ValueError, FileExistsError, FileNotFoundError, OSError, KeyError, TypeError) as rep_exc:
                    report_failed = True
                    result["warnings"].append(f"HTML report generation failed: {rep_exc}")
                    report_res = {"status": "failed", "issues": [str(rep_exc)]}

        needs_rev = report_failed or any(row["sim_status"] == "needs_review" for row in table_rows)
        if progress is not None: progress.report(len(surviving) + 1, len(surviving) + 1, f"Completed comparison ({len(table_rows)} simulated, {resumed_count} resumed)")
        result.update(status="needs_review" if needs_rev else "completed", rank_by=rank_by, resumed_candidates=resumed_count, currency=econ.get("currency"), recommended_design=best, comparison_table=table_rows, economics_summary=econ, report=report_res, rejected_candidates=rejected)
        return result
    except (ValueError, FileNotFoundError, FileExistsError, OSError, KeyError, TypeError) as exc:
        result["issues"].append(str(exc))
        return result

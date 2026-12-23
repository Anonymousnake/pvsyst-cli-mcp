"""Rooftop multi-architecture candidate planning & execution helpers for design_selector."""
from __future__ import annotations

import copy
import math
import re
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.scene.exclusions import validate_exclusion_zones
from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.scene.roof_geometry import net_polygon_area_2d
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.validation import finite_number
from pvsyst_auto.workflows.house_auto import (
    allocate_roof_subarrays, electrical_max_parallel_per_mppt, read_ond_electrical_limits, verify_roof_circuit,
)

ROOF_ARCHITECTURES = ("roof_flat_tilted", "roof_flat_dome", "roof_flush")

DEFAULT_ROOF_ARCH_COSTS: dict[str, dict[str, float]] = {
    "roof_flat_tilted": {"capex_per_kw_dc": 3300.0, "opex_per_kw_year": 48.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
    "roof_flat_dome": {"capex_per_kw_dc": 3150.0, "opex_per_kw_year": 45.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
    "roof_flush": {"capex_per_kw_dc": 2950.0, "opex_per_kw_year": 42.0, "opex_pct_capex": 0.0, "fixed_capex": 0.0},
}


def normalize_multiplane_selector_site(
    site: dict,
    *,
    exclusions: list,
    obstacles: list,
    terrain: dict | None,
    workspace: Path | None = None,
) -> dict:
    """Describe the roof parcel without imposing any candidate's mounting mode.

    DXF layer binding is deliberately performed before any polygon or gable
    validation.  The resolver returns deep-copied plane specs and a sanitized
    coverage record, so no host path can escape into selector results.
    """
    planes = copy.deepcopy(site.get("planes"))
    if not isinstance(planes, list) or not 2 <= len(planes) <= 8:
        raise ValueError("site.planes requires 2..8 named roof planes")

    # Keep this call here, before polygon validation.  In particular, a
    # dxf_layer without dxf_name and a dxf_name without a workspace must fail
    # closed instead of silently falling back to dimensions/polygons.
    cad_coverage = None
    dxf_obstacles, dxf_exclusions = [], []
    has_dxf_layer = any(isinstance(p, dict) and p.get("dxf_layer") is not None for p in planes)
    if site.get("dxf_name") is not None and not has_dxf_layer:
        raise ValueError("site.dxf_name with site.planes requires at least one plane with dxf_layer")
    has_dxf_binding = site.get("dxf_name") is not None or has_dxf_layer
    if has_dxf_binding:
        from pvsyst_auto.scene._roof_dxf_planes import (
            resolve_dxf_multiplane_bundle, resolve_dxf_plane_specs,
        )

        dxf_cfg = {
            "planes": planes,
            "dxf_name": site.get("dxf_name"),
            "dxf_unit_scale": site.get("dxf_unit_scale"),
            "dxf_layers": site.get("dxf_layers"),
        }
        if site.get("dxf_layers") is not None:
            planes, dxf_obstacles, dxf_exclusions, cad_coverage = resolve_dxf_multiplane_bundle(
                workspace, dxf_cfg,
            )
        else:
            planes, cad_coverage = resolve_dxf_plane_specs(workspace, dxf_cfg)
        if dxf_exclusions:
            for plane in planes:
                plane["exclusion_zones"] = [
                    *(plane.get("exclusion_zones") or ()), *copy.deepcopy(dxf_exclusions)
                ]

    axis = site.get("gable_ridge_axis")
    if axis is not None:
        if axis not in ("x", "y") or len(planes) != 2:
            raise ValueError("gable_ridge_axis must be x or y and requires exactly two roof planes")
        # Validate the resolved geometry, never the pre-bind dxf_layer specs.
        # This is intentionally before per-plane polygon validation to keep the
        # gable gate identical to native multi-plane planning.
        from pvsyst_auto.scene._roof_planes import prepare_planes

        prepare_planes(
            {"mode": "roof_flush", "planes": copy.deepcopy(planes), "gable_ridge_axis": axis},
            None,
            workspace=workspace,
        )

    shared = validate_exclusion_zones(exclusions) if exclusions else []
    if dxf_exclusions:
        shared = [*dxf_exclusions, *shared]
    combined_obstacles = [*dxf_obstacles, *(obstacles or ())]
    if len(combined_obstacles) > 64:
        raise ValueError("Combined DXF and inline obstacles exceed 64")
    names, shapes = set(), []
    for plane in planes:
        if not isinstance(plane, dict) or not isinstance(plane.get("name"), str):
            raise ValueError("Each roof plane requires a name")
        name = re.sub(r"[^A-Za-z0-9_]+", "_", plane["name"]).strip("_").casefold()
        if not name or len(name) > 64 or name in names:
            raise ValueError("Roof plane names must be nonempty and unique after sanitizing")
        names.add(name)
        height = finite_number(plane.get("eave_height_m", 4.0), "eave_height_m", positive=True)
        poly = plane.get("roof_polygon")
        length, width = plane.get("length_m"), plane.get("width_m")
        origin = plane.get("origin_xy_m")
        if plane.get("roof_mesh") is not None:
            raise ValueError("Selector roof planes need a polygon or dimensions, not roof_mesh")
        if poly is not None:
            if length is not None or width is not None or origin is not None:
                raise ValueError("Choose roof_polygon or length_m/width_m with optional origin_xy_m")
        else:
            length = finite_number(length, "length_m", positive=True)
            width = finite_number(width, "width_m", positive=True)
            if origin is None:
                origin = [0.0, 0.0]
            if not isinstance(origin, (list, tuple)) or len(origin) != 2:
                raise ValueError("origin_xy_m must be a coordinate pair")
            x, y = (finite_number(v, "origin_xy_m") for v in origin)
            poly = [[x, y], [x + length, y], [x + length, y + width], [x, y + width]]
        local = validate_exclusion_zones(plane["exclusion_zones"]) if plane.get("exclusion_zones") else []
        poly = validate_site_polygon(poly)
        tilt = finite_number(plane.get("roof_tilt_deg") or 0.0, "roof_tilt_deg", minimum=0, maximum=60)
        # Plane height is a true 3-D slope. Azimuth is measured in the same
        # XY convention as the planner: projection = x*sin(az) + y*cos(az).
        azimuth = finite_number(plane.get("roof_azimuth_deg") or 0.0, "roof_azimuth_deg")
        az = math.radians(azimuth)
        min_proj = min(x * math.sin(az) + y * math.cos(az) for x, y in poly)
        intercept = height - min_proj * math.tan(math.radians(tilt))
        shapes.append((poly, intercept, [*local, *shared]))

    points = [point for poly, _, _ in shapes for point in poly]
    xs, ys = zip(*points)
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    area = sum(
        net_polygon_area_2d(poly, cuts + [p for p, other, _ in shapes if other > intercept])
        for poly, intercept, cuts in shapes
    )
    lat = site.get("latitude_deg")
    result = {
        **({"gable_ridge_axis": axis} if axis is not None else {}),
        "source_mode": "dxf_planes" if cad_coverage is not None else "planes",
        "planes": planes,
        "site_area_m2": round(area, 2),
        "site_polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
        "bbox_width_m": x1 - x0,
        "bbox_depth_m": y1 - y0,
        "origin_xy": (x0, y0),
        "is_rectangle": False,
        "usable_rects": None,
        "setback_m": float(site.get("setback_m", 2.0)),
        "exclusion_zones": shared or None,
        "obstacles": copy.deepcopy(combined_obstacles) or None,
        "terrain": copy.deepcopy(terrain),
        "base_slope_deg": float(site.get("base_slope_deg", 0.0)),
        "default_tilt_deg": round(min(38.0, max(12.0, abs(float(lat)) * 0.78)), 1) if lat is not None else 22.0,
        "gis_warnings": [],
        "dropped_parcel_count": 0,
    }
    if cad_coverage is not None:
        result["cad_coverage"] = copy.deepcopy(cad_coverage)
    return result

def is_roof_architecture(arch: str) -> bool:
    return arch in ROOF_ARCHITECTURES


def classify_roof_rejection(reason: str) -> tuple[str, str]:
    """Preserve structured EXCEEDS_GRID_AC_LIMIT / OVER_BUDGET / UNSUPPORTED_OPTION codes."""
    for code in ("EXCEEDS_GRID_AC_LIMIT", "OVER_BUDGET", "UNSUPPORTED_OPTION", "INSUFFICIENT_SITE_AREA"):
        prefix = f"{code}: "
        if reason.startswith(prefix):
            return code, reason[len(prefix):]
    return "INSUFFICIENT_SITE_AREA", reason


def _roof_loss_overrides(
    losses_cfg: dict[str, Any] | None,
    transformers_cfg: dict[str, Any] | None,
    bifacial_cfg: dict[str, Any] | None,
    weather_mode: str,
) -> dict[str, Any]:
    if weather_mode == "synthetic_from_site":
        raise ValueError(
            "UNSUPPORTED_OPTION: Rooftop comparison architectures require explicit/CSV/remote hourly meteo "
            "(weather.mode='synthetic_from_site' omits .MET needed by 3D house synthesis)"
        )
    if transformers_cfg is not None:
        raise ValueError("UNSUPPORTED_OPTION: Rooftop comparison architectures do not support transformers overrides")
    if bifacial_cfg is not None:
        raise ValueError("UNSUPPORTED_OPTION: Rooftop comparison architectures do not support bifacial overrides")
    out: dict[str, Any] = {}
    if losses_cfg:
        if losses_cfg.get("UFactor") is not None or losses_cfg.get("ageing") is not None:
            raise ValueError(
                "UNSUPPORTED_OPTION: Rooftop comparison architectures support LIDLoss, PMismMPP, and ModuleQualityLoss "
                "(UFactor/ageing are unsupported)"
            )
        mapping = {"LIDLoss": "lid_loss", "PMismMPP": "pmism_mpp", "ModuleQualityLoss": "module_quality_loss"}
        for src_k, dst_k in mapping.items():
            if losses_cfg.get(src_k) is not None:
                out[dst_k] = losses_cfg[src_k]
    return out


def default_roof_presets(architectures: list[str], include_density: bool, default_tilt: float) -> list[dict[str, Any]]:
    presets: list[dict[str, Any]] = []
    for arch in architectures:
        if arch == "roof_flat_tilted":
            presets.append({
                "label": "Roof_South_Tilted",
                "architecture": "roof_flat_tilted",
                "tilt_deg": min(25.0, max(10.0, round(default_tilt * 0.7, 1))),
                "azimuth_deg": 0.0,
                "gcr": 0.55,
                "module_orientation": "portrait",
            })
            if include_density:
                presets.append({
                    "label": "Roof_South_Compact",
                    "architecture": "roof_flat_tilted",
                    "tilt_deg": 10.0,
                    "azimuth_deg": 0.0,
                    "gcr": 0.70,
                    "module_orientation": "portrait",
                })
        elif arch == "roof_flat_dome":
            presets.append({
                "label": "Roof_EW_Dome",
                "architecture": "roof_flat_dome",
                "tilt_deg": 10.0,
                "azimuth_deg": 0.0,
                "gcr": 0.80,
                "top_spacing_m": 0.20,
                "module_orientation": "portrait",
            })
        elif arch == "roof_flush":
            presets.append({
                "label": "Roof_Flush",
                "architecture": "roof_flush",
                "azimuth_deg": 0.0,
                "module_orientation": "portrait",
            })
    return presets


def _gable_targets(max_plan: dict, strings: int, series: int):
    """Try whole-string splits in order of proximity to the packed face proportions."""
    # The capacity pass may have used a different series length from this sizing.
    modules = {s["orientation_id"]: s["n_string_ch"] * s["n_mod_serie"] for s in max_plan["subarrays"]}
    a, b = modules[1] // series, modules[2] // series
    lo, hi = max(1, strings - b), min(strings - 1, a)
    if a == b:
        lo, hi = max(lo, strings // 2), min(hi, (strings + 1) // 2)
    for k in sorted(range(lo, hi + 1), key=lambda k: abs(k * (a + b) - strings * a)):
        yield {1: k * series, 2: (strings - k) * series}


def _flush_targets(subarrays: list[dict], strings: int, series: int) -> dict[int, int] | None:
    """Allocate whole strings without exceeding any packed orientation's module capacity."""
    modules: dict[int, int] = {}
    for sub in subarrays:
        oid = int(sub["orientation_id"])
        modules[oid] = modules.get(oid, 0) + int(sub["n_mod_serie"]) * int(sub["n_string_ch"])
    caps = {oid: n // series for oid, n in modules.items()}
    if not caps or min(caps.values()) < 1 or not len(caps) <= strings <= sum(caps.values()):
        return None
    remaining = strings - len(caps)
    spare = sum(caps.values()) - len(caps)
    parts = {oid: divmod(remaining * (cap - 1), spare) if spare else (0, 0)
             for oid, cap in caps.items()}
    seats = {oid: 1 + whole for oid, (whole, _) in parts.items()}
    for oid in sorted(caps, key=lambda oid: (-parts[oid][1], oid))[:strings - sum(seats.values())]:
        seats[oid] += 1
    return {oid: n * series for oid, n in seats.items()}


def build_roof_candidate(
    preset: dict[str, Any],
    *,
    idx_c: int,
    prefix: str,
    year: int,
    site_spec: dict[str, Any],
    site_ctx: dict[str, Any],
    store,
    pan_name: str,
    ond_name: str,
    pan_mw: float,
    pan_ml: float,
    pan_w: float,
    ond_ac_kw: float,
    cost_cfg: dict[str, float],
    grid_ac_limit: float | None,
    max_budget: float | None,
    overflow_policy: str,
    auto_cfg: dict[str, Any],
    report_language: str,
    losses_cfg: dict[str, Any] | None = None,
    transformers_cfg: dict[str, Any] | None = None,
    bifacial_cfg: dict[str, Any] | None = None,
    weather_mode: str = "existing",
) -> dict[str, Any]:
    """Pack, size, and construct a house_task execution spec for one rooftop candidate."""
    arch = preset["architecture"]
    label = str(preset["label"]).strip()
    loss_overrides = _roof_loss_overrides(losses_cfg, transformers_cfg, bifacial_cfg, weather_mode)
    inv_limits = read_ond_electrical_limits(store.components, ond_name) or {
        "pnom_ac_kw": ond_ac_kw, "nb_mppt": 1, "nb_inputs": 1, "max_parallel_per_mppt": 1,
    }
    orient = preset.get("module_orientation") or "portrait"
    mod_geom = {"name": pan_name, "nom_power": pan_w, "width_m": pan_mw, "length_m": pan_ml, "depth_m": 0.035}

    from dataclasses import asdict
    from pvsyst_auto.engineering._sizing_basis import sizing_basis
    basis = sizing_basis(auto_cfg.get("electrical_basis"), auto_cfg.get("voltage_standard", "IEC"),
                         auto_cfg.get("min_ambient_c", -10), auto_cfg.get("min_operating_c", 0),
                         auto_cfg.get("max_operating_c", 65))
    # Initial sizing pass anchored to 1 inverter to validate component voltage limits & string length NModSerie
    probe_sizing = suggest_sizing(
        store,
        pan_name=pan_name,
        ond_name=ond_name,
        target_dc_kw=round(max(1.0, ond_ac_kw * 1.05), 2),
        electrical_basis=basis,
        min_dc_ac_ratio=0.5,
        max_dc_ac_ratio=1.6,
        capacity_tolerance_pct=20.0,
        allow_asymmetric_mppt=True,
        require_even_strings=(arch == "roof_flat_dome"),
    )
    if probe_sizing.get("status") != "ready":
        raise ValueError(f"{label}: could not determine valid series string length: {probe_sizing.get('issues')}")
    n_mod_serie = int(probe_sizing["recommended"]["series_modules"])
    eff_max_parallel = electrical_max_parallel_per_mppt(
        probe_sizing,
        inv_limits["max_parallel_per_mppt"],
        external_combiner_capable=bool(inv_limits.get("external_combiner_capable")),
    )

    if site_ctx.get("planes") is not None:
        from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout

        planner = plan_multiplane_roof_auto_layout
        planes = copy.deepcopy(site_ctx["planes"])
        # Flat tilted and dome architectures require flat co-oriented roof planes;
        # sloped or multi-orientation roofs are supported only under roof_flush.
        has_slope = any(abs(float(p.get("roof_tilt_deg") or 0)) > 1e-6 for p in planes)
        az0 = float(planes[0].get("roof_azimuth_deg") or 0.0)
        has_multi_az = any(
            abs((float(p.get("roof_azimuth_deg") or 0.0) - az0 + 180.0) % 360.0 - 180.0) > 0.5
            for p in planes[1:]
        )
        if arch != "roof_flush" and (
            has_slope or has_multi_az or site_ctx.get("gable_ridge_axis") is not None
        ):
            raise ValueError(f"UNSUPPORTED_OPTION: {arch} is unsupported on sloped/multi-orientation roof planes")
        for plane in planes:
            if plane.get("setback_m") is None:
                plane["setback_m"] = site_ctx["setback_m"]
            if site_ctx.get("exclusion_zones"):
                plane["exclusion_zones"] = [*(plane.get("exclusion_zones") or []), *site_ctx["exclusion_zones"]]
        geometry = {"planes": planes}
        if arch == "roof_flush" and site_ctx.get("gable_ridge_axis") is not None:
            geometry["gable_ridge_axis"] = site_ctx["gable_ridge_axis"]
    else:
        planner = plan_roof_auto_layout
        roof_block: dict[str, Any] = {
            "roof_polygon": [[round(x, 6), round(y, 6)] for x, y in site_ctx["site_polygon"]],
            "eave_height_m": float(site_spec.get("eave_height_m") or 4.0),
            "parapet_height_m": float(site_spec.get("parapet_height_m") or 0.0),
            "roof_tilt_deg": float(site_spec.get("roof_tilt_deg") or 0.0),
            "roof_azimuth_deg": float(site_spec.get("roof_azimuth_deg") or 0.0),
            "setback_m": float(site_ctx["setback_m"]),
        }
        if site_ctx.get("exclusion_zones"):
            roof_block["exclusion_zones"] = [[[round(x, 6), round(y, 6)] for x, y in poly] for poly in site_ctx["exclusion_zones"]]
        geometry = {"roof": roof_block}

    auto_layout_spec: dict[str, Any] = {
        "mode": arch,
        **geometry,
        "orientation": orient,
        "modules_per_string": n_mod_serie,
        **({"tilt_deg": preset["tilt_deg"]} if preset.get("tilt_deg") is not None else {}),
        **({"azimuth_deg": preset["azimuth_deg"]} if preset.get("azimuth_deg") is not None else {}),
        **({"pitch_m": preset["pitch_m"]} if preset.get("pitch_m") is not None else {}),
        **({"gcr": preset["gcr"]} if preset.get("gcr") is not None else {}),
        **({"top_spacing_m": preset["top_spacing_m"]} if preset.get("top_spacing_m") is not None else {}),
        **({"max_table_columns": preset["max_table_columns"]} if preset.get("max_table_columns") is not None else {}),
        **({"latitude_deg": site_spec["latitude_deg"]} if site_spec.get("latitude_deg") is not None else {}),
    }

    max_plan = planner(
        workspace=store.workspace,
        auto_layout=auto_layout_spec,
        module_geometry=mod_geom,
        modules_per_string=n_mod_serie,
        existing_obstacles=site_ctx.get("obstacles"),
    )
    is_gable = bool(max_plan["summary"].get("gable"))
    site_modules = int(max_plan["summary"]["total_modules"])
    site_max_dc_kw = round(site_modules * pan_w / 1000.0, 4)
    auto_max_ratio = float(auto_cfg.get("max_dc_ac_ratio", 1.25))
    auto_min_ratio = float(auto_cfg.get("min_dc_ac_ratio", 0.85))
    ac_cap_dc_kw = (math.floor((grid_ac_limit + 1e-6) / ond_ac_kw) * ond_ac_kw * auto_max_ratio) if grid_ac_limit is not None else math.inf
    if max_budget is not None:
        rem_b = max_budget - float(cost_cfg.get("fixed_capex", 0.0))
        budget_cap_dc_kw = (rem_b / float(cost_cfg["capex_per_kw_dc"])) if rem_b > 0 else 0.0
    else:
        budget_cap_dc_kw = math.inf

    if overflow_policy == "reject":
        if grid_ac_limit is not None and site_max_dc_kw > ac_cap_dc_kw + 1e-6:
            raise ValueError(f"EXCEEDS_GRID_AC_LIMIT: Roof DC {site_max_dc_kw:.1f} kWp exceeds AC cap {ac_cap_dc_kw:.1f} kWp")
        if max_budget is not None and (float(cost_cfg.get("fixed_capex", 0.0)) + site_max_dc_kw * float(cost_cfg["capex_per_kw_dc"])) > max_budget + 1e-6:
            raise ValueError(f"OVER_BUDGET: Roof DC CAPEX exceeds max_budget ({max_budget:,.0f})")

    eff_target_dc = min(site_max_dc_kw, ac_cap_dc_kw, budget_cap_dc_kw)
    if eff_target_dc <= 0:
        if grid_ac_limit is not None and ac_cap_dc_kw <= 0:
            raise ValueError(f"EXCEEDS_GRID_AC_LIMIT: Whole-inverter AC exceeds limit ({grid_ac_limit:.1f} kW)")
        if max_budget is not None and budget_cap_dc_kw <= 0:
            raise ValueError(f"OVER_BUDGET: Fixed CAPEX leaves no budget within {max_budget:,.0f}")
        raise ValueError("INSUFFICIENT_SITE_AREA: No positive capacity within site/AC/budget constraints")

    sized = None
    final_plan = None
    house_subarrays: list[dict[str, Any]] | None = None
    saw_ac_fail = False
    saw_budget_fail = False
    for scale in (1.0, 0.96, 0.90, 0.82, 0.72, 0.60, 0.45):
        tolerance = auto_cfg.get("capacity_tolerance_pct")
        tolerance = float(tolerance) if tolerance is not None else (15.0 if scale < 1.0 else 10.0)
        attempt = suggest_sizing(
            store,
            pan_name=pan_name,
            ond_name=ond_name,
            target_dc_kw=max(0.5, eff_target_dc * scale),
            electrical_basis=basis,
            min_dc_ac_ratio=auto_min_ratio,
            max_dc_ac_ratio=auto_max_ratio,
            capacity_tolerance_pct=tolerance,
            allow_asymmetric_mppt=is_gable,
            require_even_strings=(arch == "roof_flat_dome"),
        )
        if attempt.get("status") != "ready":
            continue
        rec_try = attempt["recommended"]
        if grid_ac_limit is not None and float(rec_try["installed_ac_kw"]) > grid_ac_limit + 1e-6:
            saw_ac_fail = True
            continue
        if int(rec_try["module_count"]) > site_modules:
            continue
        ns_try = int(rec_try["series_modules"])
        nstr_try = int(rec_try["module_count"]) // ns_try
        if is_gable:
            targets = _gable_targets(max_plan, nstr_try, ns_try)
        elif arch == "roof_flat_dome":
            targets = ({1: (nstr_try // 2) * ns_try, 2: (nstr_try // 2) * ns_try},)
        elif len(max_plan.get("subarrays") or ()) > 1:
            scaled = _flush_targets(max_plan["subarrays"], nstr_try, ns_try)
            if scaled is None:
                continue
            targets = (scaled,)
        else:
            targets = ({1: nstr_try * ns_try},)
        eff_try_parallel = electrical_max_parallel_per_mppt(
            attempt,
            eff_max_parallel,
            external_combiner_capable=bool(inv_limits.get("external_combiner_capable")),
        )

        def allocate(plan_subs):
            return allocate_roof_subarrays(
                plan_subs,
                pan_name=pan_name,
                ond_name=ond_name,
                mod_wp=pan_w,
                ond_ac_kw=ond_ac_kw,
                nb_mppt=inv_limits["nb_mppt"],
                max_parallel=eff_try_parallel,
                sizing_rec=rec_try,
                loss_overrides=loss_overrides,
                min_dc_ac_ratio=auto_min_ratio,
                max_dc_ac_ratio=auto_max_ratio,
            )

        for exact in targets:
            try:
                if is_gable:
                    # Eliminate electrically impossible splits before repacking both surfaces.
                    wanted = [{"orientation_id": oid, "subarray_id": oid,
                               "n_mod_serie": ns_try, "n_string_ch": n // ns_try}
                              for oid, n in exact.items()]
                    subs_try = allocate(wanted)
                plan_try = planner(
                    workspace=store.workspace,
                    auto_layout={**auto_layout_spec, "modules_per_string": ns_try},
                    module_geometry=mod_geom,
                    modules_per_string=ns_try,
                    existing_obstacles=site_ctx.get("obstacles"),
                    exact_modules_by_orient=exact,
                )
                if not is_gable:
                    subs_try = allocate(plan_try["subarrays"])
                elif len(plan_try["subarrays"]) != 2 or any(
                    any(actual.get(k) != v for k, v in expected.items())
                    for actual, expected in zip(plan_try["subarrays"], wanted)
                ):
                    raise ValueError("Packed gable circuit does not match the requested split")
                verify_roof_circuit(
                    subs_try,
                    expected_inv_count=int(rec_try["inverter_count"]),
                    expected_ac_kw=float(rec_try["installed_ac_kw"]),
                    ond_ac_kw=ond_ac_kw,
                    nb_mppt=inv_limits["nb_mppt"],
                    max_parallel=eff_try_parallel,
                    grid_ac_limit=grid_ac_limit,
                )
            except ValueError:
                continue
            packed_kw = int(plan_try["summary"]["total_modules"]) * pan_w / 1000.0
            if max_budget is not None and (float(cost_cfg.get("fixed_capex", 0.0))
                    + packed_kw * float(cost_cfg["capex_per_kw_dc"]) > max_budget + 1e-6):
                saw_budget_fail = True
                continue
            sized = attempt
            final_plan = plan_try
            house_subarrays = subs_try
            eff_max_parallel = eff_try_parallel
            break
        if sized is not None:
            break

    if sized is None or final_plan is None or house_subarrays is None:
        if grid_ac_limit is not None and (ond_ac_kw > grid_ac_limit or saw_ac_fail or ac_cap_dc_kw <= 0):
            raise ValueError(f"EXCEEDS_GRID_AC_LIMIT: No discrete inverter/string layout meets grid_ac_limit={grid_ac_limit:.1f} kW for {label}")
        if max_budget is not None and (saw_budget_fail or budget_cap_dc_kw <= 0):
            raise ValueError(f"OVER_BUDGET: No discrete rooftop layout fits within max_budget={max_budget:,.0f} for {label}")
        raise ValueError(f"INSUFFICIENT_SITE_AREA: No discrete rooftop string/inverter layout satisfies constraints for {label}")

    rec = sized["recommended"]
    final_mods = int(final_plan["summary"]["total_modules"])
    dc_kw = final_mods * pan_w / 1000.0
    ac_kw = float(rec["installed_ac_kw"])
    capex_total = round(float(cost_cfg.get("fixed_capex", 0.0)) + dc_kw * float(cost_cfg["capex_per_kw_dc"]), 2)
    annual_opex = round(
        dc_kw * float(cost_cfg.get("opex_per_kw_year", 0.0)) + capex_total * float(cost_cfg.get("opex_pct_capex", 0.0)) / 100.0,
        2,
    )
    slug = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in label)
    proj_name = f"{prefix}_{idx_c:02d}_{slug}.PRJ"
    binding = "site_area"
    if abs(eff_target_dc - ac_cap_dc_kw) < 1e-6 and ac_cap_dc_kw < site_max_dc_kw - 1e-6:
        binding = "grid_ac_limit"
    if abs(eff_target_dc - budget_cap_dc_kw) < 1e-6 and budget_cap_dc_kw < min(site_max_dc_kw, ac_cap_dc_kw) - 1e-6:
        binding = "budget"

    phys_inv_count, phys_ac_kw = verify_roof_circuit(
        house_subarrays,
        expected_inv_count=int(rec["inverter_count"]),
        expected_ac_kw=ac_kw,
        ond_ac_kw=ond_ac_kw,
        nb_mppt=inv_limits["nb_mppt"],
        max_parallel=eff_max_parallel,
        grid_ac_limit=grid_ac_limit,
    )
    house_orientations = [
        {"id": o["id"], "tilt_deg": o["tilt_deg"], "azimuth_deg": o["azimuth_deg"], "base_slope_deg": 0.0}
        for o in final_plan["orientations"]
    ]
    house_req: dict[str, Any] = {
        "electrical_basis": asdict(basis),
        "new_project": proj_name,
        "variant_name": label,
        "year": year,
        "pan_name": pan_name,
        "ond_name": ond_name,
        "house": copy.deepcopy(final_plan["house"]),
        "layout": copy.deepcopy(final_plan["layout"]),
        "orientations": house_orientations,
        "subarrays": house_subarrays,
        "shading_mode": final_plan["shading_mode"],
        "report_pdf": False,
        **({"obstacles": copy.deepcopy(final_plan["obstacles"])} if final_plan.get("obstacles") else {}),
        **({"string_layout": copy.deepcopy(final_plan["string_layout"])} if final_plan.get("string_layout") is not None else {}),
    }
    combiner_warnings: list[str] = []
    if inv_limits.get("external_combiner_capable") and any(
        int(s["n_string_ch"]) > int(s["n_inverter"]) * int(inv_limits["nb_inputs"]) for s in house_subarrays
    ):
        tot_s = sum(int(s["n_string_ch"]) for s in house_subarrays)
        combiner_warnings.append(
            f"External DC combiner required: {tot_s} parallel strings feed {phys_inv_count} x {inv_limits['nb_inputs']} declared DC input(s) on "
            f"{ond_name} (validated against declared IDCMax={inv_limits['idc_max_a']:g} A)."
        )
    return {
        "label": label,
        "architecture": arch,
        "kind": "roof",
        "project": proj_name,
        "binding_constraint": binding,
        "site_max_dc_kw": site_max_dc_kw,
        "site_max_modules": site_modules,
        "gcr": final_plan["summary"]["gcr"],
        "pitch_m": round(float(final_plan["summary"].get("pitch_m") or preset.get("pitch_m") or 0.0), 3),
        "installed_dc_kw": dc_kw,
        "installed_ac_kw": phys_ac_kw,
        "dc_ac_ratio": dc_kw / phys_ac_kw,
        "module_count": final_mods,
        "retry_scale": scale,
        "capacity_tolerance_pct": tolerance,
        "inverter_count": phys_inv_count,
        "capex_total": capex_total,
        "annual_opex": annual_opex,
        **({"external_dc_combiner_required": True, "warnings": combiner_warnings} if combiner_warnings else {}),
        **({
            "multi_orientation": True,
            "orientation_count": len(final_plan.get("orientations") or ()),
            "orientations": copy.deepcopy(final_plan.get("orientations") or ()),
        } if len(final_plan.get("orientations") or ()) > 1 else {}),
        **({
            k: copy.deepcopy(final_plan["summary"][k])
            for k in (
                "multi_plane", "multi_orientation", "plane_count", "orientation_count",
                "planes", "gable", "gable_ridge", "orientations",
            )
            if k in final_plan["summary"]
        } if (
            final_plan["summary"].get("multi_plane")
            or final_plan["summary"].get("multi_orientation")
            or len(final_plan.get("orientations") or ()) > 1
        ) else {}),
        **({"cad_coverage": copy.deepcopy(site_ctx["cad_coverage"])}
           if site_ctx.get("cad_coverage") is not None else {}),
        "house_request": house_req,
    }


def preflight_roof_candidate(cli, store, cand: dict[str, Any], *, weather: dict[str, Any], allow_window_creation: bool | None) -> dict[str, Any]:
    """Dry-run validate a rooftop candidate without mutating disk."""
    from pvsyst_auto.workflows.house import run_house_task

    w_mode = str(weather.get("mode") or "existing")
    if w_mode == "synthetic_from_site":
        return {
            "status": "blocked",
            "issues": ["Rooftop comparison requires explicit/CSV/remote hourly meteo (weather.mode='synthetic_from_site' omits .MET)"],
        }
    extra_warnings = list(cand.get("warnings") or ())
    if w_mode == "existing":
        req = {
            **cand["house_request"],
            "site_name": weather["sit_name"],
            "met_name": weather["met_name"],
            **({"allow_window_creation": allow_window_creation} if allow_window_creation is not None else {}),
        }
        res = run_house_task(store, store.components, cli, request=req, dry_run=True, confirm=False)
        if extra_warnings and isinstance(res, dict):
            res.setdefault("warnings", []).extend(w for w in extra_warnings if w not in res["warnings"])
        return res
    # Remote/CSV weather will materialize SIT/MET once during shared execution phase
    return {"status": "ready_for_weather", "warnings": extra_warnings}


def execute_roof_candidate(cli, store, cand: dict[str, Any], *, shared_weather: dict[str, Any], allow_window_creation: bool | None) -> dict[str, Any]:
    """Execute one rooftop candidate simulation under shared weather and normalize output into selector format."""
    from pvsyst_auto.workflows.house import run_house_task

    if not shared_weather.get("sit_name") or not shared_weather.get("met_name"):
        return {
            "status": "blocked",
            "issues": ["Rooftop execution requires prepared shared .SIT and .MET files"],
        }

    req = {
        **cand["house_request"],
        "site_name": shared_weather["sit_name"],
        "met_name": shared_weather["met_name"],
        **({"allow_window_creation": allow_window_creation} if allow_window_creation is not None else {}),
    }
    res = run_house_task(store, store.components, cli, request=req, dry_run=False, confirm=True)
    if res.get("status") not in ("completed", "needs_review"):
        return res
    arts = dict(res.get("artifacts") or {})
    return {
        **res,
        "artifacts": {"simulate": {"csv": arts.get("csv"), "pdf": arts.get("pdf"), "manifest": arts.get("manifest"), "variant": res.get("variant")}},
    }

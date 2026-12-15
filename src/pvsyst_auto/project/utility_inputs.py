"""Resolve physical module dimensions and optional native loss inputs."""
from __future__ import annotations
from pathlib import Path
import math
from pvsyst_auto.pvobject import pan_validation_fields, root_block
from pvsyst_auto.contracts.requests import UtilityProject
from pvsyst_auto.validation import finite_number as _finite

def _resolve_pan_module_dimensions(store, pan_name: str) -> dict | None:
    """Auto-extract (width_m, length_m, model_name, sub_module_layout, is_half_cut) from a readable .PAN file."""
    components = getattr(store, "components", None) if store is not None else None
    if components is None:
        return None
    for library in ("workspace", "builtin"):
        if library == "builtin" and getattr(components, "builtin", None) is None:
            continue
        try:
            if not (path := components._path("PAN", pan_name, library)).is_file():
                continue
            info = components._inspect("PAN", raw := components._read(path))
            if info.get("format") != "text" or info.get("structural_errors") or info.get("known_value_errors"):
                continue
            fields = pan_validation_fields(components._text("PAN", raw)[1])
            widths, heights = fields.get("Width") or fields.get("LargApp") or [], fields.get("Height") or fields.get("LongApp") or []
            if len(widths) != 1 or len(heights) != 1:
                continue
            width_m, length_m = float(widths[0]), float(heights[0])
            if not (math.isfinite(width_m) and width_m > 0 and math.isfinite(length_m) and length_m > 0):
                continue
            models, sub_layouts = fields.get("Model") or [], fields.get("SubModuleLayout") or []
            sub_layout = sub_layouts[0].strip() if len(sub_layouts) == 1 and sub_layouts[0].strip() else None
            return {
                "width_m": width_m, "length_m": length_m,
                "model_name": models[0].strip() if len(models) == 1 and models[0].strip() else None,
                "sub_module_layout": sub_layout, "is_half_cut": (sub_layout or "").lower() == "sltwinhalfcells",
                "library": library, "path": str(path),
            }
        except (ValueError, OSError, KeyError):
            continue
    return None


def _module_geometry(store, cfg: UtilityProject, es_cfg: dict):
    pan_dims = _resolve_pan_module_dimensions(store, cfg.electrical.pan_name)
    if cfg.modules.module_width_m is not None and cfg.modules.module_length_m is not None:
        mw, ml, dim_source = _finite(cfg.modules.module_width_m, "module_width_m", minimum=0.1), _finite(cfg.modules.module_length_m, "module_length_m", minimum=0.1), "caller"
    elif pan_dims is not None:
        mw = _finite(cfg.modules.module_width_m, "module_width_m", minimum=0.1) if cfg.modules.module_width_m is not None else pan_dims["width_m"]
        ml = _finite(cfg.modules.module_length_m, "module_length_m", minimum=0.1) if cfg.modules.module_length_m is not None else pan_dims["length_m"]
        dim_source = f"pan:{pan_dims['library']}"
    else:
        mw = _finite(cfg.modules.module_width_m, "module_width_m", minimum=0.1) if cfg.modules.module_width_m is not None else 1.052
        ml = _finite(cfg.modules.module_length_m, "module_length_m", minimum=0.1) if cfg.modules.module_length_m is not None else 2.131
        dim_source = "default"
    resolved_mod_name = cfg.modules.module_name or (pan_dims["model_name"] if pan_dims and pan_dims.get("model_name") else None) or "Mono 440 Wp Twin 144 half-cells bifacial"
    is_half_cut = bool(pan_dims and pan_dims.get("is_half_cut"))
    es_pass = es_cfg if es_cfg["mode"] == "partition" else "linear"
    es_kw = {"electrical_shading": es_pass, "series_modules": cfg.electrical.n_mod_serie, "is_half_cut": is_half_cut}
    return mw, ml, dim_source, resolved_mod_name, is_half_cut, es_kw


def _loss_inputs(cfg: UtilityProject):
    ageing_norm = None
    if cfg.electrical.ageing is not None:
        from pvsyst_auto.energy.ageing import normalize_ageing_spec
        ageing_norm = normalize_ageing_spec(cfg.electrical.ageing)
    p50_norm = None
    if cfg.site.p50_p90 is not None:
        from pvsyst_auto.energy.p50_p90 import normalize_p50_spec
        p50_norm = normalize_p50_spec(cfg.site.p50_p90)
    horizon_norm = cfg.site.horizon
    if cfg.site.horizon is not None and cfg.site.horizon.get("mode") == "points":
        from pvsyst_auto.weather.horizon import normalize_horizon_spec
        horizon_norm = normalize_horizon_spec(cfg.site.horizon)
    horizon_arg = horizon_norm if (isinstance(horizon_norm, dict) and horizon_norm.get("mode") == "profile") else None

    return ageing_norm, p50_norm, horizon_arg

"""Workflow adapter hydrating run_house_task requests that supply auto_layout."""
from __future__ import annotations

import copy
from typing import Any

from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.scene.author import caller_geometry, module_profile
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.pvobject import objects, pan_validation_fields, root_block
from pvsyst_auto.project.synthesize import DEFAULT_OND_NAME, DEFAULT_PAN_NAME
from pvsyst_auto.project.variants import VariantStore


def _resolve_auto_layout_inputs(store: VariantStore, components, request: dict[str, Any]) -> tuple[dict[str, Any], int, dict[int, int] | None]:
    """Resolve physical module dimensions, modules_per_string, and optional fixed source totals."""
    auto_cfg = request["auto_layout"]
    explicit_geom = caller_geometry(request.get("module_geometry"))
    source_proj = request.get("source_project")
    source_var = request.get("source_variant")
    exact_by_orient: dict[int, int] | None = None
    inferred_series: int | None = auto_cfg.get("modules_per_string")
    pan_name = request.get("pan_name") or DEFAULT_PAN_NAME
    ond_name = request.get("ond_name") or DEFAULT_OND_NAME

    if source_proj is not None and source_var is not None:
        raw_vc = store._read(store._path(source_proj, source_var))
        blocks = objects(raw_vc.decode("utf-8-sig"))
        subs = [b for b in blocks if b.object_type == "pvSubArray"]
        if not subs:
            raise ValueError("Source variant lacks pvSubArray for auto_layout")
        pan_name = subs[0].one("PVModule")[1]
        ond_name = subs[0].one("GInverter")[1]
        exact_by_orient = {}
        series_set = set()
        for b in subs:
            oid = int(b.one("NoOrientation")[1])
            ns = int(float(b.one("NModSerie")[1]))
            nstr = int(float(b.one("NStringCh")[1]))
            series_set.add(ns)
            exact_by_orient[oid] = exact_by_orient.get(oid, 0) + ns * nstr
        if inferred_series is None:
            if len(series_set) != 1:
                raise ValueError("Source subarrays use mixed NModSerie; specify auto_layout.modules_per_string")
            inferred_series = next(iter(series_set))

    mod_geom = None
    for library in ("workspace", "builtin"):
        if library == "builtin" and components.builtin is None:
            continue
        p = components._path("PAN", pan_name, library)
        if p.is_file():
            raw_pan = components._read(p)
            inspected = components._inspect("PAN", raw_pan)
            if inspected["format"] == "text" and not inspected["structural_errors"] and not inspected["known_value_errors"]:
                mod_geom = module_profile(pan_validation_fields(components._text("PAN", raw_pan)[1]), explicit_geom)
            break

    if mod_geom is None:
        if explicit_geom is None:
            if not source_proj:
                mod_geom = {
                    "name": "Standard 440Wp Roof Module",
                    "nom_power": 440.0,
                    "width_m": 1.134,
                    "length_m": 1.722,
                    "depth_m": 0.030,
                }
            else:
                raise ValueError(
                    f"PAN {pan_name!r} is binary or missing; provide module_geometry for roof auto_layout"
                )
        else:
            mod_geom = dict(explicit_geom)

    if inferred_series is None:
        # Derive safe integer series length from suggest_sizing when PAN+OND are readable, else default 18
        try:
            sizing = suggest_sizing(
                store,
                pan_name=pan_name,
                ond_name=ond_name,
                target_dc_kw=float(auto_cfg.get("target_dc_kw") or 50.0),
                min_ambient_c=-10.0,
                min_operating_c=0.0,
                max_operating_c=65.0,
            )
            if sizing.get("status") == "ready":
                inferred_series = int(sizing["recommended"]["series_modules"])
        except (ValueError, KeyError, FileNotFoundError):
            inferred_series = None
        if inferred_series is None:
            inferred_series = 18

    return mod_geom, inferred_series, exact_by_orient


def hydrate_house_auto_layout(store: VariantStore, components, request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Expand `auto_layout` into complete `house`, `layout`, `obstacles`, `string_layout`, and synthesis specs."""
    if not isinstance(request, dict) or request.get("auto_layout") is None:
        return request, None

    if request.get("layout") is not None:
        raise ValueError("Provide either auto_layout or explicit layout, not both")
    if request.get("string_layout") is not None:
        raise ValueError("Do not combine auto_layout with explicit string_layout")

    req = copy.deepcopy(request)
    auto_cfg = req["auto_layout"]
    mod_geom, n_mod_serie, exact_by_orient = _resolve_auto_layout_inputs(store, components, req)
    req.pop("auto_layout", None)
    planned = plan_roof_auto_layout(
        workspace=store.workspace,
        auto_layout=auto_cfg,
        module_geometry=mod_geom,
        modules_per_string=n_mod_serie,
        existing_house=req.get("house"),
        existing_obstacles=req.get("obstacles"),
        shading_mode=req.get("shading_mode"),
        exact_modules_by_orient=exact_by_orient,
    )

    req["house"] = planned["house"]
    req["layout"] = planned["layout"]
    if planned["obstacles"] is not None:
        req["obstacles"] = planned["obstacles"]
    else:
        req.pop("obstacles", None)
    req["shading_mode"] = planned["shading_mode"]
    if planned["string_layout"] is not None:
        req["string_layout"] = planned["string_layout"]
    else:
        req.pop("string_layout", None)

    if req.get("source_project") is None and req.get("source_variant") is None:
        # Populate explicit orientations & electrical subarrays matched to auto_layout strings unless caller supplied them
        if req.get("orientations") is None:
            req["orientations"] = [
                {"id": o["id"], "tilt_deg": o["tilt_deg"], "azimuth_deg": o["azimuth_deg"], "base_slope_deg": 0.0}
                for o in planned["orientations"]
            ]
        if req.get("subarrays") is None:
            pan_n = req.get("pan_name") or DEFAULT_PAN_NAME
            ond_n = req.get("ond_name") or DEFAULT_OND_NAME
            p_ac_kw, nb_mppt = 50.0, 1
            for library in ("workspace", "builtin"):
                if library == "builtin" and components.builtin is None:
                    continue
                try:
                    ond_path = components._path("OND", ond_n, library)
                    if ond_path.is_file():
                        ond_blk = root_block(components._text("OND", components._read(ond_path))[1], (0, 200))
                        p_kv = float(ond_blk.one("PNomConv")[1])
                        if p_kv > 0:
                            p_ac_kw = p_kv
                        if ond_blk.get("NbMPPT"):
                            nb_mppt = max(1, int(float(ond_blk.one("NbMPPT")[1])))
                        break
                except (ValueError, KeyError, OSError):
                    pass
            subarrays_built = []
            for s in planned["subarrays"]:
                n_str = int(s["n_string_ch"])
                sub_dc_kw = s["n_mod_serie"] * n_str * mod_geom["nom_power"] / 1000.0
                desired_inv = max(1, round(sub_dc_kw / (p_ac_kw * 1.15)))
                valid_divs = [d for d in range(1, n_str + 1) if n_str % d == 0 and (n_str // d) <= nb_mppt]
                if valid_divs:
                    n_inv = min(valid_divs, key=lambda d: (abs(d - desired_inv), d))
                    n_inv_mppt = n_str
                    indep_mppt = True
                else:
                    n_inv = max(1, desired_inv)
                    n_inv_mppt = 1
                    indep_mppt = False
                subarrays_built.append({
                    "subarray_id": s["subarray_id"],
                    "orientation_id": s["orientation_id"],
                    "pan_name": pan_n,
                    "ond_name": ond_n,
                    "n_mod_serie": s["n_mod_serie"],
                    "n_string_ch": n_str,
                    "n_inverter": n_inv,
                    "n_inv_mppt": n_inv_mppt,
                    "independent_mppt": indep_mppt,
                })
            req["subarrays"] = subarrays_built

    return req, planned["summary"]

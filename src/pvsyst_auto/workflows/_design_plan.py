"""CLI-free candidate planning, sizing, and proxy ranking for compare_design_options."""
from __future__ import annotations

import copy
import logging
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.review import discover_design_inputs
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.modeling.rank import prepare_ranking
from pvsyst_auto.workflows.design_selector_roof import (
    DEFAULT_ROOF_ARCH_COSTS,
    build_roof_candidate,
    classify_roof_rejection,
    is_roof_architecture,
)
from pvsyst_auto.workflows.utility_validation import _ond_pnom_kw, _pan_physical_fields

_LOG = logging.getLogger(__name__)


def _resolve_pan_ond_fast(store, mod: dict[str, Any], inv: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve explicit PAN/OND filenames directly without scanning workspace project templates."""
    pan_fn = (mod.get("file_name") or "").strip()
    ond_fn = (inv.get("file_name") or "").strip()
    if pan_fn and ond_fn:
        try:
            from pvsyst_auto.components.store import electrical_inventory
            from pvsyst_auto.engineering.sizing import _resolve_loose_component
            pan_path, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_fn)
            ond_path, _, ond_text = _resolve_loose_component(store.components, "OND", ond_fn)
            return (
                {"name": Path(pan_path).name, "path": str(pan_path), "electrical": electrical_inventory("PAN", pan_text)},
                {"name": Path(ond_path).name, "path": str(ond_path), "electrical": electrical_inventory("OND", ond_text)},
            )
        except (OSError, KeyError, ValueError) as exc:
            _LOG.warning('Falling back to workspace component discovery: %s', exc)
    disc = discover_design_inputs(
        store,
        pan_name=pan_fn,
        ond_name=ond_fn,
        module_manufacturer=mod.get("manufacturer") or "",
        module_model=mod.get("model") or "",
        inverter_manufacturer=inv.get("manufacturer") or "",
        inverter_model=inv.get("model") or "",
    )
    resolved = disc.get("resolved_components") or disc.get("selected") or {}
    if "PAN" not in resolved or "OND" not in resolved:
        raise ValueError("Could not resolve PAN/OND components: " + str(disc.get("issues")))
    return resolved["PAN"], resolved["OND"]


def plan_design_options(
    store,
    *,
    spec: dict[str, Any],
    dry_run: bool = True,
    helpers: dict[str, Any] | None = None,
    pre_resolved: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run zero-CLI site normalization, component discovery, candidate sizing, and proxy ranking.

    This function intentionally accepts NO `cli` handle so pre-confirmation gating and
    constraint sensitivity sweeps can never launch `PVsystCLI.exe`.
    """
    if helpers is None:
        from pvsyst_auto.workflows import design_selector as _ds

        helpers = {
            "DEFAULT_ARCH_COSTS": _ds.DEFAULT_ARCH_COSTS,
            "MAX_CANDIDATES": _ds.MAX_CANDIDATES,
            "_normalize_site": _ds._normalize_site,
            "_default_presets": _ds._default_presets,
            "_pack_candidate": _ds._pack_candidate,
            "_build_ground_layout_spec": _ds._build_ground_layout_spec,
            "_cost_for_candidate": _ds._cost_for_candidate,
        }

    result: dict[str, Any] = {
        "operation": "compare_design_options",
        "status": "blocked",
        "dry_run": dry_run,
        "issues": [],
        "warnings": [],
        "candidates": [],
        "rejected_candidates": [],
        "comparison_table": [],
        "recommended_design": None,
    }
    try:
        from pvsyst_auto.engineering.comparison import roof_declarations
        declared = roof_declarations(spec.get("declarations"))
        prefix = spec["project_prefix"]
        year = int(spec["year"])
        overflow_policy = spec.get("overflow_policy", "cap")
        site_ctx = helpers["_normalize_site"](store.workspace, spec["site"], dry_run=dry_run)
        result["warnings"].extend(site_ctx.get("gis_warnings") or ())
        result["site_summary"] = {
            "source_mode": site_ctx["source_mode"],
            "site_area_m2": site_ctx["site_area_m2"],
            "setback_m": site_ctx["setback_m"],
            "exclusion_count": len(site_ctx["exclusion_zones"] or ()),
            "obstacle_count": len(site_ctx["obstacles"] or ()),
            **({"dropped_parcel_count": site_ctx["dropped_parcel_count"]} if site_ctx.get("dropped_parcel_count") else {}),
        }

        mod, inv = spec["module"], spec["inverter"]
        pan_info, ond_info = pre_resolved if pre_resolved is not None else _resolve_pan_ond_fast(store, mod, inv)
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
            else helpers["_default_presets"](
                list(spec.get("architectures") or ["ground_sheds", "ground_tracker", "ground_dome"]),
                bool(spec.get("include_density_variants", True)),
                site_ctx["default_tilt_deg"],
            )
        )
        max_cands = int(helpers["MAX_CANDIDATES"])
        if not 1 <= len(presets) <= max_cands:
            raise ValueError(f"Candidate count ({len(presets)}) must lie in 1..{max_cands}")

        rank_by_val = spec.get("rank_by", "npv")
        econ_rank_arg = rank_by_val if rank_by_val in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
        evaluate_economics(
            workspace=store.workspace,
            scenarios=[{
                "label": "Preflight",
                "installed_dc_kw": 100.0,
                "capex_total": 100000.0,
                "annual_opex": 1000.0,
                "annual_yield_kwh": 100000.0,
            }],
            financial=spec["financial"],
            tariff=spec["tariff"],
            rank_by=econ_rank_arg,
        )

        arch_costs = {**helpers["DEFAULT_ARCH_COSTS"], **DEFAULT_ROOF_ARCH_COSTS, **(spec.get("architecture_costs") or {})}
        result["cost_assumptions"] = {
            arch: {"source": "caller" if arch in (spec.get("architecture_costs") or {}) else "screening_default",
                   "currency": spec["financial"].get("currency") or "CNY", "region": None, "basis_date": None,
                   "confirmed_by": None, **arch_costs[arch]}
            for arch in dict.fromkeys(preset["architecture"] for preset in presets)
        }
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
            if site_ctx.get("planes") is not None and not is_roof_architecture(arch):
                rejected.append({"label": label, "architecture": arch, "code": "UNSUPPORTED_OPTION",
                                 "reason": "site.planes supports only roof_flat_tilted, roof_flat_dome, or roof_flush"})
                continue
            cost_cfg = arch_costs[arch]
            if is_roof_architecture(arch):
                try:
                    candidate = build_roof_candidate(
                        preset, idx_c=idx_c, prefix=prefix, year=year, site_spec=spec["site"], site_ctx=site_ctx, store=store,
                        pan_name=pan_name, ond_name=ond_name, pan_mw=pan_mw, pan_ml=pan_ml, pan_w=pan_w, ond_ac_kw=ond_ac_kw,
                        cost_cfg=cost_cfg, grid_ac_limit=grid_ac_limit, max_budget=max_budget, overflow_policy=overflow_policy,
                        auto_cfg=auto_cfg, report_language=spec.get("report_language", "en"), losses_cfg=spec.get("losses"),
                        transformers_cfg=spec.get("transformers"), bifacial_cfg=spec.get("bifacial"),
                        weather_mode=spec["weather"].get("mode", "existing"),
                    )
                    if declared:
                        candidate["house_request"]["declarations"] = declared
                    surviving.append(candidate)
                except ValueError as exc:
                    rej_code, rej_reason = classify_roof_rejection(str(exc))
                    rejected.append({"label": label, "architecture": arch, "code": rej_code, "reason": rej_reason})
                continue
            try:
                pack = helpers["_pack_candidate"](preset, site_ctx=site_ctx, pan_mw=pan_mw, pan_ml=pan_ml)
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
                    capex_try, _ = helpers["_cost_for_candidate"](arch, float(rec_try["installed_dc_kw"]), cost_cfg)
                    if capex_try > max_budget + 1e-6:
                        continue
                pack_try = pack
                if arch == "ground_tracker":
                    try:
                        pack_try = helpers["_pack_candidate"](
                            preset, site_ctx=site_ctx, pan_mw=pan_mw, pan_ml=pan_ml,
                            n_mod_serie=int(rec_try["series_modules"]),
                        )
                    except ValueError:
                        continue
                if int(rec_try["module_count"]) > pack_try["site_modules"]:
                    continue
                try:
                    layout_try = helpers["_build_ground_layout_spec"](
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
            capex_total, annual_opex = helpers["_cost_for_candidate"](arch, dc_kw, cost_cfg)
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

        # Zero-CLI in-memory synthesis preflight for ground candidates so invalid electrical/bifacial/transformer
        # combinations are excluded consistently before intent_gate and proxy ranking.
        if surviving:
            from pvsyst_auto.workflows.utility import preflight_utility_synthesis
            from pvsyst_auto.workflows.utility_validation import plan_utility_capacity
            w_cfg = spec.get("weather") or {}
            sit_n = w_cfg.get("sit_name") or f"{prefix}_shared.SIT"
            met_n = w_cfg.get("met_name") or f"{prefix}_shared.MET"
            checked: list[dict[str, Any]] = []
            for cand in surviving:
                if cand.get("kind") == "roof":
                    checked.append(cand)
                    continue
                c_spec = cand["simulate_spec"]
                c_plan = plan_utility_capacity(
                    store, pan_info, ond_info, c_spec["capacity"],
                    require_even_strings=(cand["architecture"] == "ground_dome"),
                )
                if c_plan.get("status") != "ready":
                    rejected.append({"label": cand["label"], "architecture": cand["architecture"], "code": "PREFLIGHT_BLOCKED", "reason": str(c_plan.get("issues"))})
                    continue
                _, u_iss, _ = preflight_utility_synthesis(
                    store, spec=c_spec, pan_info=pan_info, ond_info=ond_info,
                    capacity_plan=c_plan, sit_name=sit_n, met_name=met_n,
                    allow_missing_site=True, allow_missing_met=True, horizon=None, dry_run=True,
                )
                if u_iss:
                    rejected.append({"label": cand["label"], "architecture": cand["architecture"], "code": "PREFLIGHT_BLOCKED", "reason": str(u_iss)})
                    continue
                checked.append(cand)
            surviving = checked

        result["rejected_candidates"] = rejected
        if not surviving:
            result["candidates"] = []
            result["status"] = "blocked"
            result["issues"].append("All candidate designs were rejected or exceeded site/AC/budget constraints")
            return {"status": "blocked", "result": result, "surviving": [], "rejected": rejected, "prefix": prefix, "year": year}

        surviving = prepare_ranking(result, surviving, spec, workspace=store.workspace)
        # Attach binding_constraint to each proxy_comparison_table row for constraint sensitivity transparency.
        bind_by_lbl = {c["label"]: c.get("binding_constraint") for c in surviving}
        for prow in result.get("proxy_comparison_table") or ():
            if prow["label"] in bind_by_lbl:
                prow["binding_constraint"] = bind_by_lbl[prow["label"]]
        result["candidates"] = [{k: v for k, v in c.items() if k not in ("simulate_spec", "house_request")} for c in surviving]
        result["status"] = "ready"
        return {
            "status": "ready",
            "result": result,
            "surviving": surviving,
            "rejected": rejected,
            "prefix": prefix,
            "year": year,
        }
    except (ValueError, FileNotFoundError, FileExistsError, OSError, KeyError, TypeError) as exc:
        result["issues"].append(str(exc))
        return {"status": "blocked", "result": result, "surviving": [], "rejected": [], "prefix": spec.get("project_prefix", ""), "year": spec.get("year")}


def re_evaluate_constraint_scenario(
    store,
    *,
    spec: dict[str, Any],
    field: str,
    value: float,
) -> dict[str, Any] | None:
    """Re-run zero-CLI candidate sizing & proxy ranking with one constraint overridden."""
    if store is None or not isinstance(spec, dict) or "site" not in spec:
        return None
    mod_spec = copy.deepcopy(spec)
    mod_spec.pop("intent_assumptions", None)
    mod_spec.pop("verify_top_k", None)
    if field == "site_area_m2":
        site = dict(mod_spec.get("site") or {})
        if site.get("site_area_m2") is None and any(site.get(k) is not None for k in ("site_polygon", "dxf_name", "gis_name")):
            return None  # Explicit polygon/CAD parcel cannot be rescaled by scalar area alone
        site["site_area_m2"] = float(value)
        mod_spec["site"] = site
    elif field == "grid_ac_limit_kw":
        mod_spec["grid_ac_limit_kw"] = float(value)
    elif field == "max_budget":
        mod_spec["max_budget"] = float(value)
    else:
        return None
    plan = plan_design_options(store, spec=mod_spec, dry_run=True)
    res = plan["result"]
    return {
        "status": plan["status"],
        "rows": list(res.get("proxy_comparison_table") or ()),
        "rejected": list(res.get("rejected_candidates") or ()),
    }

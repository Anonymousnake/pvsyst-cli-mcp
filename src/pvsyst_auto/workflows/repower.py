"""Brownfield repowering & equipment swap workflow inside isolated project revisions."""
from __future__ import annotations

import csv
from contextlib import nullcontext
from decimal import InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import subprocess
from typing import Any
from pvsyst_auto.pvobject import objects
from pvsyst_auto.workflows._effects import effect_variables, record_effects
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.native.cli import PVsystError, VAR_GROUPS, build_sfi, iter_result_csv, validate_report_pages
from pvsyst_auto.project.circuit import circuit_nodes, inventory as circuit_inventory
from pvsyst_auto.project.paths import assert_no_pending_synthetic_bootstrap, project_name, variant_id, workspace_file, write_json
from pvsyst_auto.project.tracking import WRITABLE as TRACKING_WRITABLE
from pvsyst_auto.project.variant_updates import ALLOWED_ORIENTATION
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.contracts.outcomes import RepowerResult
from pvsyst_auto.results import annual_summary, fingerprint, verify_native_csv_context, verify_pdf_header
from pvsyst_auto.validation import CLI_TRACKING_BUILDS
from pvsyst_auto.weather.preparation import inspect_met_calendar
from pvsyst_auto.workflows.repower_baseline import (
    _asset_path, _collect_source_assets, _resolve_component_asset, _walk_nodes, build_baseline_comparison,
    check_baseline_csv_binding, compute_fixed_orient_area, inspect_scene_limits, preflight_repower_economics,
)
from pvsyst_auto.workflows.repower_ops import apply_repower_to_variant_lines

BROWNFIELD_CHANGE_KEYS = frozenset({
    "components", "subarray_sizing", "auto_resize", "transformers", "dc_cabling",
    "ac_cabling", "bifacial", "ageing", "scene_conflict_policy",
})


def should_use_repower_pipeline(parameters: dict, shading: dict, changes: dict) -> bool:
    """Return True when the engineering revision requires brownfield multi-subarray/3D/repower logic."""
    if not isinstance(changes, dict):
        return False
    if set(changes) & BROWNFIELD_CHANGE_KEYS:
        return True
    losses = changes.get("losses")
    if isinstance(losses, dict) and "ageing" in losses:
        return True
    subarrays = parameters.get("subarrays", [])
    orientations = parameters.get("orientations", [])
    if len(subarrays) != 1 or len(orientations) != 1:
        return True
    if shading.get("mode") == "active":
        return True
    ft = (orientations[0].get("values") or {}).get("FieldType")
    return ft not in ("FixedPlane", "UnlimTracking")


def _parse_component_targets(store, changes: dict, subarrays: list[dict], lines: list[str], comp_cache: dict) -> dict[int, dict]:
    comp = changes.get("components")
    if comp is not None and not isinstance(comp, dict):
        raise ValueError("components must be an object")
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in lines))
    sub_blocks = {
        int(b.one("SubArrayId")[1]): b
        for b in blocks
        if b.object_type == "pvSubArray" and "SubArrayId" in b.fields
    }
    by_sub_map: dict[int, dict] = {}
    if comp and comp.get("by_subarray"):
        valid_ids = {s["id"] for s in subarrays}
        for item in comp["by_subarray"]:
            sid = item["subarray_id"]
            if sid not in valid_ids:
                raise ValueError(f"components.by_subarray references unknown subarray_id={sid}")
            by_sub_map[sid] = item
    targets: dict[int, dict] = {}
    for sub in subarrays:
        sid = sub["id"]
        blk = sub_blocks.get(sid)
        src_pan = blk.one("PVModule")[1] if (blk is not None and "PVModule" in blk.fields) else None
        src_ond = blk.one("GInverter")[1] if (blk is not None and "GInverter" in blk.fields) else None
        src_comment = blk.one("Comment")[1] if (blk is not None and "Comment" in blk.fields) else None
        if not src_pan or not src_ond:
            raise ValueError(f"Subarray {sid} must reference explicit PAN and OND files")
        sub_ovr = by_sub_map.get(sid, {})
        tgt_pan = sub_ovr.get("pan_name") or (comp or {}).get("pan_name") or src_pan
        tgt_ond = sub_ovr.get("ond_name") or (comp or {}).get("ond_name") or src_ond
        _, pan_meta = _resolve_component_asset(store, "PAN", tgt_pan, comp_cache)
        _, ond_meta = _resolve_component_asset(store, "OND", tgt_ond, comp_cache)
        if tgt_pan != src_pan and pan_meta.get("asset") is None:
            raise FileNotFoundError(f"Target PAN component not found in workspace or builtin library: {tgt_pan}")
        if tgt_ond != src_ond and ond_meta.get("asset") is None:
            raise FileNotFoundError(f"Target OND component not found in workspace or builtin library: {tgt_ond}")
        _, src_pan_meta = _resolve_component_asset(store, "PAN", src_pan, comp_cache)
        targets[sid] = {
            "source_pan": src_pan, "source_ond": src_ond, "comment": src_comment,
            "target_pan": tgt_pan, "target_ond": tgt_ond,
            "pan_meta": pan_meta, "ond_meta": ond_meta, "source_pan_meta": src_pan_meta,
        }
    return targets


def _run_suggest_sizing_with_fallback(
    store, *, pan_name: str, ond_name: str, target_dc_kw: float, auto_cfg: dict, allow_asymmetric: bool,
    max_modules: int | None = None,
) -> dict:
    base_kwargs: dict[str, Any] = dict(
        pan_name=pan_name, ond_name=ond_name,
        voltage_standard=auto_cfg.get("voltage_standard", "IEC"),
        min_ambient_c=auto_cfg.get("design_min_temperature_c", -10.0),
        max_operating_c=auto_cfg.get("design_max_operating_temperature_c", 65.0),
    )
    if auto_cfg.get("target_dc_ac_ratio") is not None:
        r = float(auto_cfg["target_dc_ac_ratio"])
        base_kwargs["min_dc_ac_ratio"] = max(0.5, round(r - 0.15, 3))
        base_kwargs["max_dc_ac_ratio"] = min(3.0, round(r + 0.15, 3))
    scales = (1.0, 0.94, 0.88, 0.80) if max_modules is not None else (1.0,)
    last_res = None
    for scale in scales:
        dc_try = max(0.1, target_dc_kw * scale)
        for tol, asym in ((5.0, False), (5.0, allow_asymmetric), (12.0, allow_asymmetric), (20.0, False)):
            if tol == 5.0 and asym and not allow_asymmetric:
                continue
            res = suggest_sizing(store, target_dc_kw=dc_try, capacity_tolerance_pct=tol, allow_asymmetric_mppt=asym, **base_kwargs)
            last_res = res
            if res.get("status") == "ready":
                if max_modules is not None and int(res["recommended"]["module_count"]) > max_modules:
                    continue
                return res
    issues = "; ".join(item.get("message", "") for item in (last_res or {}).get("issues", []))
    cap_note = f" within <= {max_modules} modules" if max_modules is not None else ""
    raise ValueError(f"auto_resize failed for {pan_name} + {ond_name} ({target_dc_kw:.2f} kWp{cap_note}): {issues or 'no feasible sizing'}")


def _plan_repower(
    store, lines: list[str], parameters: dict, changes: dict, nominal_dc_power_kw: float,
    comp_cache: dict, cli_version: str | None = None,
) -> dict:
    """Validate brownfield changes, compute sizing & 3D guards, and dry-run validate candidate .VC0."""
    subarrays = parameters["subarrays"]
    orientations = parameters["orientations"]
    orient_by_id = {o["id"]: o for o in orientations}
    scene_info = inspect_scene_limits(lines)
    policy = changes.get("scene_conflict_policy", "block")
    if policy not in ("block", "keep_with_warning", "strip_module_layout"):
        raise ValueError("scene_conflict_policy must be 'block', 'keep_with_warning', or 'strip_module_layout'")
    if "subarray_sizing" in changes and "auto_resize" in changes:
        raise ValueError("Specify either subarray_sizing or auto_resize, not both in one repower request")

    if "tilt" in changes:
        lo, hi = ALLOWED_ORIENTATION["FieldTilt"]
        v = changes["tilt"]
        if type(v) is bool or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"tilt must be a finite number in [{lo}, {hi}]")
    if "azimuth" in changes:
        lo, hi = ALLOWED_ORIENTATION["FieldAzim"]
        v = changes["azimuth"]
        if type(v) is bool or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"azimuth must be a finite number in [{lo}, {hi}]")
    if any(k in changes for k in ("tilt", "azimuth")):
        if scene_info["shading_active"] or scene_info["module_layout_present"]:
            raise ValueError("Tilt/azimuth edits are blocked on active 3D shading or module_layout scenes to prevent desynchronization")
        if any((o.get("values") or {}).get("FieldType") != "FixedPlane" for o in orientations):
            raise ValueError("Tilt/azimuth edits require FixedPlane orientations")
        VariantStore._require_no_geometry(lines)
    if "tracking" in changes:
        if scene_info["shading_active"] or scene_info["module_layout_present"]:
            raise ValueError("Tracking controls cannot be modified while an active 3D shading or module_layout scene is attached")
        if cli_version is not None and cli_version not in CLI_TRACKING_BUILDS:
            raise ValueError("Tracking revision requires a verified PVsystCLI build: " + ", ".join(CLI_TRACKING_BUILDS))
        if not any((o.get("values") or {}).get("FieldType") in TRACKING_WRITABLE for o in orientations):
            raise ValueError("Tracking updates require a tracked orientation (e.g. UnlimTracking, TrackHorizNSAxis)")
        VariantStore._require_no_geometry(lines)

    comp_targets = _parse_component_targets(store, changes, subarrays, lines, comp_cache)
    arrays, _ = store._sections(lines)
    circ_inv = circuit_inventory(lines, arrays)
    inv_groups_by_sub: dict[int, list[dict]] = {}
    for g in circ_inv.get("inverter_groups", []):
        if g.get("subarray_id") is not None:
            inv_groups_by_sub.setdefault(int(g["subarray_id"]), []).append(g)
    inv_sub_by_id = {int(row["id"]): row for row in circ_inv.get("subarrays", [])}

    sizing_ovr: dict[int, dict] = {}
    if "subarray_sizing" in changes:
        valid_ids = {s["id"] for s in subarrays}
        for row in changes["subarray_sizing"]:
            sid = row["subarray_id"]
            if sid not in valid_ids:
                raise ValueError(f"subarray_sizing references unknown subarray_id={sid}")
            if sid in sizing_ovr:
                raise ValueError(f"Duplicate subarray_id={sid} in subarray_sizing")
            sizing_ovr[sid] = row

    auto_cfg = changes.get("auto_resize")
    if auto_cfg is not None:
        target_ids = set(auto_cfg.get("subarray_ids") or [s["id"] for s in subarrays])
        unknown = target_ids - {s["id"] for s in subarrays}
        if unknown:
            raise ValueError(f"auto_resize.subarray_ids contains unknown IDs: {sorted(unknown)}")
    else:
        target_ids = set()

    # Track shared-inverter subarrays so resizing stays blocked while compatible component-only OND swaps remain allowed.
    shared_sids: set[int] = set()
    ps_id_by_sub: dict[int, int] = {}
    for sub in subarrays:
        sid = sub["id"]
        inv_row = inv_sub_by_id.get(sid, {})
        ps_raw = (sub.get("inverter_state") or {}).get("PowerSharingInverterId", sub["values"].get("PowerSharingInverterId"))
        ps_id = int(ps_raw) if ps_raw is not None else -1
        ps_id_by_sub[sid] = ps_id
        if ps_id >= 0 or inv_row.get("shared_inverter_lines") or len(inv_groups_by_sub.get(sid, [])) != 1:
            shared_sids.add(sid)
    for sid in set(sizing_ovr) | target_ids:
        if sid in shared_sids:
            raise ValueError(
                f"Subarray {sid}: resizing requires an exclusive single InverterNode branch "
                "(shared-inverter or multi-group branches cannot be resized automatically)"
            )

    # Reconcile source DC kWp across readable & unreadable (database-only) PAN subarrays.
    src_dc_by_sub: dict[int, float | None] = {}
    src_mods_by_sub: dict[int, int] = {}
    for sub in subarrays:
        sid = sub["id"]
        mods = int(sub["values"]["NModSerie"]) * int(sub["values"]["NStringCh"])
        src_mods_by_sub[sid] = mods
        src_w = comp_targets[sid]["source_pan_meta"].get("pnom_w")
        src_dc_by_sub[sid] = (mods * float(src_w) / 1000.0) if src_w else None

    unknown_sids = [sid for sid, val in src_dc_by_sub.items() if val is None]
    distinct_unknown_pans = {comp_targets[sid]["source_pan"].casefold() for sid in unknown_sids}
    if unknown_sids:
        known_dc = sum(val for val in src_dc_by_sub.values() if val is not None)
        rem_dc = float(nominal_dc_power_kw) - known_dc
        if rem_dc <= 0:
            raise ValueError(
                f"Readable source subarrays total {known_dc:.2f} kWp >= nominal_dc_power_kw ({nominal_dc_power_kw:g} kWp), "
                "leaving no capacity for database-only PAN subarray(s)"
            )
        unknown_mods = max(1, sum(src_mods_by_sub[sid] for sid in unknown_sids))
        for sid in unknown_sids:
            src_dc_by_sub[sid] = rem_dc * (src_mods_by_sub[sid] / unknown_mods)
    total_src_dc = sum(float(v) for v in src_dc_by_sub.values())

    targeted_src_dc = max(1e-6, sum(float(src_dc_by_sub[sid]) for sid in target_ids)) if target_ids else total_src_dc
    req_target_dc = auto_cfg.get("target_dc_kw") if auto_cfg else None
    dc_by_orient: dict[int, float] = {}
    for sub in subarrays:
        oid = int(sub["values"]["NoOrientation"])
        dc_by_orient[oid] = dc_by_orient.get(oid, 0.0) + float(src_dc_by_sub[sub["id"]])

    has_transformers = any(
        node.kind == "TransformerNode"
        for root_n in circuit_nodes(lines)
        for node in _walk_nodes(root_n)
    )

    planned_subs: list[dict] = []
    warnings: list[str] = []
    split_asym_spec: dict | None = None

    for sub in subarrays:
        sid = sub["id"]
        vals = sub["values"]
        oid = int(vals["NoOrientation"])
        comp = comp_targets[sid]
        old_series, old_strings = int(vals["NModSerie"]), int(vals["NStringCh"])
        old_inv, old_mppt = int(vals["NInverter"]), int(vals["NInvMPPT"])
        old_pnom_mppt = float(vals.get("PNomAC_InMPPT") or 0.0)
        independent = bool(vals.get("Flags") and int(vals["Flags"][1:], 16) & 0x0400)

        new_series, new_strings, new_inv, new_mppt = old_series, old_strings, old_inv, old_mppt
        new_pnom_mppt = old_pnom_mppt
        ond_ports = comp["ond_meta"].get("nb_mppt")
        ond_ac = comp["ond_meta"].get("pnom_ac_kw")
        if comp["target_ond"] != comp["source_ond"] and ond_ac:
            if not independent:
                new_pnom_mppt = round(float(ond_ac), 3)
            else:
                new_pnom_mppt = round(float(ond_ac) / max(1, ond_ports or 1), 3)

        split_dc_override: float | None = None
        is_asym_split = False
        if sid in sizing_ovr:
            ovr = sizing_ovr[sid]
            new_series = ovr.get("n_mod_serie") or old_series
            new_strings = ovr.get("n_string_ch") or old_strings
            new_inv = ovr.get("n_inverter") or old_inv
            if not independent:
                if ovr.get("n_inv_mppt") not in (None, 1):
                    raise ValueError(f"Subarray {sid}: ordinary mode (Flags bit $0400 clear) requires n_inv_mppt=1")
                new_mppt = 1
            elif ovr.get("n_inv_mppt") is not None:
                new_mppt = int(ovr["n_inv_mppt"])
            elif ovr.get("n_inverter") is not None or comp["target_ond"] != comp["source_ond"]:
                ports = ond_ports or max(1, round(old_mppt / max(1, old_inv)))
                new_mppt = max(new_inv, new_inv * int(ports))
        elif sid in target_ids and auto_cfg is not None:
            share = float(src_dc_by_sub[sid]) / targeted_src_dc
            sub_target_dc = (float(req_target_dc) * share) if req_target_dc is not None else float(src_dc_by_sub[sid])
            mod_area, mod_w = comp["pan_meta"].get("area_m2"), comp["pan_meta"].get("pnom_w")
            orient_area = scene_info["collector_area_by_orient_m2"].get(oid, 0.0)
            if vals.get("NoOrientation2"):
                oid2 = int(vals["NoOrientation2"])
                area2 = scene_info["collector_area_by_orient_m2"].get(oid2, 0.0)
                if orient_area > 0 and area2 > 0:
                    raw_str1 = int(vals.get("NStrOrient1") or old_strings)
                    frac1 = (raw_str1 / old_strings) if (0 < raw_str1 < old_strings) else 0.5
                    orient_area = min(orient_area / max(1e-6, frac1), area2 / max(1e-6, 1.0 - frac1))
                else:
                    orient_area = max(orient_area, area2)
            if orient_area <= 0 and scene_info["collector_area_m2"] > 0 and len(orientations) == 1:
                orient_area = scene_info["collector_area_m2"]
            sub_area_limit = orient_area * (float(src_dc_by_sub[sid]) / max(1e-6, dc_by_orient.get(oid, float(src_dc_by_sub[sid]))))
            max_mods_limit: int | None = None
            if scene_info["shading_active"] and sub_area_limit > 0 and mod_area and mod_w and auto_cfg.get("fit_3d_area"):
                max_mods_limit = max(1, math.floor(sub_area_limit / mod_area))
                max_dc = max_mods_limit * (float(mod_w) / 1000.0)
                if sub_target_dc > max_dc + 1e-6:
                    warnings.append(
                        f"Subarray {sid}: auto_resize capped target DC from {sub_target_dc:.2f} kWp "
                        f"to {max_dc:.2f} kWp ({max_mods_limit} modules) inside 3D collector area ({sub_area_limit:.2f} m2)."
                    )
                    sub_target_dc = max_dc

            can_split_asym = (
                independent
                and bool(auto_cfg.get("allow_asymmetric_mppt", True))
                and len(subarrays) == 1
                and not scene_info["shading_active"]
                and not has_transformers
                and orient_by_id[oid]["values"].get("FieldType") != "Dome"
            )
            eff_cap_mods = max_mods_limit
            eff_target_dc = sub_target_dc
            sized = None
            fixed_used_2 = compute_fixed_orient_area(subarrays, comp_targets, target_ids, sizing_ovr)
            for _step in range(16):
                sized_cand = _run_suggest_sizing_with_fallback(
                    store, pan_name=comp["target_pan"], ond_name=comp["target_ond"],
                    target_dc_kw=eff_target_dc, auto_cfg=auto_cfg, allow_asymmetric=can_split_asym, max_modules=eff_cap_mods,
                )
                rec_c = sized_cand["recommended"]
                if not (scene_info["shading_active"] and auto_cfg.get("fit_3d_area") and vals.get("NoOrientation2") and mod_area):
                    sized = sized_cand
                    break
                c_series, c_strings = int(rec_c["series_modules"]), int(rec_c["string_count"])
                c_oid2 = int(vals["NoOrientation2"])
                a1_lim = max(0.0, scene_info["collector_area_by_orient_m2"].get(oid, 0.0) - fixed_used_2.get(oid, 0.0))
                a2_lim = max(0.0, scene_info["collector_area_by_orient_m2"].get(c_oid2, 0.0) - fixed_used_2.get(c_oid2, 0.0))
                if a1_lim <= 0 or a2_lim <= 0 or c_strings < 2:
                    sized = sized_cand
                    break
                c_old_o1 = int(vals.get("NStrOrient1") or max(1, old_strings // 2))
                c_n1 = max(1, min(c_strings - 1, round(c_strings * (c_old_o1 / max(2, old_strings))))) if c_strings != old_strings else int(vals.get("NStrOrient1") or c_strings)
                f1, f2 = max(1e-6, c_n1 / c_strings), max(1e-6, (c_strings - c_n1) / c_strings)
                c_area = c_series * c_strings * float(mod_area)
                if (c_area * f1 <= a1_lim * 1.005) and (c_area * f2 <= a2_lim * 1.005):
                    sized = sized_cand
                    break
                face_cap = math.floor(min((a1_lim * 1.005) / (f1 * float(mod_area)), (a2_lim * 1.005) / (f2 * float(mod_area))))
                eff_cap_mods = max(1, min((c_series * c_strings) - c_series, face_cap))
                eff_target_dc = eff_cap_mods * (float(mod_w) / 1000.0)
            if sized is None:
                sized = _run_suggest_sizing_with_fallback(
                    store, pan_name=comp["target_pan"], ond_name=comp["target_ond"],
                    target_dc_kw=eff_target_dc, auto_cfg=auto_cfg, allow_asymmetric=can_split_asym, max_modules=eff_cap_mods,
                )
            rec = sized["recommended"]
            new_series = int(rec["series_modules"])
            new_strings = int(rec["string_count"])
            new_inv = int(rec["inverter_count"])
            if rec.get("asymmetric_mppt"):
                allocs = rec.get("subarray_allocations") or []
                if not allocs:
                    raise ValueError(f"Subarray {sid}: asymmetric MPPT sizing produced no subarray_allocations")
                for a_idx, alloc in enumerate(allocs, start=1):
                    a_str, a_mppt, a_inv = int(alloc["n_string_ch"]), int(alloc["n_inv_mppt"]), int(alloc["n_inverter"])
                    if a_mppt < a_inv or a_str % a_mppt != 0:
                        raise ValueError(f"Subarray {sid} split part {a_idx}: invalid MPPT/string allocation ({a_mppt} MPPT, {a_str} strings)")
                new_mppt = sum(int(a["n_inv_mppt"]) for a in allocs)
                split_asym_spec = {"subarray_id": sid, "recommended": rec, "comp": comp, "vals": vals}
                split_dc_override = float(rec["installed_dc_kw"])
                is_asym_split = True
            else:
                new_mppt = (int(rec["inverter_count"]) * int(rec["mppt_per_inverter"])) if independent else 1
        elif comp["target_ond"] != comp["source_ond"] and independent and ond_ports is not None and sid not in shared_sids:
            expected_mppt = new_inv * int(ond_ports)
            if expected_mppt != old_mppt:
                if new_strings % expected_mppt == 0:
                    new_mppt = expected_mppt
                else:
                    raise ValueError(
                        f"Subarray {sid}: replacement OND {comp['target_ond']} has {ond_ports} MPPT inputs per inverter "
                        f"({expected_mppt} total), which does not evenly divide {new_strings} strings; pass auto_resize or subarray_sizing"
                    )

        # Verify circuit divisibility & physical OND MPPT port cap right here in planning
        if not is_asym_split:
            if not independent and new_strings % new_inv != 0:
                raise ValueError(f"Subarray {sid}: NStringCh ({new_strings}) must be divisible by NInverter ({new_inv})")
            if independent and (new_mppt % new_inv != 0 or new_strings % new_mppt != 0):
                raise ValueError(
                    f"Subarray {sid}: NInvMPPT ({new_mppt}) must be divisible by NInverter ({new_inv}) "
                    f"and divide NStringCh ({new_strings})"
                )
            if independent and sid not in shared_sids and ond_ports is not None and (
                sid in sizing_ovr or comp["target_ond"] != comp["source_ond"] or sid in target_ids
            ):
                max_ports = new_inv * int(ond_ports)
                if new_mppt > max_ports:
                    raise ValueError(
                        f"Subarray {sid}: n_inv_mppt ({new_mppt}) exceeds OND physical MPPT capacity ({new_inv} x {ond_ports} = {max_ports})"
                    )

        # Hard electrical voltage limit check on readable target PAN+OND pairs whenever hardware/series changed
        hw_or_series_changed = (
            comp["target_pan"] != comp["source_pan"]
            or comp["target_ond"] != comp["source_ond"]
            or new_series != old_series
            or sid in sizing_ovr
        )
        pan_m, ond_m = comp["pan_meta"], comp["ond_meta"]
        if hw_or_series_changed and pan_m.get("readable") and ond_m.get("readable"):
            voc_stc = pan_m.get("voc_stc")
            design_min_t = float((auto_cfg or {}).get("design_min_temperature_c", -10.0))
            beta_pct = pan_m.get("voc_beta_pct")
            if voc_stc and beta_pct is not None:
                cold_voc = round(max(float(voc_stc), float(voc_stc) * (1.0 + (float(beta_pct) / 100.0) * (design_min_t - 25.0))), 3)
            else:
                cold_voc = pan_m.get("cold_voc_v") or voc_stc
            vmp_stc = pan_m.get("vmp_stc")
            vabs_max, vmax_iec = ond_m.get("vabs_max"), pan_m.get("vmax_iec")
            vmpp_min, vmpp_max = ond_m.get("vmpp_min"), ond_m.get("vmpp_max")
            if cold_voc and vabs_max and new_series * float(cold_voc) > float(vabs_max) + 1e-6:
                raise ValueError(
                    f"Subarray {sid}: {new_series} x cold Voc ({design_min_t:g} C = {float(cold_voc):.2f} V, total {new_series * float(cold_voc):.1f} V) "
                    f"exceeds inverter VAbsMax ({float(vabs_max):.1f} V)"
                )
            if cold_voc and vmax_iec and new_series * float(cold_voc) > float(vmax_iec) + 1e-6:
                raise ValueError(
                    f"Subarray {sid}: {new_series} x cold Voc ({design_min_t:g} C = {float(cold_voc):.2f} V) exceeds module VMaxIEC ({float(vmax_iec):.1f} V)"
                )
            if vmp_stc and vmpp_max and new_series * float(vmp_stc) > float(vmpp_max) + 1e-6:
                raise ValueError(
                    f"Subarray {sid}: string STC Vmp ({new_series * float(vmp_stc):.1f} V) exceeds inverter VMPPMax ({float(vmpp_max):.1f} V)"
                )
            if vmp_stc and vmpp_min and new_series * float(vmp_stc) < float(vmpp_min) - 1e-6:
                raise ValueError(
                    f"Subarray {sid}: string STC Vmp ({new_series * float(vmp_stc):.1f} V) is below inverter VMppMin ({float(vmpp_min):.1f} V)"
                )

        new_mods = new_series * new_strings
        mod_area, mod_w = comp["pan_meta"].get("area_m2"), comp["pan_meta"].get("pnom_w")
        if split_dc_override is not None:
            est_dc_kw = split_dc_override
        elif mod_w:
            est_dc_kw = round(new_mods * float(mod_w) / 1000.0, 4)
        elif comp["target_pan"] == comp["source_pan"] and new_mods != src_mods_by_sub[sid]:
            if len(distinct_unknown_pans) > 1:
                raise ValueError(
                    f"Subarray {sid}: cannot infer revised DC power when resizing one of multiple distinct unreadable database PAN models"
                )
            est_dc_kw = round(float(src_dc_by_sub[sid]) * (new_mods / max(1, src_mods_by_sub[sid])), 4)
        else:
            est_dc_kw = round(float(src_dc_by_sub[sid]), 4)

        oid2 = int(vals["NoOrientation2"]) if vals.get("NoOrientation2") else None
        if oid2 is not None and new_strings != old_strings:
            if new_strings < 2:
                raise ValueError(f"Subarray {sid}: mixed orientation requires at least 2 strings (got {new_strings})")
            old_o1 = int(vals.get("NStrOrient1") or max(1, old_strings // 2))
            n_str_o1 = max(1, min(new_strings - 1, round(new_strings * (old_o1 / max(2, old_strings)))))
        else:
            n_str_o1 = int(vals.get("NStrOrient1") or new_strings) if oid2 is not None else new_strings

        planned_subs.append({
            "id": sid,
            "comment": comp.get("comment") or sub.get("comment") or f"Subarray {sid}",
            "orientation_id": oid,
            "orientation_id_2": oid2,
            "n_str_orient_1": n_str_o1,
            "power_sharing_inverter_id": ps_id_by_sub[sid],
            "before_pan": comp["source_pan"],
            "before_ond": comp["source_ond"],
            "before": {
                "pan": comp["source_pan"], "ond": comp["source_ond"],
                "n_mod_serie": old_series, "n_string_ch": old_strings,
                "n_inverter": old_inv, "n_inv_mppt": old_mppt,
                "modules": old_series * old_strings, "dc_kw": round(float(src_dc_by_sub[sid]), 4),
            },
            **comp,
            "n_mod_serie": new_series, "n_string_ch": new_strings, "n_inverter": new_inv,
            "n_inv_mppt": new_mppt, "pnom_ac_in_mppt": new_pnom_mppt, "independent_mppt": independent,
            "modules": new_mods,
            "area_m2": (new_mods * float(mod_area)) if mod_area else None,
            "dc_kw": est_dc_kw,
        })

    # Validate compatible shared-inverter groups after per-subarray swaps
    ps_groups: dict[int, list[dict]] = {}
    for ps_sub in planned_subs:
        ps_id = ps_sub["power_sharing_inverter_id"]
        if ps_id >= 0:
            ps_groups.setdefault(ps_id, []).append(ps_sub)
    for ps_id, members in ps_groups.items():
        if len({m["target_ond"].casefold() for m in members}) != 1:
            raise ValueError(f"PowerSharingInverterId={ps_id}: all shared member subarrays must use the same target_ond")
        m_ond_ports = members[0]["ond_meta"].get("nb_mppt")
        grp_inv = members[0]["n_inverter"]
        if m_ond_ports is not None and sum(m["n_inv_mppt"] for m in members) > grp_inv * int(m_ond_ports):
            raise ValueError(
                f"PowerSharingInverterId={ps_id}: total member NInvMPPT ({sum(m['n_inv_mppt'] for m in members)}) "
                f"exceeds target OND physical ports ({grp_inv} x {m_ond_ports})"
            )

    # Smart 3D Shading & pvModuleLayout Guard
    module_geo_changed = any(
        s["target_pan"] != s["source_pan"]
        or s["n_mod_serie"] != s["before"]["n_mod_serie"]
        or s["n_string_ch"] != s["before"]["n_string_ch"]
        for s in planned_subs
    )
    module_count_changed = any(s["modules"] != s["before"]["modules"] for s in planned_subs)

    if scene_info["shading_active"] and scene_info["collector_area_m2"] > 0 and module_geo_changed:
        used_by_orient: dict[int, float] = {}
        total_known_area = 0.0
        for s in planned_subs:
            area_val = s["area_m2"]
            if area_val is None:
                continue
            total_known_area += float(area_val)
            if s.get("orientation_id_2") is not None and s["n_string_ch"] > 0:
                frac1 = s["n_str_orient_1"] / s["n_string_ch"]
                used_by_orient[s["orientation_id"]] = used_by_orient.get(s["orientation_id"], 0.0) + float(area_val) * frac1
                used_by_orient[s["orientation_id_2"]] = used_by_orient.get(s["orientation_id_2"], 0.0) + float(area_val) * (1.0 - frac1)
            else:
                used_by_orient[s["orientation_id"]] = used_by_orient.get(s["orientation_id"], 0.0) + float(area_val)
        by_orient_limits = scene_info["collector_area_by_orient_m2"]
        for oid, limit_area in by_orient_limits.items():
            known_oid_area = used_by_orient.get(oid, 0.0)
            if known_oid_area > limit_area * 1.005:
                raise ValueError(
                    f"Orientation {oid}: known revised PV module area ({known_oid_area:.2f} m2) exceeds existing 3D shading collector area "
                    f"({limit_area:.2f} m2). Set changes.auto_resize.fit_3d_area=True or reduce counts."
                )
        if total_known_area > scene_info["collector_area_m2"] * 1.005:
            raise ValueError(
                f"Known revised PV module area ({total_known_area:.2f} m2) exceeds existing 3D shading collector area "
                f"({scene_info['collector_area_m2']:.2f} m2). Set changes.auto_resize.fit_3d_area=True or reduce counts."
            )

    strip_ml = False
    if scene_info["module_layout_present"] and module_geo_changed:
        if policy == "block":
            raise ValueError(
                "Variant carries pvModuleLayout 3D electrical-shading bindings and PAN/string/module geometry changed. "
                "Keep OND/transformer/cabling/loss-only edits to preserve pvModuleLayout untouched, or set "
                "changes.scene_conflict_policy='strip_module_layout' or 'keep_with_warning'."
            )
        if policy == "strip_module_layout":
            strip_ml = True
            warnings.append("Stripped pvModuleLayout and disabled ShdElec electrical-shading flags ($20000100) after PAN/string geometry repowering.")
        else:
            warnings.append("Retained pvModuleLayout despite PAN/string geometry change (scene_conflict_policy='keep_with_warning'); inspect 3D partition alignment.")

    if scene_info["strict_table_bindings"] and module_count_changed and not strip_ml:
        if policy == "block":
            raise ValueError(
                "Existing 3D Dome / PVCollada table scene tightly binds module count per table. "
                "Preserve module counts (e.g. OND/transformer/loss swap) or set changes.scene_conflict_policy='keep_with_warning'."
            )
        warnings.append("Module count changed on a Dome/PVCollada 3D scene; verify 3D table partition alignment in the PVsyst report.")

    total_new_dc = sum(s["dc_kw"] for s in planned_subs)
    plan = {
        "subarrays": planned_subs, "split_asym_spec": split_asym_spec, "scene": scene_info,
        "strip_module_layout": strip_ml, "module_geometry_changed": module_geo_changed, "warnings": warnings,
        "revised_nominal_dc_kw": round(total_new_dc, 4) if total_new_dc > 0 else float(nominal_dc_power_kw),
        "baseline_nominal_dc_kw": round(total_src_dc, 4),
    }
    # In-memory full candidate synthesis & structural check right in preflight (dry_run=True safety).
    _, dry_warnings = apply_repower_to_variant_lines(store, list(lines), changes, plan)
    for w in dry_warnings:
        if w not in plan["warnings"]:
            plan["warnings"].append(w)
    return plan


def _preflight_revision(
    store, source_project, source_variant, new_project, new_variant, objective, year,
    nominal_dc_power_kw, power_source, changes, declarations, report_pages, dry_run,
    compare_with_baseline, baseline_csv_name, economics,
):
    """Validate and inspect once; the caller holds store.lock through execution."""
    if type(dry_run) is not bool: raise ValueError("Use a strict boolean dry_run")
    source_project, new_project = project_name(source_project), project_name(new_project)
    source_variant, new_variant = variant_id(source_variant), variant_id(new_variant)
    if not isinstance(objective, str) or not objective.strip() or len(objective) > 4000:
        raise ValueError("State the engineering objective in 1..4000 characters")
    if not isinstance(power_source, str) or not power_source.strip() or len(power_source) > 4000:
        raise ValueError("Declare the source of the nominal DC power in 1..4000 characters")
    if type(year) is not int or not 1969 <= year <= 2068: raise ValueError("Annual year must be an integer in 1969..2068")
    if (type(nominal_dc_power_kw) not in (int, float) or not math.isfinite(nominal_dc_power_kw) or nominal_dc_power_kw <= 0):
        raise ValueError("Declare a positive finite nominal DC power in kWp")
    if type(compare_with_baseline) is not bool:
        raise ValueError("compare_with_baseline must be a strict boolean")
    if baseline_csv_name is not None and not compare_with_baseline:
        raise ValueError("baseline_csv_name requires compare_with_baseline=True")
    if economics is not None and not compare_with_baseline:
        raise ValueError("economics requires compare_with_baseline=True")
    allowed_changes = {"tilt", "azimuth", "losses", "tracking", "storage", *BROWNFIELD_CHANGE_KEYS}
    if not isinstance(changes, dict) or set(changes) - allowed_changes:
        raise ValueError("Use supported explicit orientation, loss, tracking, storage, or brownfield repower changes")
    if report_pages is not None: validate_report_pages(report_pages)
    original = store.inspect_project(source_project)
    assert_no_pending_synthetic_bootstrap(store, source_project)
    if source_variant not in original["variants"]: raise ValueError("Source variant is missing")
    if new_variant in original["variants"]: raise ValueError("Choose a new variant absent from the source project")
    if any(store._belongs_to_project(p, new_project) for p in store._root().iterdir()):
        raise FileExistsError("Choose a new isolated project name")
    source_handoff = build_project_handoff(store, project=source_project, variant=source_variant, declarations=declarations)
    if source_handoff["status"] == "blocked": raise ValueError("Source handoff is blocked: " + str(source_handoff["issues"]))
    parameters = store.inspect_parameters(source_project, source_variant)
    structure = store.validate_structure(source_project, source_variant)
    if structure["valid"] is not True or structure["system_type"] != "Grid":
        raise ValueError("Revision supports valid Grid designs")
    _, lines = store._text(store._read(store._path(source_project, source_variant)))
    blocks = objects("".join(lines))
    return source_project, source_variant, new_project, new_variant, original, source_handoff, parameters, lines, blocks


def execute_repower_revision(
    cli, store, *, source_project: str, source_variant: str, new_project: str, new_variant: str,
    objective: str, year: int, nominal_dc_power_kw: float, power_source: str, changes: dict,
    declarations: dict | None = None, report_pages: list[str] | None = None, dry_run: bool = True,
    compare_with_baseline: bool = False, baseline_csv_name: str | None = None, economics: dict | None = None,
) -> RepowerResult:
    """Preflight, apply, simulate, and optionally A/B compare a brownfield repowering revision."""
    return _run_repower(
        cli, store, None, source_project=source_project, source_variant=source_variant,
        new_project=new_project, new_variant=new_variant, objective=objective, year=year,
        nominal_dc_power_kw=nominal_dc_power_kw, power_source=power_source, changes=changes,
        declarations=declarations, report_pages=report_pages, dry_run=dry_run,
        compare_with_baseline=compare_with_baseline, baseline_csv_name=baseline_csv_name, economics=economics,
    )


def _run_repower(cli, store, snapshot, *, source_project, source_variant, new_project, new_variant,
                 objective, year, nominal_dc_power_kw, power_source, changes, declarations,
                 report_pages, dry_run, compare_with_baseline, baseline_csv_name, economics) -> RepowerResult:
    record: dict[str, Any] = {
        "schema_version": 1, "operation": "engineering_revision", "scope": "brownfield_repowering",
        "dry_run": dry_run, "status": "blocked", "stage": "preflight",
        "native_consumption_verified": False, "issues": [], "warnings": [], "changes": [],
    }
    comp_cache: dict[tuple[str, str], tuple[dict | None, dict]] = {}
    with store.lock if snapshot is None else nullcontext():
        try:
            if snapshot is None:
                snapshot = _preflight_revision(
                    store, source_project, source_variant, new_project, new_variant, objective, year,
                    nominal_dc_power_kw, power_source, changes, declarations, report_pages, dry_run,
                    compare_with_baseline, baseline_csv_name, economics,
                )
            (source_project, source_variant, new_project, new_variant, original,
             source_handoff, parameters, lines, blocks) = snapshot
            if any(b.object_type == "pvGridStorage" for b in blocks):
                raise ValueError("Brownfield repowering currently excludes pvGridStorage variants; use storage updates instead")
            if next(b for b in blocks if not b.path).one("PRCorrTemp")[1] != "False":
                raise ValueError("Standard annual grid PR requires PRCorrTemp=False")

            for opt in ("input-sfi-file", "start-date", "end-date", "time-step", "site", "input-met-file"):
                cli._require("run-simulation", opt)
            license_state = cli.license_info()
            needed_runs = 2 if (compare_with_baseline and not baseline_csv_name) else 1
            if license_state.get("status") == "TRIAL" and (license_state.get("remaining_executions") or 0) < needed_runs:
                raise ValueError(f"PVsystCLI trial requires {needed_runs} remaining execution(s); found {license_state.get('remaining_executions')}")
            version = cli.version()

            plan = _plan_repower(store, lines, parameters, changes, float(nominal_dc_power_kw), comp_cache, cli_version=version)
            record["warnings"].extend(plan["warnings"])
            for s in plan["subarrays"]:
                b = s["before"]
                for fld, bk, ak in (
                    ("PVModule", b["pan"], s["target_pan"]),
                    ("GInverter", b["ond"], s["target_ond"]),
                    ("NModSerie", b["n_mod_serie"], s["n_mod_serie"]),
                    ("NStringCh", b["n_string_ch"], s["n_string_ch"]),
                    ("NInverter", b["n_inverter"], s["n_inverter"]),
                ):
                    if bk != ak:
                        record["changes"].append({"field": f"subarrays.{s['id']}.{fld}", "before": bk, "after": ak})
            for k in sorted(set(changes) - {"components", "subarray_sizing", "auto_resize", "scene_conflict_policy"}):
                record["changes"].append({"field": k, "before": "source", "after": changes[k]})

            assets, db_refs, baseline_db_refs = _collect_source_assets(
                store, original, source_project, source_variant, plan["subarrays"], comp_cache
            )
            calendar = inspect_met_calendar(_asset_path(store, "Meteo", assets["meteo"]["name"], "workspace"), year)
            if calendar["issues"]:
                raise ValueError("Weather calendar: " + "; ".join(calendar["issues"]))
            record["warnings"].extend(calendar["warnings"])
            record["input_assets"], record["database_references"] = assets, db_refs
            record["baseline_database_references"] = baseline_db_refs

            prefix = f"{Path(new_project).stem}_engineering_{year}"
            paths = {
                kind: workspace_file(store.workspace, folder, prefix + extension, extension)
                for kind, folder, extension in (("manifest", "Results", ".json"), ("csv", "Results", ".csv"),
                                                ("pdf", "Results", ".pdf"), ("sfi", "Models", ".SFI"))
            }
            if any(p.exists() for p in paths.values()):
                raise FileExistsError("An engineering output already exists; choose a new project name")
            is_generic_ref = calendar.get("coverage") == "generic_reference"
            expected_sim_year = 1990 if is_generic_ref else year
            if baseline_csv_name:
                b_check = check_baseline_csv_binding(
                    store, baseline_csv_name,
                    source_project=source_project, source_variant=source_variant,
                    site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                )
                try:
                    annual_summary(b_check["csv_path"], expected_sim_year, plan["baseline_nominal_dc_kw"])
                except csv.Error as exc:
                    raise ValueError(f"Malformed baseline CSV '{baseline_csv_name}': {exc}") from exc
                if b_check["warning"]:
                    record["warnings"].append(b_check["warning"])
            elif compare_with_baseline:
                stem = Path(new_project).stem
                if any(p.exists() for p in (
                    workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf"),
                )):
                    raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")
            if economics is not None:
                preflight_repower_economics(store.workspace, economics, plan["baseline_nominal_dc_kw"], plan["revised_nominal_dc_kw"])

            record.update(
                status="ready", source_project=source_project, source_variant=source_variant,
                working_project=new_project, working_variant=new_variant, year=year, objective=objective,
                nominal_dc_power_kw=plan["revised_nominal_dc_kw"], baseline_nominal_dc_kw=plan["baseline_nominal_dc_kw"],
                power_source=power_source, requested_changes=changes, economic_assumptions=economics, repower_plan=plan,
                source_handoff=source_handoff, source_files=original["files"],
                artifacts={kind: str(p) for kind, p in paths.items()}, cli_version=version,
                license=license_state, report_pages=report_pages,
            )
            if db_refs:
                record["warnings"].append("Inherited native database model contents are uninspected.")
        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, InvalidOperation, PVsystError, subprocess.TimeoutExpired) as exc:
            record["issues"].append(str(exc))
            return record

        if dry_run:
            return record

        def save(stage=None, first=False):
            if stage:
                record.update(status="running", stage=stage)
            write_json(paths["manifest"], record, first=first)

        manifest_owned = False
        try:
            from pvsyst_auto.workflows.revision import _check_assets

            save("clone", first=True)
            manifest_owned = True
            if store.inspect_project(source_project)["files"] != original["files"]:
                raise ValueError("Source changed after preflight")
            _check_assets(store, record)
            store.clone_project(source_project, new_project)
            save("revision")
            cloned = store.clone(new_project, source_variant, new_variant)
            target_vc = store._path(new_project, new_variant)
            raw_vc = store._read(target_vc)
            if hashlib.sha256(raw_vc).hexdigest() != cloned["sha256"]:
                raise ValueError("Cloned target variant changed on disk before repowering write")
            _, vc_lines = store._text(raw_vc)
            updated_lines, mut_warnings = apply_repower_to_variant_lines(store, vc_lines, changes, plan)
            for w in mut_warnings:
                if w not in record["warnings"]:
                    record["warnings"].append(w)
            out_text = "".join(updated_lines).lstrip("\ufeff")
            prefix = b"\xef\xbb\xbf" if (raw_vc.startswith(b"\xef\xbb\xbf") or not out_text.isascii()) else b""
            store._replace_checked(target_vc, raw_vc, prefix + out_text.encode("utf-8"))
            record["revision"] = {**cloned, "sha256": fingerprint(target_vc)}
            record["working_files"] = store.inspect_project(new_project)["files"]
            record["input_handoff"] = build_project_handoff(store, project=new_project, variant=new_variant, declarations=declarations)
            if record["input_handoff"]["status"] == "blocked":
                raise ValueError("Revised input handoff is blocked: " + str(record["input_handoff"]["issues"]))

            save("simulation")
            _check_assets(store, record)
            variables = list(VAR_GROUPS["all_common"])
            if "ac_cabling" in changes:
                variables.extend(["viEAcOhmL", "viEMVOhmL", "viEHVOhmL", "viEMVTrfL", "viEHVTrfL"])
            if "transformers" in changes:
                saved_trf = store.inspect_parameters(new_project, new_variant)["transformers"]
                record["transformer_readback"] = {"source": parameters["transformers"], "saved": saved_trf}
                variables.append("viEMVTrfL")
                if saved_trf.get("nested") or parameters["transformers"].get("nested"):
                    variables.append("viEHVTrfL")
            if any(o["values"].get("FieldType") not in ("FixedPlane", None) for o in parameters["orientations"]) or plan["scene"]["shading_active"]:
                if "viGlobShd" not in variables:
                    variables.append("viGlobShd")
            variables = effect_variables(variables, {"changes":changes})
            build_sfi(paths["sfi"], variables)
            record["output_definition"] = {"name": paths["sfi"].name, "sha256": fingerprint(paths["sfi"]),
                                           "generic_reference": is_generic_ref, "variables": variables}
            site_path = _asset_path(store, "Sites", assets["site"]["name"], "workspace")
            met_path = _asset_path(store, "Meteo", assets["meteo"]["name"], "workspace")
            run = cli.run_simulation(
                new_project, new_variant, sfi=paths["sfi"], out_csv=paths["csv"], report_pdf=paths["pdf"],
                site=site_path, met=met_path, time_step="hour",
                start_date=None if is_generic_ref else f"{year}.01.01",
                end_date=None if is_generic_ref else f"{year}.12.31",
                report_language="en", report_pages=report_pages, log_level=3,
            )
            record["run"] = run
            save("results")
            record["native_context"] = verify_native_csv_context(
                paths["csv"],
                {"Project": new_project, "Simulation variant": Path(new_project).stem + "." + new_variant,
                 "Geographical Site": assets["site"]["name"], "Weather data": assets["meteo"]["name"]},
                mismatch_message="Native output identifies a different project/variant/site/weather",
            )
            record["metrics"] = annual_summary(paths["csv"], expected_sim_year, plan["revised_nominal_dc_kw"])
            if "ac_cabling" in changes and not record["metrics"].get("ac_cable_loss_kwh"):
                record["metrics"]["diagnostic_flags"].append("AC cable loss is missing or zero. Review EACOhmL and the equipment data")
            if is_generic_ref and expected_sim_year != year:
                record["metrics"]["requested_year"] = year
                record["simulated_year"] = expected_sim_year
            count, headers = 0, []
            for headers, row in iter_result_csv(paths["csv"], strict=True):
                if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in row[1:]):
                    raise ValueError("Native output contains missing or nonfinite numeric data")
                count += 1
            verify_pdf_header(paths["pdf"])
            record["result_files"] = {"csv": record["metrics"]["sha256"], "pdf": fingerprint(paths["pdf"])}
            record["warnings"].extend(run.get("warnings", []))
            record["warnings"].extend(record["metrics"].get("diagnostic_flags", []))

            if compare_with_baseline:
                save("baseline_comparison")
                _check_assets(store, record)
                record["baseline_vs_revised"] = build_baseline_comparison(
                    cli, store,
                    source_project=source_project, source_variant=source_variant,
                    new_project=new_project, new_variant=new_variant,
                    year=year, site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                    baseline_dc_kw=plan["baseline_nominal_dc_kw"], revised_dc_kw=plan["revised_nominal_dc_kw"],
                    revised_metrics={**record["metrics"], "csv_path": str(paths["csv"])},
                    baseline_csv_name=baseline_csv_name, economics=economics, variables=variables,
                    baseline_inputs_verified=(len(baseline_db_refs) == 0),
                    generic_reference=is_generic_ref,
                )
                for w in record["baseline_vs_revised"].get("warnings", []):
                    if w not in record["warnings"]:
                        record["warnings"].append(w)

            record.update(stage="completed", native_consumption_verified=True, hourly_rows=count, numeric_columns=headers[1:])
            check_effects = record_effects(record, paths["csv"], {"changes":changes}, saved_variant=(store, new_project, new_variant))
            unverified_base = (
                bool(compare_with_baseline)
                and record.get("baseline_vs_revised", {}).get("source", {}).get("historical_input_binding_verified") is False
            )
            review = (
                check_effects or record["database_references"] or run.get("warnings") or calendar["warnings"]
                or record["metrics"].get("diagnostic_flags")
                or source_handoff.get("review_items") or source_handoff.get("missing_items")
                or unverified_base or record.get("baseline_vs_revised", {}).get("warnings")
            )
            record["status"] = "needs_review" if review else "completed"
        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, InvalidOperation, PVsystError, subprocess.TimeoutExpired) as exc:
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(str(exc))[-12000:])
        except BaseException as exc:
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(f"{type(exc).__name__}: {exc}")[-12000:])
            if manifest_owned:
                try:
                    save()
                except Exception:
                    pass
            raise

        try:
            record["source_preserved"] = store.inspect_project(source_project)["files"] == original["files"]
            if not record["source_preserved"]:
                record.update(status="failed", native_consumption_verified=False, error="Source changed during the engineering task")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            record.update(status="failed", native_consumption_verified=False, error=str(exc))
        record["recovery"] = "Retain the isolated project and outputs for review; no automatic retry, overwrite, deletion or rollback. Use a new project name for a new execution."
        if manifest_owned:
            save()
        return record

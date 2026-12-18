"""Validation and source-capacity calculations for brownfield repowering."""
from __future__ import annotations

import math

from pvsyst_auto.project.tracking import WRITABLE as TRACKING_WRITABLE
from pvsyst_auto.project.variant_updates import ALLOWED_ORIENTATION
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.validation import CLI_TRACKING_BUILDS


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


def _scene_policy(changes, scene_info, orientations, lines, cli_version):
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
    return policy


def _sizing_requests(changes, subarrays):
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
    return sizing_ovr, auto_cfg, target_ids


def _index_inverter_groups(circ_inv):
    inv_groups_by_sub: dict[int, list[dict]] = {}
    for g in circ_inv.get("inverter_groups", []):
        if g.get("subarray_id") is not None:
            inv_groups_by_sub.setdefault(int(g["subarray_id"]), []).append(g)
    inv_sub_by_id = {int(row["id"]): row for row in circ_inv.get("subarrays", [])}
    return inv_groups_by_sub, inv_sub_by_id


def _shared_inverters(subarrays, inv_sub_by_id, inv_groups_by_sub, sizing_ovr, target_ids):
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
    return shared_sids, ps_id_by_sub


def _source_capacity(subarrays, comp_targets, nominal_dc_power_kw):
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
    return src_dc_by_sub, src_mods_by_sub, distinct_unknown_pans, total_src_dc


def _validate_shared_groups(planned_subs):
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


def _validate_scene_capacity(planned_subs, scene_info, policy, warnings):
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
    return module_geo_changed, strip_ml

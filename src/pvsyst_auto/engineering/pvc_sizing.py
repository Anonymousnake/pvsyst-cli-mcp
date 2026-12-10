"""Read-only .pvc 3D multi-orientation inspection and explicit spec.subarrays sizing assistant."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.engineering.sizing import (
    DEFAULT_ALPHA_ISC_PCT_PER_C,
    DEFAULT_BETA_VMP_PCT_PER_C,
    _infer_beta_voc_pct,
    _inspect_ond_mppt_limits,
    _resolve_loose_component,
    inspect_pan_ond_envelope,
)
from pvsyst_auto.scene.cad_import import parse_pvc_141
from pvsyst_auto.scene.pvc_clustering import build_pvc_explicit_subarray_blocks, cluster_fixed_pvc_orientations
from pvsyst_auto.validation import finite_number


def _choose_cluster_stringing(
    max_modules: int,
    *,
    s_soft_min: int,
    s_strict_min: int,
    s_strict_max: int,
    s_ideal: int,
    target_modules: int | None = None,
) -> tuple[int, int] | None:
    """Pick (n_mod_serie, n_string_ch) with n_mod_serie * n_string_ch <= max_modules."""
    if max_modules < s_soft_min or s_soft_min > s_strict_max:
        return None
    cap = min(max_modules, target_modules) if (target_modules is not None and target_modules >= s_soft_min) else max_modules
    best: tuple[tuple[int, int, int, int, int], tuple[int, int]] | None = None
    for s in range(s_soft_min, min(s_strict_max, cap) + 1):
        n_str = cap // s
        if n_str < 1:
            continue
        placed = s * n_str
        in_strict = 1 if s_strict_min <= s <= s_strict_max else 0
        # Prefer: 1) higher placed modules (full-fill), 2) inside strict MPPT window,
        # 3) closer to s_ideal, 4) fewer strings for cleaner MPPT allocation.
        if target_modules is not None:
            gap = -abs(placed - cap)
        else:
            gap = placed
        score = (
            1 if (placed >= int(cap * 0.92)) else 0,
            in_strict,
            gap,
            -abs(s - s_ideal),
            -n_str,
        )
        if best is None or score > best[0]:
            best = (score, (s, n_str))
    return best[1] if best is not None else None


def _split_orientation_mppt_blocks(
    orientation_id: int,
    label: str,
    n_mod_serie: int,
    n_strings: int,
    max_str_per_mppt: int,
) -> list[dict[str, Any]]:
    """Split an orientation's strings into 1..2 PVsyst-valid uniform-strings-per-MPPT blocks."""
    mppts = max(1, math.ceil(n_strings / max(1, max_str_per_mppt)))
    q, rem = divmod(n_strings, mppts)
    blocks: list[dict[str, Any]] = []
    if rem == 0:
        blocks.append({
            "orientation_id": orientation_id,
            "label": label,
            "n_mod_serie": n_mod_serie,
            "n_string_ch": n_strings,
            "n_inv_mppt": mppts,
        })
    else:
        blocks.append({
            "orientation_id": orientation_id,
            "label": f"{label}_A",
            "n_mod_serie": n_mod_serie,
            "n_string_ch": rem * (q + 1),
            "n_inv_mppt": rem,
        })
        if mppts - rem > 0 and q > 0:
            blocks.append({
                "orientation_id": orientation_id,
                "label": f"{label}_B",
                "n_mod_serie": n_mod_serie,
                "n_string_ch": (mppts - rem) * q,
                "n_inv_mppt": mppts - rem,
            })
    return blocks


def _pack_blocks_onto_inverters(
    blocks: list[dict[str, Any]],
    *,
    mppt_per_inv: int,
    pnom_w: float,
    total_dc_kw: float,
    pnom_ac_kw: float,
    max_dc_ac_ratio: float,
) -> list[dict[str, Any]]:
    """Pack MPPT blocks across dedicated or power-sharing inverters with MPPT-safe splitting and DC/AC balancing."""
    if not blocks:
        return []
    expanded: list[dict[str, Any]] = []
    for blk in blocks:
        mppts = blk["n_inv_mppt"]
        spm = blk["n_string_ch"] // mppts
        whole_invs, rem_mppt = divmod(mppts, mppt_per_inv)
        if whole_invs > 0:
            expanded.append({
                "orientation_id": blk["orientation_id"],
                "label": blk["label"],
                "n_mod_serie": blk["n_mod_serie"],
                "n_string_ch": whole_invs * mppt_per_inv * spm,
                "n_inv_mppt": whole_invs * mppt_per_inv,
                "n_inverter": whole_invs,
                "power_sharing_inverter_id": -1,
            })
        if rem_mppt > 0:
            expanded.append({
                "orientation_id": blk["orientation_id"],
                "label": blk["label"] if whole_invs == 0 else f"{blk['label']}_rem",
                "n_mod_serie": blk["n_mod_serie"],
                "n_string_ch": rem_mppt * spm,
                "n_inv_mppt": rem_mppt,
                "n_inverter": None,
                "power_sharing_inverter_id": None,
            })

    dedicated = [b for b in expanded if b["n_inverter"] is not None]
    partials = sorted([b for b in expanded if b["n_inverter"] is None], key=lambda x: (-x["n_inv_mppt"], x["orientation_id"]))

    # First-Fit Decreasing bin-packing of partial MPPT blocks into 1-inverter bins of capacity mppt_per_inv.
    bins: list[list[dict[str, Any]]] = []
    bin_used: list[int] = []
    for blk in partials:
        placed = False
        for i, used in enumerate(bin_used):
            if used + blk["n_inv_mppt"] <= mppt_per_inv:
                bins[i].append(blk)
                bin_used[i] += blk["n_inv_mppt"]
                placed = True
                break
        if not placed:
            bins.append([blk])
            bin_used.append(blk["n_inv_mppt"])

    def _blk_dc_kw(b: dict[str, Any]) -> float:
        return b["n_mod_serie"] * b["n_string_ch"] * pnom_w / 1000.0

    # Rebalance any under-loaded bin (< 0.72 * PNomAC, avoiding PVsystCLI "strongly oversized" errors)
    # by moving the power-equalizing string count from a heavy dedicated inverter into free MPPT slots.
    if mppt_per_inv >= 2:
        for bi in range(len(bins)):
            grp = bins[bi]
            free_mppts = mppt_per_inv - bin_used[bi]
            grp_dc = sum(_blk_dc_kw(b) for b in grp)
            if free_mppts <= 0 or grp_dc >= 0.72 * pnom_ac_kw:
                continue
            best_move: tuple[tuple[float, int, int], int, int, int] | None = None
            for di, d in enumerate(dedicated):
                inv_str = d["n_string_ch"] // max(1, d["n_inverter"])
                spm_d = inv_str // max(1, mppt_per_inv)
                if d["n_inv_mppt"] < mppt_per_inv or spm_d < 1 or inv_str <= mppt_per_inv:
                    continue
                if _blk_dc_kw(d) / max(1, d["n_inverter"]) < 0.85 * pnom_ac_kw:
                    continue
                str_kw = d["n_mod_serie"] * pnom_w / 1000.0
                for steal_m in range(1, min(free_mppts, mppt_per_inv - 1) + 1):
                    for steal_str in range(steal_m, min(steal_m * spm_d, inv_str - mppt_per_inv) + 1):
                        if steal_str % steal_m != 0:
                            continue
                        rem_str = inv_str - steal_str
                        min_dc = min(rem_str * str_kw, grp_dc + steal_str * str_kw)
                        if min_dc <= grp_dc + 1e-6:
                            continue
                        score = (round(min_dc, 4), 1 if rem_str % mppt_per_inv == 0 else 0, -steal_m)
                        if best_move is None or score > best_move[0]:
                            best_move = (score, di, steal_m, steal_str)
            if best_move is None:
                continue
            _, donor_idx, steal_m, steal_str = best_move
            donor = dedicated[donor_idx]
            inv_str = donor["n_string_ch"] // max(1, donor["n_inverter"])
            rem_str = inv_str - steal_str
            if donor["n_inverter"] > 1:
                donor["n_inverter"] -= 1
                donor["n_inv_mppt"] -= mppt_per_inv
                donor["n_string_ch"] -= inv_str
            else:
                dedicated.pop(donor_idx)
            q_rem, r_rem = divmod(rem_str, mppt_per_inv)
            if r_rem == 0:
                dedicated.append({
                    "orientation_id": donor["orientation_id"],
                    "label": f"{donor['label']}_A",
                    "n_mod_serie": donor["n_mod_serie"],
                    "n_string_ch": rem_str,
                    "n_inv_mppt": mppt_per_inv,
                    "n_inverter": 1,
                    "power_sharing_inverter_id": -1,
                })
            else:
                bins.append([
                    {
                        "orientation_id": donor["orientation_id"],
                        "label": f"{donor['label']}_A1",
                        "n_mod_serie": donor["n_mod_serie"],
                        "n_string_ch": r_rem * (q_rem + 1),
                        "n_inv_mppt": r_rem,
                        "n_inverter": None,
                        "power_sharing_inverter_id": None,
                    },
                    {
                        "orientation_id": donor["orientation_id"],
                        "label": f"{donor['label']}_A2",
                        "n_mod_serie": donor["n_mod_serie"],
                        "n_string_ch": (mppt_per_inv - r_rem) * q_rem,
                        "n_inv_mppt": mppt_per_inv - r_rem,
                        "n_inverter": None,
                        "power_sharing_inverter_id": None,
                    },
                ])
                bin_used.append(mppt_per_inv)
            grp.append({
                "orientation_id": donor["orientation_id"],
                "label": f"{donor['label']}_B",
                "n_mod_serie": donor["n_mod_serie"],
                "n_string_ch": steal_str,
                "n_inv_mppt": steal_m,
                "n_inverter": None,
                "power_sharing_inverter_id": None,
            })
            bin_used[bi] += steal_m

    # If total inverters fall below max_dc_ac_ratio ceiling, split multi-item bins only when both sides stay valid.
    min_invs_for_ac = max(1, math.ceil(total_dc_kw / max(0.01, pnom_ac_kw * max_dc_ac_ratio)))
    cur_invs = sum(int(d["n_inverter"]) for d in dedicated) + len(bins)
    while cur_invs < min_invs_for_ac:
        splittable = next(
            (
                i for i, b in enumerate(bins)
                if len(b) >= 2 and (b[-1]["n_string_ch"] >= 2 or mppt_per_inv == 1)
                and (len(b) >= 3 or b[0]["n_string_ch"] >= 2 or mppt_per_inv == 1)
                and _blk_dc_kw(b[-1]) >= 0.55 * pnom_ac_kw
                and sum(_blk_dc_kw(x) for x in b[:-1]) >= 0.55 * pnom_ac_kw
            ),
            None,
        )
        if splittable is None:
            break
        moved = bins[splittable].pop()
        bins.append([moved])
        cur_invs += 1

    subarrays: list[dict[str, Any]] = []
    for d in dedicated:
        subarrays.append({
            "orientation_id": d["orientation_id"],
            "label": d["label"],
            "n_mod_serie": d["n_mod_serie"],
            "n_string_ch": d["n_string_ch"],
            "n_inverter": d["n_inverter"],
            "n_inv_mppt": d["n_inv_mppt"],
            "power_sharing_inverter_id": -1,
        })

    share_gid = 0
    for grp in bins:
        if len(grp) == 1:
            b = grp[0]
            if b["n_inv_mppt"] == mppt_per_inv or (b["n_string_ch"] % mppt_per_inv == 0 and b["n_string_ch"] >= mppt_per_inv):
                subarrays.append({
                    "orientation_id": b["orientation_id"],
                    "label": b["label"],
                    "n_mod_serie": b["n_mod_serie"],
                    "n_string_ch": b["n_string_ch"],
                    "n_inverter": 1,
                    "n_inv_mppt": mppt_per_inv,
                    "power_sharing_inverter_id": -1,
                })
            elif b["n_inv_mppt"] >= 2:
                # Split along exact MPPT boundaries so strings-per-MPPT never exceeds max_str_per_mppt.
                spm = b["n_string_ch"] // b["n_inv_mppt"]
                m1 = b["n_inv_mppt"] // 2
                m2 = b["n_inv_mppt"] - m1
                subarrays.append({
                    "orientation_id": b["orientation_id"], "label": f"{b['label']}_1",
                    "n_mod_serie": b["n_mod_serie"], "n_string_ch": m1 * spm,
                    "n_inverter": 1, "n_inv_mppt": m1, "power_sharing_inverter_id": share_gid,
                })
                subarrays.append({
                    "orientation_id": b["orientation_id"], "label": f"{b['label']}_2",
                    "n_mod_serie": b["n_mod_serie"], "n_string_ch": m2 * spm,
                    "n_inverter": 1, "n_inv_mppt": m2, "power_sharing_inverter_id": share_gid,
                })
                share_gid += 1
            elif b["n_string_ch"] >= 2 and mppt_per_inv >= 2:
                # Single-MPPT block with >= 2 strings: split across 2 MPPTs (1 MPPT each, strictly <= original spm).
                s1 = b["n_string_ch"] // 2
                s2 = b["n_string_ch"] - s1
                subarrays.append({
                    "orientation_id": b["orientation_id"], "label": f"{b['label']}_1",
                    "n_mod_serie": b["n_mod_serie"], "n_string_ch": s1,
                    "n_inverter": 1, "n_inv_mppt": 1, "power_sharing_inverter_id": share_gid,
                })
                subarrays.append({
                    "orientation_id": b["orientation_id"], "label": f"{b['label']}_2",
                    "n_mod_serie": b["n_mod_serie"], "n_string_ch": s2,
                    "n_inverter": 1, "n_inv_mppt": 1, "power_sharing_inverter_id": share_gid,
                })
                share_gid += 1
            else:
                raise ValueError(
                    f"Orientation #{b['orientation_id']} ({b['label']}) has only {b['n_string_ch']} string(s) left alone on a "
                    f"{mppt_per_inv}-MPPT inverter; choose a smaller/1-MPPT inverter or combine orientations."
                )
        else:
            for b in grp:
                subarrays.append({
                    "orientation_id": b["orientation_id"],
                    "label": b["label"],
                    "n_mod_serie": b["n_mod_serie"],
                    "n_string_ch": b["n_string_ch"],
                    "n_inverter": 1,
                    "n_inv_mppt": b["n_inv_mppt"],
                    "power_sharing_inverter_id": share_gid,
                })
            share_gid += 1
    return subarrays


def suggest_pvc_sizing(
    store: Any,
    *,
    pan_name: str,
    ond_name: str,
    pvc_name: str,
    pvc_orientation_tolerance_deg: float = 3.0,
    target_dc_kw: float | None = None,
    voltage_standard: str = "IEC",
    min_ambient_c: float = -10.0,
    min_operating_c: float = 0.0,
    max_operating_c: float = 65.0,
    min_dc_ac_ratio: float = 0.85,
    max_dc_ac_ratio: float = 1.25,
    beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None,
    pvc_subset: str | None = None,
    pvc_coordinate_system: str | None = None,
) -> dict[str, Any]:
    """Inspect a workspace .pvc 3D scene and recommend drop-in spec.subarrays for pvsyst_simulate_design."""
    ws = getattr(getattr(store, "components", None), "workspace", None)
    if ws is None:
        raise ValueError("pvc_name sizing requires a workspace-backed store")
    tol = finite_number(pvc_orientation_tolerance_deg, "pvc_orientation_tolerance_deg", minimum=0.5, maximum=30.0)
    t_min = finite_number(min_ambient_c, "min_ambient_c", minimum=-60.0, maximum=40.0)
    t_op_min = finite_number(min_operating_c, "min_operating_c", minimum=-60.0, maximum=50.0)
    t_op_max = finite_number(max_operating_c, "max_operating_c", minimum=10.0, maximum=100.0)
    if not (t_min <= t_op_min <= t_op_max):
        raise ValueError("Require min_ambient_c <= min_operating_c <= max_operating_c")
    lo_r = finite_number(min_dc_ac_ratio, "min_dc_ac_ratio", minimum=0.5, maximum=2.0)
    hi_r = finite_number(max_dc_ac_ratio, "max_dc_ac_ratio", minimum=lo_r, maximum=2.5)
    eff_target_dc = finite_number(target_dc_kw, "target_dc_kw", minimum=0.1) if target_dc_kw is not None else None

    env = inspect_pan_ond_envelope(
        store, pan_name=pan_name, ond_name=ond_name, voltage_standard=voltage_standard,
        min_ambient_c=t_min, min_operating_c=t_op_min, max_operating_c=t_op_max,
        max_dc_ac_ratio=hi_r, beta_voc_pct_per_c=beta_voc_pct_per_c,
        beta_vmp_pct_per_c=beta_vmp_pct_per_c, alpha_isc_pct_per_c=alpha_isc_pct_per_c,
    )
    if env.get("status") != "ready":
        return {"status": "blocked", "issues": env.get("issues", []), "warnings": env.get("warnings", [])}

    from pvsyst_auto.components.store import electrical_inventory
    from pvsyst_auto.pvobject import pan_validation_fields

    _, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_name)
    _, _, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
    pan_elec = electrical_inventory("PAN", pan_text)
    ond_elec = electrical_inventory("OND", ond_text)
    pan_fields = pan_validation_fields(pan_text)

    def _req_val(inv: dict[str, Any], name: str, kind: str) -> float:
        entry = (inv.get("fields") or {}).get(name)
        if isinstance(entry, dict) and entry.get("status") == "declared":
            return float(entry["value"])
        raise ValueError(f"{kind} does not declare a valid positive {name}")

    pnom_w = _req_val(pan_elec, "PNom", "PAN")
    voc_stc = _req_val(pan_elec, "Voc", "PAN")
    vmp_stc = _req_val(pan_elec, "Vmp", "PAN")
    imp_stc = _req_val(pan_elec, "Imp", "PAN")
    isc_stc = _req_val(pan_elec, "ISC", "PAN")
    v_max_mod = _req_val(pan_elec, "VMax" + voltage_standard, "PAN")
    pnom_ac_kw = _req_val(ond_elec, "PNomConv", "OND")
    vmpp_min = _req_val(ond_elec, "VMppMin", "OND")
    vmpp_max = _req_val(ond_elec, "VMPPMax", "OND")
    vabs_max = _req_val(ond_elec, "VAbsMax", "OND")
    v_abs_limit = min(vabs_max, v_max_mod)
    nb_mppt_f = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
    mppt_per_inv = max(1, int(nb_mppt_f["value"]) if nb_mppt_f.get("status") == "declared" else 1)
    idc_f = (ond_elec.get("fields") or {}).get("IDCMax") or {}
    idc_max = float(idc_f["value"]) if idc_f.get("status") == "declared" and float(idc_f["value"]) > 0 else None

    def _pan_dim(fields: dict[str, Any], *keys: str, default: float) -> float:
        for k in keys:
            raw = fields.get(k)
            if isinstance(raw, list) and raw:
                item = raw[0]
                raw = item[1] if isinstance(item, tuple) and len(item) >= 2 else item
            if raw is not None:
                try:
                    val = float(raw)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return default

    w_m = _pan_dim(pan_fields, "Width", "LargApp", default=1.134)
    h_m = _pan_dim(pan_fields, "Height", "LongApp", default=2.278)
    mod_area = w_m * h_m

    assumptions: list[str] = []
    beta_voc = _infer_beta_voc_pct(pan_fields, voc_stc, beta_voc_pct_per_c, assumptions)
    beta_vmp = finite_number(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.0, maximum=-0.05) if beta_vmp_pct_per_c is not None else DEFAULT_BETA_VMP_PCT_PER_C
    alpha_isc = finite_number(alpha_isc_pct_per_c, "alpha_isc_pct_per_c", minimum=0.0, maximum=0.3) if alpha_isc_pct_per_c is not None else DEFAULT_ALPHA_ISC_PCT_PER_C

    cold_voc = max(voc_stc, voc_stc * (1.0 + (beta_voc / 100.0) * (t_min - 25.0)))
    cold_vmp = max(vmp_stc, vmp_stc * (1.0 + (beta_vmp / 100.0) * (t_op_min - 25.0)))
    hot_vmp = min(vmp_stc, vmp_stc * (1.0 + (beta_vmp / 100.0) * (t_op_max - 25.0)))
    mod_op_a = max(imp_stc, imp_stc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0)))
    mod_sc_a = max(isc_stc, isc_stc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0)))

    mppt_issues, uniform_isc = _inspect_ond_mppt_limits(ond_text)
    if mppt_issues:
        return {"status": "blocked", "issues": [{"field": "ond_name", "message": "; ".join(mppt_issues)}], "warnings": []}

    mppt_op_a = (idc_max / mppt_per_inv) if (idc_max is not None and idc_max > 0) else max(mod_op_a * 2.0, (pnom_ac_kw * 1000.0 * 1.6) / (mppt_per_inv * max(vmpp_min, 0.5 * (vmpp_min + vmpp_max))))
    max_spm = max(1, int(math.floor(mppt_op_a * 1.001 / mod_op_a)))
    if uniform_isc is not None and uniform_isc > 0:
        max_spm = max(1, min(max_spm, int(math.floor(uniform_isc * 1.001 / mod_sc_a))))

    s_max = int(math.floor(v_abs_limit / cold_voc))
    s_strict_max = min(s_max, int(math.floor(vmpp_max / cold_vmp)))
    s_strict_min = max(1, int(math.ceil(vmpp_min / hot_vmp)))
    s_soft_min = max(1, int(math.ceil((vmpp_min * 0.90) / hot_vmp)))
    v_nom_center = 0.5 * (vmpp_min + vmpp_max)
    s_ideal = max(s_strict_min, min(s_strict_max, int(round(v_nom_center / vmp_stc))))

    parsed = parse_pvc_141(ws, pvc_name, pvc_subset=pvc_subset, coordinate_system=pvc_coordinate_system or "gis_enu")
    if parsed["scene_kind"] == "mixed":
        raise ValueError(f"{pvc_name} mixes fixed tables and trackers; pass pvc_subset='fixed' or 'tracker'")
    if parsed["scene_kind"] == "fixed":
        _, clusters = cluster_fixed_pvc_orientations(parsed["tables"], tol, is_south=(parsed.get("hemisphere") == "south"))
        scope = "ground_sheds"
        field_type = "RegularSheds"
    else:
        area_tot = sum(float(t.get("collector_area_m2") or (float(t.get("long_shed_m", 0)) * float(t.get("larg_shed_m", 0)))) for t in parsed["tables"])
        mods_tot = sum(int(t.get("module_count") or 0) for t in parsed["tables"])
        clusters = [{
            "orientation_id": 1,
            "tilt_deg": 0.0,
            "azimuth_deg": float(parsed.get("dominant_axis_azimuth_deg") or 0.0),
            "table_count": len(parsed["tables"]),
            "module_count": mods_tot,
            "collector_area_m2": round(area_tot, 4),
            "label": "PVC_Tracker_1",
        }]
        scope = "ground_tracker"
        field_type = "TrackHorizNSAxis"

    cluster_summaries: list[dict[str, Any]] = []
    total_max_mods = 0
    for cl in clusters:
        cl_area = float(cl["collector_area_m2"])
        max_m = int(math.floor((cl_area * 1.001 + 1e-9) / mod_area))
        total_max_mods += max_m
        cluster_summaries.append({
            "orientation_id": int(cl["orientation_id"]),
            "label": str(cl.get("label") or f"PVC_Orient_{cl['orientation_id']}"),
            "tilt_deg": round(float(cl["tilt_deg"]), 2),
            "azimuth_deg": round(float(cl["azimuth_deg"]), 2),
            "table_count": int(cl["table_count"]),
            "collector_area_m2": round(cl_area, 2),
            "max_modules": max_m,
            "max_dc_kw": round(max_m * pnom_w / 1000.0, 3),
        })

    scale_ratio = 1.0
    if eff_target_dc is not None and total_max_mods > 0:
        max_dc = total_max_mods * pnom_w / 1000.0
        if eff_target_dc < max_dc:
            scale_ratio = eff_target_dc / max_dc

    warnings: list[str] = []
    mppt_blocks: list[dict[str, Any]] = []
    total_placed_mods = 0
    for cs in cluster_summaries:
        max_m = cs["max_modules"]
        tgt_m = max(s_soft_min, int(round(max_m * scale_ratio))) if scale_ratio < 0.999 else None
        chosen = _choose_cluster_stringing(
            max_m, s_soft_min=s_soft_min, s_strict_min=s_strict_min,
            s_strict_max=s_strict_max, s_ideal=s_ideal, target_modules=tgt_m,
        )
        if chosen is None:
            warnings.append(
                f"Orientation #{cs['orientation_id']} ({cs['tilt_deg']}deg/{cs['azimuth_deg']}deg, max_modules={max_m}) "
                f"is smaller than minimum legal string length ({s_soft_min}S) and was skipped."
            )
            cs["allocated_modules"] = 0
            continue
        n_mod, n_str = chosen
        cs["allocated_modules"] = n_mod * n_str
        cs["recommended_string_length"] = n_mod
        cs["recommended_strings"] = n_str
        total_placed_mods += n_mod * n_str
        mppt_blocks.extend(_split_orientation_mppt_blocks(cs["orientation_id"], cs["label"], n_mod, n_str, max_spm))

    if not mppt_blocks:
        return {
            "status": "blocked",
            "issues": [{"field": "pvc_name", "message": f"No .pvc orientation can fit the minimum legal string length ({s_soft_min}S)."}],
            "orientations": cluster_summaries,
            "warnings": warnings,
        }

    total_dc_kw = round(total_placed_mods * pnom_w / 1000.0, 3)
    recommended_subarrays = _pack_blocks_onto_inverters(
        mppt_blocks, mppt_per_inv=mppt_per_inv, pnom_w=pnom_w, total_dc_kw=total_dc_kw,
        pnom_ac_kw=pnom_ac_kw, max_dc_ac_ratio=hi_r,
    )

    # Self-verify against the exact runtime explicit-subarray and .pvc area validators.
    from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan
    pan_info = {"name": pan_name, "electrical": pan_elec}
    ond_info = {"name": ond_name, "electrical": ond_elec}
    verified_plan = build_explicit_subarrays_plan(
        store, pan_info, ond_info, recommended_subarrays,
        target_dc_kw=eff_target_dc, min_ambient_c=t_min, min_operating_c=t_op_min, max_operating_c=t_op_max,
        orientations_count=len(clusters), voltage_standard=voltage_standard,
        beta_voc_pct_per_c=beta_voc_pct_per_c, beta_vmp_pct_per_c=beta_vmp_pct_per_c, alpha_isc_pct_per_c=alpha_isc_pct_per_c,
    )
    build_pvc_explicit_subarray_blocks(
        clusters, verified_plan["subarray_allocations"], field_type=field_type, pan_name=pan_name, ond_name=ond_name,
        independent_mppt=True, pnom_ac_in_mppt=round(pnom_ac_kw / mppt_per_inv, 4), lid_loss=1.5, pmism_mpp=None,
        module_quality_loss=None, dc_wiring_loss_pct=1.0, dc_wiring_resistance_mohm=0.0, module_area_m2=mod_area,
    )

    warnings.extend(verified_plan.get("warnings") or [])
    dc_ac = verified_plan["dc_ac_ratio"]
    if dc_ac < lo_r or dc_ac > hi_r:
        warnings.append(f"Resulting DC/AC ratio ({dc_ac:.3f}) lies outside preferred [{lo_r:.2f}, {hi_r:.2f}]; review inverter count or model.")

    return {
        "status": "ready",
        "mode": "pvc_multi_orientation_subarrays",
        "pvc_name": pvc_name,
        "scope": scope,
        "pvc_orientation_tolerance_deg": tol,
        "orientations": cluster_summaries,
        "recommended": {
            "module_count": verified_plan["module_count"],
            "string_count": verified_plan["string_count"],
            "inverter_count": verified_plan["inverter_count"],
            "mppt_per_inverter": mppt_per_inv,
            "installed_dc_kw": verified_plan["installed_dc_kw"],
            "installed_ac_kw": verified_plan["installed_ac_kw"],
            "dc_ac_ratio": dc_ac,
            "max_3d_modules": total_max_mods,
            "utilization_pct": round(100.0 * verified_plan["module_count"] / max(1, total_max_mods), 2),
        },
        "recommended_subarrays": recommended_subarrays,
        "drop_in_ground_layout": {
            "pvc_name": pvc_name,
            **({"pvc_orientation_tolerance_deg": tol} if scope == "ground_sheds" else {}),
            **({"pvc_subset": pvc_subset} if pvc_subset else {}),
        },
        "string_window": {"soft_min": s_soft_min, "strict_min": s_strict_min, "ideal": s_ideal, "max": s_strict_max},
        "assumptions": assumptions,
        "warnings": warnings,
        "issues": [],
    }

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
    max_str_per_mppt: int = 1,
) -> tuple[int, int] | None:
    """Pick (n_mod_serie, n_string_ch) with n_mod_serie * n_string_ch <= max_modules."""
    if max_modules < s_soft_min or s_soft_min > s_strict_max:
        return None
    cap = min(max_modules, target_modules) if (target_modules is not None and target_modules >= s_soft_min) else max_modules
    best: tuple[tuple[int, int, int, int, int, int], tuple[int, int]] | None = None
    for s in range(s_soft_min, min(s_strict_max, cap) + 1):
        n_str = cap // s
        if n_str < 1:
            continue
        placed = s * n_str
        in_strict = 1 if s_strict_min <= s <= s_strict_max else 0
        mppts_needed = max(1, math.ceil(n_str / max(1, max_str_per_mppt)))
        even_mppt = 1 if (n_str % mppts_needed == 0) else 0
        if target_modules is not None:
            gap = -abs(placed - cap)
        else:
            gap = placed
        score = (
            1 if (placed >= int(cap * 0.92)) else 0,
            in_strict,
            even_mppt,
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
            # Spread high-string-count blocks across any spare MPPTs on the shared inverter to reduce MPPT current.
            while sum(b["n_inv_mppt"] for b in grp) < mppt_per_inv:
                free = mppt_per_inv - sum(b["n_inv_mppt"] for b in grp)
                best_b = max(
                    (
                        b for b in grp
                        if any(
                            b["n_string_ch"] % (b["n_inv_mppt"] + add) == 0
                            for add in range(1, free + 1)
                        )
                    ),
                    key=lambda b: (b["n_string_ch"] / max(1, b["n_inv_mppt"]), b["n_string_ch"]),
                    default=None,
                )
                if best_b is None:
                    break
                add = next(a for a in range(1, free + 1) if best_b["n_string_ch"] % (best_b["n_inv_mppt"] + a) == 0)
                best_b["n_inv_mppt"] += add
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
    slot_policy: str = "auto",
) -> dict[str, Any]:
    """Inspect a workspace .pvc 3D scene and recommend drop-in spec.subarrays using the unified ground resolver."""
    from pvsyst_auto.modeling.resolve import resolve_pvc_design

    solved, backend_plan, diags = resolve_pvc_design(
        store,
        pan_name=pan_name,
        ond_name=ond_name,
        pvc_name=pvc_name,
        pvc_orientation_tolerance_deg=pvc_orientation_tolerance_deg,
        target_dc_kw=target_dc_kw,
        voltage_standard=voltage_standard,
        min_ambient_c=min_ambient_c,
        min_operating_c=min_operating_c,
        max_operating_c=max_operating_c,
        min_dc_ac_ratio=min_dc_ac_ratio,
        max_dc_ac_ratio=max_dc_ac_ratio,
        beta_voc_pct_per_c=beta_voc_pct_per_c,
        beta_vmp_pct_per_c=beta_vmp_pct_per_c,
        alpha_isc_pct_per_c=alpha_isc_pct_per_c,
        pvc_subset=pvc_subset,
        pvc_coordinate_system=pvc_coordinate_system,
        slot_policy=slot_policy,
    )
    blocking = [d.to_issue() for d in diags if d.blocking]
    warnings = [d.message for d in diags if not d.blocking]
    if solved is None or backend_plan is None or blocking:
        return {
            "status": "blocked",
            "issues": blocking or [{"field": "pvc_name", "message": "Unable to resolve .pvc sizing."}],
            "modeling_diagnostics": [d.to_dict() for d in diags],
            "warnings": warnings,
        }
    orient_list = [
        {
            **o.to_dict(),
            "max_modules": o.available_slots,
            "allocated_modules": o.wired_modules,
        }
        for o in solved.orientations
    ]
    total_max_mods = solved.total_available_slots
    verified_plan = solved.capacity_plan
    return {
        "status": "ready",
        "mode": "pvc_multi_orientation_subarrays",
        "design_digest": solved.design_digest,
        "pvc_name": pvc_name,
        "scope": solved.intent.scope,
        "pvc_orientation_tolerance_deg": solved.intent.pvc_orientation_tolerance_deg or float(pvc_orientation_tolerance_deg),
        "orientations": orient_list,
        "physical_inverters": [inv.to_dict() for inv in solved.physical_inverters],
        "design_summary": solved.summary_dict(),
        "backend_plan": backend_plan.to_dict(),
        "recommended": {
            "module_count": verified_plan["module_count"],
            "string_count": verified_plan["string_count"],
            "inverter_count": solved.total_physical_inverters,
            "mppt_per_inverter": solved.mppt_per_inverter,
            "installed_dc_kw": verified_plan["installed_dc_kw"],
            "installed_ac_kw": solved.total_ac_kw,
            "dc_ac_ratio": verified_plan["dc_ac_ratio"],
            "max_3d_modules": total_max_mods,
            "unwired_slots": solved.total_unwired_slots,
            "utilization_pct": round(100.0 * verified_plan["module_count"] / max(1, total_max_mods), 2),
        },
        "recommended_subarrays": list(solved.subarrays),
        "drop_in_ground_layout": dict(solved.resolved_layout),
        "string_window": dict(solved.string_window),
        "assumptions": list(solved.assumptions),
        "warnings": warnings,
        "issues": [],
    }

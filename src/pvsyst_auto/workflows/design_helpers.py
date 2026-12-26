"""Helpers for explicit multi-subarray sizing, 3D multi-orientation sheds, and compact design responses."""
from __future__ import annotations

import math
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from pvsyst_auto.project.template import _mppt_inputs
from pvsyst_auto.validation import is_finite_number as _is_number, is_strict_int as _is_int


def _requires_partition(spec: dict) -> bool:
    return (spec.get("zones") is not None or spec.get("variant_policy", "single") != "single"
            or len((spec.get("ground_layout") or {}).get("sub_orientations") or ()) > 8)


def _pan_float(pan_fields: dict, *keys: str) -> float | None:
    for k in keys:
        vals = pan_fields.get(k)
        if vals:
            try:
                v = float(vals[0])
                if math.isfinite(v):
                    return v
            except (TypeError, ValueError):
                pass
    return None


def _ond_field(ond_elec: dict, key: str) -> float | None:
    entry = (ond_elec.get("fields") or {}).get(key)
    if isinstance(entry, dict) and entry.get("status") == "declared":
        val = float(entry["value"])
        if math.isfinite(val):
            return val
    return None


SUBARRAY_ENV_KEYS = frozenset((
    "voltage_standard", "min_ambient_c", "min_operating_c", "max_operating_c",
    "beta_voc_pct_per_c", "beta_vmp_pct_per_c", "alpha_isc_pct_per_c",
))


class ElectricalLimitError(ValueError):
    """A proposed string exceeds a physical rating before any project is created."""


def build_explicit_subarrays_plan(
    store,
    pan_info: dict,
    ond_info: dict,
    raw_subarrays: list[dict],
    *,
    target_dc_kw: float | None = None,
    min_ambient_c: float = -10.0,
    min_operating_c: float = 0.0,
    max_operating_c: float = 65.0,
    orientations_count: int | None = None,
    enforce_mppt_window: bool = False,
    strict_dc_match: bool = False,
    declared_envelope: dict | None = None,
    sub_orientations: list[dict] | None = None,
    voltage_standard: str = "IEC",
    beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None,
    electrical_basis=None,
) -> dict[str, Any]:
    """Validate explicit mixed/asymmetric subarray wiring (e.g. 16x14 + 2x7 on 1 shared inverter) into a capacity plan."""
    from pvsyst_auto.engineering.sizing import (
        DEFAULT_ALPHA_ISC_PCT_PER_C,
        DEFAULT_BETA_VMP_PCT_PER_C,
        _infer_beta_voc_pct,
        _inspect_ond_mppt_limits,
        _resolve_loose_component,
    )
    from pvsyst_auto.validation import finite_number
    from pvsyst_auto.workflows.utility_validation import _ond_pnom_kw, _pan_physical_fields

    if not isinstance(raw_subarrays, list) or not raw_subarrays:
        raise ValueError("spec.subarrays must be a non-empty list")
    from pvsyst_auto.engineering._sizing_basis import sizing_basis, provenance
    basis = sizing_basis(electrical_basis, voltage_standard, min_ambient_c, min_operating_c, max_operating_c)
    voltage_standard = basis.voltage_standard
    t_min, t_op_min, t_op_max = basis.min_ambient_temp_c, basis.winter_oper_temp_c, basis.summer_oper_temp_c

    pan_fields = _pan_physical_fields(store, pan_info)
    pan_elec = pan_info.get("electrical") or {}
    ond_elec = ond_info["electrical"]
    pnom_mod_w = _pan_float(pan_fields, "PNom")
    voc_stc = _pan_float(pan_fields, "Voc", "VCo")
    vmp_stc = _pan_float(pan_fields, "Vmp", "Vmpp")
    imp_stc = _pan_float(pan_fields, "Imp", "Impp")
    isc_stc = _pan_float(pan_fields, "ISC", "Isc")
    if pnom_mod_w is None or pnom_mod_w <= 0:
        raise ValueError("Selected PAN module does not declare positive PNom")
    v_max_key = basis.rating_key
    v_max_mod = _ond_field(pan_elec, v_max_key) or _pan_float(pan_fields, v_max_key)
    if v_max_mod is None or v_max_mod <= 0:
        raise ElectricalLimitError(f"Selected PAN module does not declare positive {v_max_key}")
    pnom_ac_kw = _ond_pnom_kw(ond_elec)
    mppt_per_inv = _mppt_inputs(ond_elec)
    vabs_max = _ond_field(ond_elec, "VAbsMax")
    vmpp_min = _ond_field(ond_elec, "VMppMin")
    vmpp_max = _ond_field(ond_elec, "VMPPMax")
    idc_max = _ond_field(ond_elec, "IDCMax")
    nb_inputs = _ond_field(ond_elec, "NbInputs")

    assumptions: list[str] = []
    if declared_envelope:
        cold_voc_mod, hot_vmp_mod, cold_vmp_mod, mod_op_a, mod_sc_a = (declared_envelope[k] for k in (
            "cold_voc_v", "hot_vmp_v", "cold_vmp_v", "module_max_operating_current_a", "module_max_short_circuit_current_a"))
        beta_voc_pct = None
        assumptions.append(declared_envelope["design_basis"])
    else:
        beta_voc_pct = _infer_beta_voc_pct(pan_fields, voc_stc, beta_voc_pct_per_c, assumptions) if (voc_stc and voc_stc > 0) else -0.28
        beta_vmp_pct = finite_number(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.0, maximum=-0.05) if beta_vmp_pct_per_c is not None else DEFAULT_BETA_VMP_PCT_PER_C
        alpha_isc_pct = finite_number(alpha_isc_pct_per_c, "alpha_isc_pct_per_c", minimum=0.0, maximum=0.3) if alpha_isc_pct_per_c is not None else DEFAULT_ALPHA_ISC_PCT_PER_C
        cold_voc_mod = max(voc_stc, voc_stc * (1.0 + (beta_voc_pct / 100.0) * (t_min - 25.0))) if voc_stc else None
        cold_vmp_mod = max(vmp_stc, vmp_stc * (1.0 + (beta_vmp_pct / 100.0) * (t_op_min - 25.0))) if vmp_stc else None
        hot_vmp_mod = min(vmp_stc, vmp_stc * (1.0 + (beta_vmp_pct / 100.0) * (t_op_max - 25.0))) if vmp_stc else None
        mod_op_a = max(imp_stc, imp_stc * (1.0 + (alpha_isc_pct / 100.0) * max(0.0, t_op_max - 25.0))) if imp_stc else None
        mod_sc_a = max(isc_stc, isc_stc * (1.0 + (alpha_isc_pct / 100.0) * max(0.0, t_op_max - 25.0))) if isc_stc else None

    if enforce_mppt_window and any(value is None or value <= 0 for value in (hot_vmp_mod, cold_vmp_mod, vmpp_min, vmpp_max)):
        raise ElectricalLimitError("Cannot verify the MPPT window: require hot/cold module Vmp and both inverter MPPT limits")

    declared_uniform_isc_a: float | None = None
    try:
        _, _, ond_text = _resolve_loose_component(store.components, "OND", Path(ond_info["name"]).name)
        mppt_asym_issues, declared_uniform_isc_a = _inspect_ond_mppt_limits(ond_text)
        if mppt_asym_issues:
            raise ValueError("; ".join(mppt_asym_issues))
    except (FileNotFoundError, OSError, KeyError):
        pass

    v_limits = [v for v in (vabs_max, v_max_mod) if v is not None and v > 0]
    v_abs_limit = min(v_limits) if v_limits else None
    if idc_max is not None and idc_max > 0:
        inv_op_limit_a = idc_max
        mppt_op_limit_a = idc_max / mppt_per_inv
    else:
        v_ref_dc = max(vmpp_min or 200.0, 0.5 * ((vmpp_min or 200.0) + (vmpp_max or 800.0)))
        est_mppt = max((mod_op_a or 15.0) * 2.0, (pnom_ac_kw * 1000.0 * 1.6) / (mppt_per_inv * v_ref_dc))
        mppt_op_limit_a = est_mppt
        inv_op_limit_a = est_mppt * mppt_per_inv

    if declared_envelope:
        mppt_op_limit_a = declared_envelope["mppt_max_operating_current_a"]
        requested_short = declared_envelope["mppt_max_short_circuit_current_a"]
        declared_uniform_isc_a = min(requested_short, declared_uniform_isc_a or requested_short)

    # Auto-split any single dedicated subarray whose string count is not evenly divisible by total MPPTs
    # into physically verified uniform + power-sharing subarrays before running full electrical validation.
    max_ps_id = max((int(it.get("power_sharing_inverter_id", -1)) for it in raw_subarrays if isinstance(it, dict)), default=-1)
    next_ps_id = max(0, max_ps_id + 1)
    non_uniform_inputs = nb_inputs is not None and nb_inputs > 0 and (int(nb_inputs) % mppt_per_inv != 0)
    max_par_per_mppt = (
        int(nb_inputs) // mppt_per_inv
        if (nb_inputs is not None and nb_inputs >= mppt_per_inv and not non_uniform_inputs)
        else None
    )
    expanded_subarrays: list[dict[str, Any]] = []
    auto_split_notes: list[str] = []
    for item in raw_subarrays:
        if (
            isinstance(item, dict)
            and _is_int(item.get("n_mod_serie")) and _is_int(item.get("n_string_ch"))
            and _is_int(item.get("n_inv_mppt")) and _is_int(item.get("n_inverter", 1))
            and int(item.get("power_sharing_inverter_id", -1)) < 0
            and int(item["n_inv_mppt"]) == int(item.get("n_inverter", 1)) * mppt_per_inv
            and int(item["n_inv_mppt"]) >= 2
            and int(item["n_string_ch"]) % int(item["n_inv_mppt"]) != 0
        ):
            if non_uniform_inputs:
                raise ValueError(
                    f"Cannot auto-split uneven strings ({item['n_string_ch']} strings across {item['n_inv_mppt']} MPPTs): "
                    f"OND NbInputs ({int(nb_inputs)}) is not evenly divisible by NbMPPT ({mppt_per_inv}); "
                    "specify explicit power-sharing subarrays manually."
                )
            from pvsyst_auto.modeling._mppt_allocation import allocate_uneven_mppt_subarrays
            split_items, split_note = allocate_uneven_mppt_subarrays(
                n_mod_serie=int(item["n_mod_serie"]),
                n_string_ch=int(item["n_string_ch"]),
                n_inverter=int(item.get("n_inverter", 1)),
                mppt_per_inverter=mppt_per_inv,
                ac_kw_per_inverter=pnom_ac_kw,
                orientation_id=int(item.get("orientation_id", 1)),
                next_ps_id=next_ps_id,
                label_prefix=str(item.get("label") or "SubArray").strip(),
                max_parallel_per_mppt=max_par_per_mppt,
                mppt_op_limit_a=mppt_op_limit_a,
                declared_uniform_isc_a=declared_uniform_isc_a,
                mod_op_a=mod_op_a,
                mod_sc_a=mod_sc_a,
            )
            if any(int(s.get("power_sharing_inverter_id", -1)) == next_ps_id for s in split_items):
                next_ps_id += 1
            expanded_subarrays.extend(split_items)
            auto_split_notes.append(split_note)
        else:
            expanded_subarrays.append(item)

    allocations: list[dict[str, Any]] = []
    warnings: list[str] = list(auto_split_notes)
    assumptions.extend(auto_split_notes)
    shared_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    total_modules = 0
    total_strings = 0
    dedicated_inverters = 0

    for idx_s, item in enumerate(expanded_subarrays, start=1):
        pfx = f"subarrays[{idx_s - 1}]"
        if not isinstance(item, dict):
            raise ValueError(f"{pfx} must be an object")
        n_mod = item.get("n_mod_serie")
        n_str = item.get("n_string_ch")
        n_mppt = item.get("n_inv_mppt")
        n_inv = item.get("n_inverter", 1)
        oid = item.get("orientation_id", 1)
        ps_id = item.get("power_sharing_inverter_id", -1)
        for name, val, lo in (("n_mod_serie", n_mod, 1), ("n_string_ch", n_str, 1), ("n_inv_mppt", n_mppt, 1), ("n_inverter", n_inv, 1), ("orientation_id", oid, 1)):
            if not _is_int(val) or val < lo:
                raise ValueError(f"{pfx}.{name} must be an integer >= {lo}")
        if not _is_int(ps_id) or ps_id < -1:
            raise ValueError(f"{pfx}.power_sharing_inverter_id must be -1 or a non-negative integer")
        if orientations_count is not None and oid > orientations_count:
            raise ValueError(f"{pfx}.orientation_id ({oid}) exceeds declared orientation count ({orientations_count})")
        if n_str % n_mppt != 0:
            raise ValueError(f"{pfx}: n_string_ch ({n_str}) must be divisible by n_inv_mppt ({n_mppt})")
        if n_mppt % n_inv != 0:
            raise ValueError(f"{pfx}: n_inv_mppt ({n_mppt}) must be divisible by n_inverter ({n_inv})")
        if ps_id < 0:
            if n_mppt != n_inv * mppt_per_inv:
                raise ValueError(
                    f"{pfx}: dedicated inverter subarray must allocate all {n_inv * mppt_per_inv} MPPTs "
                    f"(got {n_mppt}); set power_sharing_inverter_id >= 0 to share inverter MPPTs across subarrays"
                )
        if cold_voc_mod is not None and v_abs_limit is not None:
            voc_cold = n_mod * cold_voc_mod
            if voc_cold > v_abs_limit:
                raise ElectricalLimitError(
                    f"{pfx}: cold Voc ({voc_cold:.1f} V at {t_min:g} C for {n_mod} in series) "
                    f"exceeds voltage limit ({v_abs_limit:.1f} V; inverter VAbsMax={vabs_max}, module {v_max_key}={v_max_mod})"
                )
        if hot_vmp_mod is not None and cold_vmp_mod is not None and vmpp_min is not None and vmpp_max is not None:
            if enforce_mppt_window and (n_mod * hot_vmp_mod < vmpp_min or n_mod * cold_vmp_mod > vmpp_max):
                raise ElectricalLimitError(f"{pfx}: {n_mod * hot_vmp_mod:g}..{n_mod * cold_vmp_mod:g} V is outside the MPPT window [{vmpp_min:g}, {vmpp_max:g}] V")
            if n_mod * hot_vmp_mod < vmpp_min * 0.90 or n_mod * cold_vmp_mod > vmpp_max:
                warnings.append(
                    f"{pfx}: operating string Vmp ({n_mod * hot_vmp_mod:.1f}..{n_mod * cold_vmp_mod:.1f} V for {n_mod} in series) "
                    f"lies outside inverter MPPT window [{vmpp_min:.0f}, {vmpp_max:.0f}] V."
                )
        if declared_envelope and ps_id < 0 and n_str * mod_op_a > n_inv * inv_op_limit_a + 1e-9:
            raise ElectricalLimitError(f"{pfx}: DC operating current exceeds declared inverter limit")
        str_per_mppt = n_str / n_mppt
        if mod_op_a is not None and str_per_mppt * mod_op_a > mppt_op_limit_a * (1 if enforce_mppt_window else 1.001):
            raise ElectricalLimitError(
                f"{pfx}: per-MPPT operating current ({str_per_mppt * mod_op_a:.1f} A for {str_per_mppt:g} string(s)/MPPT) "
                f"exceeds inverter per-MPPT limit ({mppt_op_limit_a:.1f} A)"
            )
        if declared_uniform_isc_a is not None and mod_sc_a is not None and str_per_mppt * mod_sc_a > declared_uniform_isc_a * (1 if enforce_mppt_window else 1.001):
            raise ElectricalLimitError(
                f"{pfx}: per-MPPT short-circuit current ({str_per_mppt * mod_sc_a:.1f} A) "
                f"exceeds declared OND IscMax ({declared_uniform_isc_a:.1f} A)"
            )
        if declared_uniform_isc_a is None and str_per_mppt > 2.0:
            warnings.append(
                f"{pfx}: {str_per_mppt:g} parallel strings/MPPT without declared OND IscMax; verify short-circuit current rating and external string combining."
            )
        label = str(item.get("label") or f"Sub-array #{idx_s}").strip()
        alloc = {
            "subarray_id": idx_s,
            "orientation_id": oid,
            "comment": label,
            "n_mod_serie": n_mod,
            "n_string_ch": n_str,
            "n_inverter": n_inv,
            "n_inv_mppt": n_mppt,
            "power_sharing_inverter_id": ps_id,
            "pnom_ac_in_mppt": round(pnom_ac_kw / mppt_per_inv, 4),
        }
        allocations.append(alloc)
        total_modules += n_mod * n_str
        total_strings += n_str
        if ps_id >= 0:
            shared_groups[ps_id].append(alloc)
        else:
            dedicated_inverters += n_inv
            str_per_inv = n_str / n_inv
            if mod_op_a is not None and str_per_inv * mod_op_a > inv_op_limit_a * 1.001:
                raise ValueError(
                    f"{pfx}: aggregate inverter DC current ({str_per_inv * mod_op_a:.1f} A for {str_per_inv:g} strings/inverter) "
                    f"exceeds inverter DC current ceiling ({inv_op_limit_a:.1f} A)"
                )
            if nb_inputs is not None and nb_inputs > 0 and str_per_inv > nb_inputs:
                warnings.append(
                    f"{pfx}: {str_per_inv:g} strings/inverter exceeds OND NbInputs ({int(nb_inputs)}); external string combiner is required."
                )

    shared_inverters = 0
    for gid, members in shared_groups.items():
        if len(members) < 2:
            raise ValueError(f"power_sharing_inverter_id={gid} requires at least 2 subarrays sharing the inverter(s)")
        inv_counts = {m["n_inverter"] for m in members}
        if len(inv_counts) != 1:
            raise ValueError(f"power_sharing_inverter_id={gid} members must declare identical n_inverter")
        g_inv = members[0]["n_inverter"]
        used_mppt = sum(m["n_inv_mppt"] for m in members)
        if used_mppt > g_inv * mppt_per_inv:
            raise ValueError(
                f"power_sharing_inverter_id={gid}: combined n_inv_mppt ({used_mppt}) exceeds inverter MPPT capacity ({g_inv} x {mppt_per_inv})"
            )
        grp_str_per_inv = sum(m["n_string_ch"] for m in members) / g_inv
        if mod_op_a is not None and grp_str_per_inv * mod_op_a > inv_op_limit_a * 1.001:
            raise ValueError(
                f"power_sharing_inverter_id={gid}: combined inverter DC current ({grp_str_per_inv * mod_op_a:.1f} A for {grp_str_per_inv:g} strings/inverter) "
                f"exceeds inverter DC current ceiling ({inv_op_limit_a:.1f} A)"
            )
        if nb_inputs is not None and nb_inputs > 0 and grp_str_per_inv > nb_inputs:
            warnings.append(
                f"power_sharing_inverter_id={gid}: combined {grp_str_per_inv:g} strings/inverter exceeds OND NbInputs ({int(nb_inputs)}); external string combiner is required."
            )
        group_mods = sum(m["n_mod_serie"] * m["n_string_ch"] for m in members)
        group_ac = g_inv * pnom_ac_kw
        for m in members:
            share = (m["n_mod_serie"] * m["n_string_ch"]) / group_mods
            m["pnom_ac_in_mppt"] = round((group_ac * share) / m["n_inv_mppt"], 4)
        shared_inverters += g_inv

    total_inverters = dedicated_inverters + shared_inverters
    installed_dc_kw = round((total_modules * pnom_mod_w) / 1000.0, 3)
    installed_ac_kw = round(total_inverters * pnom_ac_kw, 3)
    dc_ac_ratio = round(installed_dc_kw / installed_ac_kw, 4) if installed_ac_kw > 0 else 0.0
    if strict_dc_match and target_dc_kw is not None and abs(Decimal(str(installed_dc_kw)) - Decimal(str(target_dc_kw))) > Decimal("0.05"):
        raise ElectricalLimitError(
            f"As-built subarrays total DC ({installed_dc_kw:.3f} kWp) disagrees with declared "
            f"target_dc_kw ({float(target_dc_kw):.3f} kWp); reconcile drawings before simulation"
        )
    if target_dc_kw is not None and target_dc_kw > 0:
        dev_pct = abs(installed_dc_kw - target_dc_kw) / target_dc_kw * 100.0
        if dev_pct > 20.0:
            warnings.append(
                f"Explicit subarrays installed DC ({installed_dc_kw:.2f} kWp, {total_modules} modules) differs from spec.target_dc_kw ({target_dc_kw:.2f} kWp) by {dev_pct:.1f}%."
            )
    if isinstance(sub_orientations, list):
        dc_by_oid: dict[int, float] = defaultdict(float)
        for alloc in allocations:
            dc_by_oid[alloc["orientation_id"]] += (alloc["n_mod_serie"] * alloc["n_string_ch"] * pnom_mod_w) / 1000.0
        for oid_i, so in enumerate(sub_orientations, start=1):
            if isinstance(so, dict) and so.get("target_dc_kw") is not None and float(so["target_dc_kw"]) > 0:
                o_tgt = float(so["target_dc_kw"])
                o_dc = dc_by_oid.get(oid_i, 0.0)
                if abs(o_dc - o_tgt) / o_tgt > 0.20:
                    warnings.append(
                        f"sub_orientations[{oid_i - 1}] target_dc_kw ({o_tgt:.2f} kWp) differs from explicit subarray allocation ({o_dc:.2f} kWp) by > 20%."
                    )

    return {
        "status": "ready",
        "explicit_subarrays": True,
        "electrical_checks": {
            **provenance(basis, assumptions, beta_voc_pct_per_c, beta_vmp_pct_per_c, alpha_isc_pct_per_c, declared=bool(declared_envelope)),
            "maximum_string_voc_v": max(a["n_mod_serie"] for a in allocations) * cold_voc_mod if cold_voc_mod else None,
            "voltage_limit_v": v_abs_limit,
            "beta_voc_pct_per_c": beta_voc_pct,
            "mppt_operating_current_limit_a": mppt_op_limit_a,
            "mppt_current_basis": "declared_envelope" if declared_envelope else "IDCMax_divided_by_NbMPPT" if idc_max and idc_max > 0 else "estimated",
            "declared_uniform_mppt_isc_limit_a": declared_uniform_isc_a,
            "assumptions": assumptions,
        },
        "design": {"design_min_temperature_c": t_min, "design_min_operating_temperature_c": t_op_min,
                   "design_max_operating_temperature_c": t_op_max},
        "series_modules": allocations[0]["n_mod_serie"],
        "string_count": total_strings,
        "inverter_count": total_inverters,
        "mppt_per_inverter": mppt_per_inv,
        "module_count": total_modules,
        "installed_dc_kw": installed_dc_kw,
        "installed_ac_kw": installed_ac_kw,
        "dc_ac_ratio": dc_ac_ratio,
        "subarray_allocations": allocations,
        "warnings": warnings,
        "issues": [],
    }


from pvsyst_auto.scene.orientations import (MAX_MULTI_ORIENT_TABLES, orientation_dimensions, build_multi_orient_3d_tables, sync_multi_orient_summaries)


def compact_discovery(discovery: dict | None) -> dict | None:
    """Fold verbose per-template scan rejection lists into concise counts unless verbose=True."""
    if not isinstance(discovery, dict):
        return discovery
    out = dict(discovery)
    out.pop("selection_rule", None)
    candidates = out.get("candidates")
    if isinstance(candidates, dict) and isinstance(candidates.get("templates"), list):
        templates = candidates["templates"]
        eligible = [item for item in templates if isinstance(item, dict) and item.get("valid")]
        rejected_count = len(templates) - len(eligible)
        sel_tpl = (out.get("selected") or {}).get("template")
        summary: dict[str, Any] = {
            "scanned_count": len(templates), "eligible_count": len(eligible), "rejected_count": rejected_count,
            "selected_template": {"project": sel_tpl.get("project"), "variant": sel_tpl.get("variant")} if isinstance(sel_tpl, dict) else None,
            "truncated": rejected_count > 0,
        }
        if rejected_count > 0:
            summary["hint"] = "Pass verbose=true to expand per-template scan rejection details."
        out["candidates"] = {**candidates, "templates": {"summary": summary, "eligible": eligible}}
    return out


def _collapse_rejected_template_warnings(warnings: list[str]) -> list[str]:
    kept: list[str] = []
    rejected = 0
    for w in warnings:
        if isinstance(w, str) and w.startswith("Rejected template candidate"):
            rejected += 1
        elif w not in kept:
            kept.append(w)
    if rejected > 0:
        kept.insert(0, f"Skipped {rejected} incompatible workspace template candidate(s) (pass verbose=true for per-template reasons).")
    return kept


def disclose_dome_faces(spec: dict, result: dict) -> None:
    from pvsyst_auto.scene.dome import DEFAULT_DOME_TILT_DEG, opposite_azimuth_deg

    azimuth = float(spec["azimuth"]) if spec.get("azimuth") is not None else 0.0
    tilt = float(spec["tilt"]) if spec.get("tilt") is not None else DEFAULT_DOME_TILT_DEG
    layout = spec.get("ground_layout") or {}
    result.setdefault("design_summary", {})["dome"] = {
        "front_azimuth_deg": azimuth, "back_azimuth_deg": opposite_azimuth_deg(azimuth),
        "tilt_deg": tilt, "dome_wiring": layout.get("dome_wiring") or "auto"}
    if abs(azimuth) < 1e-6:
        result.setdefault("warnings", []).append(
            "ground_dome with azimuth=0 deg creates a South/North (0°/180°) paired dome; "
            "pass azimuth=-90 (or 90) for an East/West dome/canopy.")


_EVIDENCE_DROP_KEYS = frozenset((
    "electrical_checks", "modeled_geometry", "limitations", "temperature_sources",
    "temperature_basis", "unavailability", "weather", "source_report", "design_input_sha256",
))


def _compact_design_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in evidence.items():
        if k in _EVIDENCE_DROP_KEYS:
            continue
        if k in ("declared", "reconstructed_components"):
            if v:
                out[k] = v
        elif k == "components" and isinstance(v, dict):
            flagged = {
                kind: {fk: comp[fk] for fk in ("name", "classification", "artifact_origin", "defaulted_fields") if comp.get(fk)}
                for kind, comp in v.items()
                if isinstance(comp, dict) and (
                    comp.get("defaulted_fields") or comp.get("artifact_origin") in ("synthesis", "template_reconstruction")
                )
            }
            if flagged:
                out[k] = flagged
        elif k == "saved_readback" and isinstance(v, dict):
            out[k] = {sk: sv for sk, sv in v.items() if sk != "fields"}
        else:
            out[k] = v
    return out


def _compact_loss_baseline(disclosure: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in ("origin", "thermal", "soiling", "unavailability", "ageing", "dc_wiring", "note"):
        if k in disclosure and disclosure[k] is not None:
            out[k] = disclosure[k]
    if isinstance(ac := disclosure.get("ac_cabling"), dict):
        out["ac_cabling"] = {ak: av for ak, av in ac.items() if av is not None and ak != "scope"}
    if isinstance(trf := disclosure.get("transformers"), dict) and (trf.get("count") or trf.get("layers") or trf.get("issues")):
        out["transformers"] = {tk: tv for tk, tv in trf.items() if tv not in (None, []) and tk != "scope"}
    return out


def _compact_capacity_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in plan.items()
        if k not in ("electrical_checks", "design", "warnings", "issues") and v is not None
    }


def compact_design_response(result: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Deduplicate and trim bulky nested preview/horizon payloads on design responses when verbose=False."""
    from pvsyst_auto._response_compact import order_response_keys, summarize_horizon

    if not isinstance(result, dict):
        return result
    dome = (result.get("design_summary") or {}).get("dome")
    if dome is not None:
        native = ((result.get("utility_summary") or (result.get("preview") or {}).get("utility_preflight") or {}).get("dome"))
        if native:
            dome.update({k: native[k] for k in ("dome_wiring", "back_azimuth_deg", "tilt_deg")
                         if native.get(k) is not None})
    if verbose:
        return order_response_keys(result)
    if isinstance(ds := result.get("design_summary"), dict) and isinstance(rl := ds.get("resolved_layout"), dict):
        if "module_dimensions_m" in rl:
            result["design_summary"] = {**ds, "resolved_layout": {k: v for k, v in rl.items() if k != "module_dimensions_m"}}
    if isinstance(result.get("warnings"), list):
        result["warnings"] = _collapse_rejected_template_warnings(result["warnings"])
    if isinstance(result.get("horizon"), dict):
        result["horizon"] = summarize_horizon(result["horizon"])
    if isinstance(projs := result.get("projection_reports"), list):
        result["projection_reports"] = [
            {k: v for k, v in item.items() if not isinstance(v, (list, tuple, dict))}
            if isinstance(item, dict) else item
            for item in projs
        ]
    result.pop("backend_plan", None)
    if isinstance(ev := result.get("design_evidence"), dict):
        result["design_evidence"] = _compact_design_evidence(ev)
    is_executed = result.get("dry_run") is False and result.get("status") in ("completed", "needs_review", "prepared")
    is_ready_dry_run = result.get("dry_run") is True and result.get("status") == "ready"
    if isinstance(lbd := result.get("loss_baseline_disclosure"), dict):
        if is_ready_dry_run and result.get("loss_provenance") is not None:
            result.pop("loss_baseline_disclosure", None)
        else:
            result["loss_baseline_disclosure"] = _compact_loss_baseline(lbd)
    if is_ready_dry_run and isinstance(arts := result.get("artifacts"), dict):
        sim_vals = set(simulate.values()) if isinstance(simulate := arts.get("simulate"), dict) else set()
        compact_arts: dict[str, Any] = {}
        for ak, av in arts.items():
            if ak == "planned" and isinstance(av, dict) and sim_vals and set(av.values()) <= sim_vals:
                continue
            if ak in ("acquire", "prepare", "seed") and av == {}:
                continue
            compact_arts[ak] = av
        result["artifacts"] = compact_arts
    sel = result.get("selected")
    if isinstance(sel, dict):
        compact_sel: dict[str, Any] = {}
        for kind in ("PAN", "OND"):
            if isinstance(item := sel.get(kind), dict):
                compact_sel[kind] = {k: item[k] for k in ("name", "library", "manufacturer", "model", "sha256", "path") if k in item}
        if isinstance(tpl := sel.get("template"), dict):
            compact_sel["template"] = {k: tpl[k] for k in ("project", "variant", "source_variant", "sha256") if k in tpl}
        for k, v in sel.items():
            if k not in compact_sel:
                compact_sel[k] = v
        result["selected"] = compact_sel
    prev = result.get("preview")
    has_top_horizon = result.get("horizon") is not None
    has_design_summary = isinstance(result.get("design_summary"), dict)
    if isinstance(prev, dict):
        compact_prev: dict[str, Any] = {}
        for key, val in prev.items():
            if val is None or (key == "horizon" and has_top_horizon):
                continue
            if is_executed and key in (
                "simulation", "project_preparation", "discovery", "discovery_confirmed",
                "seed_confirmed", "envelope", "native",
            ):
                continue
            if is_ready_dry_run and key == "native":
                continue
            if is_ready_dry_run and key == "simulation" and isinstance(val, dict):
                if not has_top_horizon and isinstance(val.get("horizon"), dict):
                    compact_prev[key] = {"horizon": summarize_horizon(val["horizon"])}
                continue
            if is_ready_dry_run and key == "envelope" and isinstance(val, dict) and has_design_summary:
                if not any(val.get(k) is not None for k in ("capacity", "assumptions")):
                    continue
            if key == "horizon" and isinstance(val, dict):
                compact_prev[key] = summarize_horizon(val)
            elif key in ("simulation", "project_preparation") and isinstance(val, dict):
                keep_keys = (
                    "status", "stage", "project", "variant", "prepared", "native_consumption_verified",
                    "request", "capacity_plan", "weather", "report",
                ) + (() if has_top_horizon else ("horizon",))
                sub_prev = {k: val[k] for k in keep_keys if k in val and val[k] is not None}
                if isinstance(sub_prev.get("horizon"), dict):
                    sub_prev["horizon"] = summarize_horizon(sub_prev["horizon"])
                if isinstance(sub_prev.get("capacity_plan"), dict):
                    sub_prev["capacity_plan"] = _compact_capacity_plan(sub_prev["capacity_plan"])
                compact_prev[key] = sub_prev
            elif key in ("discovery", "discovery_confirmed", "seed_confirmed") and isinstance(val, dict):
                tpl_blk = val["candidates"].get("templates") if isinstance(val.get("candidates"), dict) else None
                if isinstance(tpl_blk, dict):
                    tpl_slim = dict(tpl_blk)
                    if isinstance(tpl_slim.get("summary"), dict):
                        tpl_slim["summary"] = {sk: sv for sk, sv in tpl_slim["summary"].items() if not (sk == "selected_template" and sv is None)}
                    if tpl_slim.get("eligible") == []:
                        tpl_slim.pop("eligible", None)
                    tpl_blk = tpl_slim
                compact_prev[key] = {
                    k: val[k] for k in ("status", "issues") if k in val and val[k]
                } | ({"candidates": {"templates": tpl_blk}} if isinstance(tpl_blk, dict) else {})
            elif key == "envelope" and isinstance(val, dict):
                compact_prev[key] = {k: val[k] for k in ("status", "capacity", "assumptions") if k in val and val[k] is not None}
            elif key == "utility_capacity" and isinstance(val, dict):
                uc_keys = (
                    "series_modules", "string_count", "inverter_count", "module_count", "asymmetric_mppt",
                ) + (() if has_design_summary else (
                    "status", "mppt_per_inverter", "installed_dc_kw", "installed_ac_kw", "dc_ac_ratio",
                    "explicit_subarrays", "subarray_allocations",
                ))
                compact_prev[key] = {k: val[k] for k in uc_keys if k in val and val[k] is not None}
            elif key == "utility_preflight":
                if "utility_summary" not in result:
                    compact_prev[key] = val
            elif key == "workspace" and isinstance(val, dict):
                ws_slim = {k: val[k] for k in ("workspace", "created_directories", "escaped") if k in val and val[k] is not None}
                if is_ready_dry_run and ws_slim.get("escaped") == {}:
                    ws_slim.pop("escaped", None)
                compact_prev[key] = ws_slim
            elif key == "native" and isinstance(val, dict):
                compact_prev[key] = {k: val[k] for k in ("version", "profile_family", "profile_verified") if k in val and val[k] is not None}
            else:
                compact_prev[key] = val
        result["preview"] = compact_prev
    ordered = order_response_keys(result)
    result.clear()
    result.update(ordered)
    return result


LAYOUT_ROOT_FOLDERS = (
    "ComposPV", "DataMeas", "Meteo", "Models", "Other", "Projects", "Results",
    "Shadings", "Sites", "Templates", "UserBatch", "UserData", "UserHourly",
    "UserHourlyParams", "UserImages", "UserOptimization", "UserRecycleBin",
)
LAYOUT_COMPOSPV_FOLDERS = (
    "Batteries", "Clients", "Gensets", "Inverters", "Pumps", "PVmodules", "Regulators", "RegulPmp", "Sellers",
)


def _layout_entries():
    for folder in LAYOUT_ROOT_FOLDERS:
        yield folder, (folder,)
    for folder in LAYOUT_COMPOSPV_FOLDERS:
        yield f"ComposPV/{folder}", ("ComposPV", folder)


def _resolve_layout(cli):
    from pvsyst_auto.project.paths import workspace_folder

    resolved, errors = {}, {}
    for label, parts in _layout_entries():
        try:
            resolved[label] = workspace_folder(cli.workspace, "/".join(parts))
        except (ValueError, OSError) as exc:
            errors[label] = str(exc)
    return resolved, errors


def readonly_layout(cli):
    """Preflight the canonical root name and standard workspace folders without writing."""
    from pvsyst_auto.native.profile import EXPECTED_WORKSPACE_BASENAME, is_standard_workspace_basename, resolve_profile

    issues: list[dict[str, Any]] = []
    basename = Path(cli.workspace).name
    profile, profile_warning = resolve_profile(basename)
    layout = {
        "expected_basename": EXPECTED_WORKSPACE_BASENAME,
        "workspace": str(cli.workspace),
        "basename": basename,
        "profile_family": profile.family,
        "profile_verified": profile.verified,
        "profile_warnings": [profile_warning] if profile_warning else [],
        "root_folders": list(LAYOUT_ROOT_FOLDERS),
        "compos_pv_folders": list(LAYOUT_COMPOSPV_FOLDERS),
        "present": [], "missing": [], "file_conflicts": [], "escaped": {}, "created_directories": [],
    }
    if not is_standard_workspace_basename(basename):
        issues.append({"field": "workspace", "message": f"The workspace root is named {layout['basename']!r}; the verified PVsyst 8.1 layout is {EXPECTED_WORKSPACE_BASENAME!r}. A root is never renamed, moved or replaced"})
    resolved, errors = _resolve_layout(cli)
    layout["escaped"] = errors
    for label, reason in sorted(errors.items()):
        issues.append({"field": "workspace." + label, "message": f"The workspace folder does not stay inside the workspace: {reason}"})
    for label, path in resolved.items():
        if path.is_dir():
            layout["present"].append(label)
        elif path.exists():
            layout["file_conflicts"].append(label)
        else:
            layout["missing"].append(label)
    for label in layout["file_conflicts"]:
        issues.append({"field": "workspace." + label, "message": f"{label} exists and is not a directory; an existing file is never overwritten or replaced"})
    return issues, layout


def init_layout(cli, store):
    """Create missing standard workspace folders; fail on files, escapes, or permission errors."""
    try:
        store._root()
    except (ValueError, OSError, AttributeError) as exc:
        return [], str(exc)
    resolved, errors = _resolve_layout(cli)
    if errors:
        return [], "; ".join(f"{label}: {reason}" for label, reason in sorted(errors.items()))
    created: list[str] = []
    for label, path in resolved.items():
        if path.is_dir():
            continue
        if path.exists():
            return created, f"{label} already exists and is not a directory; an existing file is never overwritten or replaced"
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return created, f"{label}: {exc}"
        created.append(label)
    return created, None

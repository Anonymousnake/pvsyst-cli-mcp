"""Helpers for explicit multi-subarray sizing, 3D multi-orientation sheds, and compact design responses."""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from pvsyst_auto.project.template import _mppt_inputs
from pvsyst_auto.validation import is_finite_number as _is_number, is_strict_int as _is_int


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
    declared_envelope: dict | None = None,
    sub_orientations: list[dict] | None = None,
    voltage_standard: str = "IEC",
    beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None,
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
    if voltage_standard not in ("IEC", "UL"):
        raise ValueError("voltage_standard must be 'IEC' or 'UL'")
    t_min = finite_number(min_ambient_c, "min_ambient_c", minimum=-60.0, maximum=40.0)
    t_op_min = finite_number(min_operating_c, "min_operating_c", minimum=-60.0, maximum=50.0)
    t_op_max = finite_number(max_operating_c, "max_operating_c", minimum=10.0, maximum=100.0)
    if not (t_min <= t_op_min <= t_op_max):
        raise ValueError("Require min_ambient_c <= min_operating_c <= max_operating_c")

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
    v_max_key = "VMax" + ("UL" if voltage_standard == "UL" else "IEC")
    v_max_mod = _ond_field(pan_elec, v_max_key) or _pan_float(pan_fields, v_max_key, "VMaxIEC", "VMaxUL")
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
            "voltage_standard": voltage_standard,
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


MAX_MULTI_ORIENT_TABLES = 2000


def orientation_dimensions(item, default_rows):
    """Use identical row rounding and column limits for the scene and its electrical summary."""
    total_mods = int(item["module_count"])
    n_rows = int(item.get("module_rows") or default_rows)
    if total_mods < n_rows or total_mods % n_rows != 0:
        n_rows = next((r for r in range(min(n_rows, total_mods), 0, -1) if total_mods % r == 0), 1)
    total_cols = total_mods // n_rows
    req_sheds = int(item.get("shed_count") or 0)
    pref_cols = int(item.get("module_columns") or 0)
    if pref_cols >= 1:
        n_sheds = max(1, math.ceil(total_cols / pref_cols))
    elif req_sheds >= 1:
        n_sheds = min(req_sheds, total_cols)
    else:
        n_sheds = max(1, min(total_cols, round(math.sqrt(total_cols / 3.0)) or 1))
    return n_rows, total_cols, n_sheds


def build_multi_orient_3d_tables(
    orient_entries: list[dict[str, Any]],
    *,
    module_width_m: float,
    module_length_m: float,
    module_orient: str = "moPortrait",
    spacing_x_m: float = 0.02,
    spacing_y_m: float = 0.02,
    default_rows: int = 2,
    default_clearance_m: float = 0.5,
) -> list[dict[str, Any]]:
    """Build non-overlapping 3D pvShdArrayTable rows per sub-orientation matching each orientation's exact module count."""
    cell_w, cell_h = (module_width_m, module_length_m) if module_orient == "moPortrait" else (module_length_m, module_width_m)
    planned_groups: list[dict[str, Any]] = []
    total_tables = 0
    for item in orient_entries:
        n_rows, total_cols, n_sheds = orientation_dimensions(item,default_rows)
        total_tables += n_sheds
        planned_groups.append({"item": item, "n_rows": n_rows, "total_cols": total_cols, "n_sheds": n_sheds})
    if total_tables > MAX_MULTI_ORIENT_TABLES:
        raise ValueError(
            f"3D multi-orientation scene would generate {total_tables} tables, exceeding the ceiling of {MAX_MULTI_ORIENT_TABLES}; "
            "increase module_columns or reduce shed_count"
        )

    tables: list[dict[str, Any]] = []
    x_cursor = 0.0
    for grp in planned_groups:
        item, n_rows, total_cols, n_sheds = grp["item"], grp["n_rows"], grp["total_cols"], grp["n_sheds"]
        oid = int(item["orientation_id"])
        tilt = float(item["tilt_deg"])
        azim = float(item["azimuth_deg"])
        slope = float(item.get("base_slope_deg", 0.0))
        pitch = float(item["pitch_m"])
        base_c, rem_c = divmod(total_cols, n_sheds)
        col_counts = [base_c + (1 if i < rem_c else 0) for i in range(n_sheds)]
        larg_s = round(n_rows * cell_h + max(0, n_rows - 1) * spacing_y_m, 6)
        az_rad = math.radians(azim)
        # In PVsyst native 3D (+X=West, +Y=South), successive sheds behind row 0 step along (-sin(az), -cos(az)).
        step_x, step_y = -math.sin(az_rad), -math.cos(az_rad)
        ux = math.cos(az_rad)
        vx = -math.sin(az_rad) * (larg_s * math.cos(math.radians(tilt)))
        local_rows: list[tuple[int, float, float, float]] = []
        min_x, max_x = math.inf, -math.inf
        for r_idx, n_cols in enumerate(col_counts):
            long_s = round(n_cols * cell_w + max(0, n_cols - 1) * spacing_x_m, 6)
            ox_l = r_idx * pitch * step_x
            oy_l = r_idx * pitch * step_y
            hl = 0.5 * long_s
            for cx in (ox_l - hl * ux, ox_l + hl * ux, ox_l - hl * ux + vx, ox_l + hl * ux + vx):
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
            local_rows.append((n_cols, long_s, ox_l, oy_l))
        dx = x_cursor - min_x
        tbl_series = item.get("series_modules")
        for r_idx, (n_cols, long_s, ox_l, oy_l) in enumerate(local_rows):
            tbl_rec: dict[str, Any] = {
                "name": f"Orient{oid}_Row{r_idx + 1:02d}",
                "row_index": r_idx + 1,
                "orientation_id": oid,
                "module_rows": n_rows,
                "module_columns": n_cols,
                "module_count": n_rows * n_cols,
                "long_shed_m": long_s,
                "larg_shed_m": larg_s,
                "origin_m": [round(ox_l + dx, 6), round(oy_l, 6), round(default_clearance_m, 6)],
                "tilt_deg": tilt,
                "azimuth_deg": azim,
                "base_slope_deg": slope,
            }
            if tbl_series is not None:
                tbl_rec["series_modules"] = int(tbl_series)
            tables.append(tbl_rec)
        x_cursor += (max_x - min_x) + max(20.0, pitch * 2.0)
    return tables


def sync_multi_orient_summaries(
    orientations_list: list[dict[str, Any]],
    sub_orient_summaries: list[dict[str, Any]],
    tables_3d: list[dict[str, Any]],
    *,
    chord_mod: float,
    spacing_y_m: float,
) -> None:
    """Sync native orientation records and summary geometry to the finalized 3D table plan."""
    by_oid: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for tbl in tables_3d:
        by_oid[int(tbl["orientation_id"])].append(tbl)
    for orient_obj, summ_obj in zip(orientations_list, sub_orient_summaries):
        grp_t = by_oid.get(int(orient_obj["id"])) or []
        if not grp_t:
            continue
        eff_sheds = len(grp_t)
        eff_rows = int(grp_t[0]["module_rows"])
        eff_cw = round(eff_rows * chord_mod + max(0, eff_rows - 1) * spacing_y_m, 3)
        orient_obj["shed_count"] = eff_sheds
        orient_obj["module_columns"] = eff_rows
        orient_obj["collector_width_m"] = eff_cw
        summ_obj["shed_count"] = eff_sheds
        summ_obj["module_rows"] = eff_rows
        summ_obj["collector_width_m"] = eff_cw
        summ_obj["gcr"] = round(eff_cw / float(orient_obj["pitch_m"]), 4)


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


def compact_design_response(result: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Deduplicate and trim bulky nested preview/horizon payloads on design responses when verbose=False."""
    from pvsyst_auto._response_compact import order_response_keys, summarize_horizon

    if not isinstance(result, dict):
        return result
    if verbose:
        return order_response_keys(result)
    if isinstance(result.get("warnings"), list):
        result["warnings"] = _collapse_rejected_template_warnings(result["warnings"])
    if isinstance(result.get("horizon"), dict):
        result["horizon"] = summarize_horizon(result["horizon"])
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
    is_executed = result.get("dry_run") is False and result.get("status") in ("completed", "needs_review", "prepared")
    if isinstance(prev, dict):
        compact_prev: dict[str, Any] = {}
        for key, val in prev.items():
            if val is None or (key == "horizon" and has_top_horizon):
                continue
            if is_executed and key in (
                "simulation", "project_preparation", "discovery", "discovery_confirmed",
                "seed_confirmed", "envelope",
            ):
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
                compact_prev[key] = sub_prev
            elif key in ("discovery", "discovery_confirmed", "seed_confirmed") and isinstance(val, dict):
                tpl_blk = val["candidates"].get("templates") if isinstance(val.get("candidates"), dict) else None
                compact_prev[key] = {
                    k: val[k] for k in ("status", "issues") if k in val and val[k]
                } | ({"candidates": {"templates": tpl_blk}} if isinstance(tpl_blk, dict) else {})
            elif key == "envelope" and isinstance(val, dict):
                compact_prev[key] = {k: val[k] for k in ("status", "capacity", "assumptions") if k in val and val[k] is not None}
            elif key == "utility_capacity" and isinstance(val, dict):
                compact_prev[key] = {
                    k: val[k] for k in (
                        "status", "series_modules", "string_count", "inverter_count", "mppt_per_inverter",
                        "module_count", "installed_dc_kw", "installed_ac_kw", "dc_ac_ratio",
                        "explicit_subarrays", "asymmetric_mppt", "subarray_allocations",
                    ) if k in val and val[k] is not None
                }
            elif key == "utility_preflight":
                if "utility_summary" not in result:
                    compact_prev[key] = val
            elif key == "workspace" and isinstance(val, dict):
                compact_prev[key] = {k: val[k] for k in ("workspace", "created_directories", "escaped") if k in val and val[k] is not None}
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

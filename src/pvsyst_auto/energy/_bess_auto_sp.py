"""Auto-solve NBattSerie x NBattParall for pvsyst_create_grid_storage_system from target kWh / voltage."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.native.builtin_btr import check_battery_power_limits
from pvsyst_auto.validation import finite_number


def resolve_bess_pack_counts(
    btr_info: dict[str, Any] | None,
    *,
    file_name: str,
    target_usable_kwh: float | None = None,
    target_nominal_kwh: float | None = None,
    target_pack_voltage_v: float | None = None,
    soc_min: float,
    soc_max: float,
    max_charge_ac_kw: float | None = None,
    max_discharge_ac_kw: float | None = None,
) -> tuple[int, int, dict[str, Any]]:
    """Solve nearest-capacity, voltage-anchored, power-compliant (series_count, parallel_count)."""
    if (target_usable_kwh is None) == (target_nominal_kwh is None):
        raise ValueError("Provide exactly one of battery.target_usable_kwh or battery.target_nominal_kwh when omitting series_count/parallel_count")
    info = btr_info if isinstance(btr_info, dict) else {}
    v_mod = info.get("module_voltage_v") if info.get("module_voltage_v") is not None else info.get("v_nom_v")
    e_mod = info.get("nominal_energy_kwh") if info.get("nominal_energy_kwh") is not None else info.get("energy_kwh")
    if v_mod is None or e_mod is None:
        raise ValueError(
            f"Cannot auto-size {file_name}: module_voltage_v and nominal_energy_kwh could not be read from .BTR; "
            "provide explicit series_count and parallel_count instead"
        )
    v_mod_f = finite_number(v_mod, "battery.module_voltage_v", positive=True)
    e_mod_f = finite_number(e_mod, "battery.nominal_energy_kwh", positive=True)
    soc_min = finite_number(soc_min, "battery.soc_min", minimum=0.0)
    soc_max = finite_number(soc_max, "battery.soc_max", maximum=1.0)
    dod = soc_max - soc_min
    if dod <= 0.0:
        raise ValueError("Require 0.0 <= soc_min < soc_max <= 1.0 for battery auto-sizing")

    if target_usable_kwh is not None:
        req_usable = finite_number(target_usable_kwh, "battery.target_usable_kwh", minimum=0.01)
        req_nom = req_usable / dod
        metric_kind = "usable_kwh"
        target_metric = req_usable
    else:
        assert target_nominal_kwh is not None
        req_nom = finite_number(target_nominal_kwh, "battery.target_nominal_kwh", minimum=0.01)
        req_usable = req_nom * dod
        metric_kind = "nominal_kwh"
        target_metric = req_nom

    explicit_voltage = target_pack_voltage_v is not None
    if explicit_voltage:
        v_target = finite_number(target_pack_voltage_v, "battery.target_pack_voltage_v", minimum=12.0, maximum=1500.0)
        v_anchor_source = "caller"
    else:
        v_target = 400.0 if req_usable <= 50.0 else 750.0
        v_anchor_source = "default_400v_small" if req_usable <= 50.0 else "default_750v_ci"

    # Determine minimum total module count required by BTR charge/discharge power ceilings (if verified).
    min_mods_for_power = 1
    if info.get("power_limit_verified"):
        ch_pm = info.get("max_charge_kw_per_module")
        dis_pm = info.get("max_discharge_kw_per_module")
        if max_charge_ac_kw is not None and ch_pm and float(ch_pm) > 0:
            min_mods_for_power = max(min_mods_for_power, int(math.ceil((float(max_charge_ac_kw) - 0.05) / float(ch_pm))))
        if max_discharge_ac_kw is not None and dis_pm and float(dis_pm) > 0:
            min_mods_for_power = max(min_mods_for_power, int(math.ceil((float(max_discharge_ac_kw) - 0.05) / float(dis_pm))))

    max_s_v = max(1, min(10000, int(math.floor(1500.0 / v_mod_f))))
    s_center = max(1, min(max_s_v, int(round(v_target / v_mod_f))))
    max_mods_for_target = max(1, int(round(req_nom / e_mod_f)))

    def _search(s_lo: int, s_hi: int, *, voltage_first: bool) -> tuple[tuple[float, float, int], tuple[int, int]] | None:
        best_cand: tuple[tuple[float, float, int], tuple[int, int]] | None = None
        for s in range(max(1, s_lo), min(max_s_v, s_hi) + 1):
            ideal_p = req_nom / (s * e_mod_f)
            p_power_min = max(1, int(math.ceil(min_mods_for_power / s)))
            cand_ps = {
                p_power_min,
                p_power_min + 1,
                max(p_power_min, int(math.floor(ideal_p))),
                max(p_power_min, int(math.ceil(ideal_p))),
                max(p_power_min, int(math.ceil(ideal_p)) + 1),
            }
            for p in sorted(cand_ps):
                if not (1 <= p <= 10000):
                    continue
                try:
                    check_battery_power_limits(
                        info, battery_name=file_name, series_count=s, parallel_count=p,
                        max_charge_ac_kw=max_charge_ac_kw, max_discharge_ac_kw=max_discharge_ac_kw,
                    )
                except ValueError:
                    continue
                actual_nom = s * p * e_mod_f
                actual_metric = actual_nom * dod if metric_kind == "usable_kwh" else actual_nom
                cap_err = abs(actual_metric - target_metric) / max(1e-9, target_metric)
                v_err = abs(s * v_mod_f - v_target) / max(1.0, v_target)
                score = (round(v_err, 4), round(cap_err, 6), s * p) if voltage_first else (round(cap_err, 6), round(v_err, 4), s * p)
                if best_cand is None or score < best_cand[0]:
                    best_cand = (score, (s, p))
        return best_cand

    wide_lo = max(1, int(math.floor(0.5 * v_target / v_mod_f)))
    wide_hi = min(max_s_v, max(s_center + 2, int(math.ceil(1.5 * v_target / v_mod_f))))
    if wide_lo > max_mods_for_target and not explicit_voltage:
        wide_lo = max(1, min(wide_lo, max_mods_for_target))

    if explicit_voltage:
        best = _search(wide_lo, wide_hi, voltage_first=True)
        if best is not None:
            cand_s, cand_p = best[1]
            cand_v = round(cand_s * v_mod_f, 2)
            cand_v_dev = round(((cand_v - v_target) / max(1.0, v_target)) * 100.0, 2)
            if abs(cand_v_dev) > 15.0:
                raise ValueError(
                    f"No power-compliant {file_name} topology lies within +/-15% of explicit "
                    f"target_pack_voltage_v={v_target:.1f} V; closest feasible alternative is "
                    f"{cand_s}S x {cand_p}P ({cand_v:.1f} V, {cand_v_dev:+.1f}%). "
                    "Pass explicit series_count/parallel_count or adjust target_pack_voltage_v."
                )
    else:
        tight_lo = max(1, int(math.ceil((0.85 * v_target - 1e-9) / v_mod_f)))
        tight_hi = min(max_s_v, int(math.floor((1.15 * v_target + 1e-9) / v_mod_f)))
        tight_ok = tight_lo <= tight_hi and tight_lo <= max_mods_for_target
        best = (_search(tight_lo, tight_hi, voltage_first=False) if tight_ok else None) or _search(wide_lo, wide_hi, voltage_first=False)

    if best is None:
        raise ValueError(
            f"Could not find a bounded (1..10000) series_count x parallel_count for {file_name} "
            f"meeting target ({req_usable:.1f} kWh usable, {v_target:.0f} V anchor) and PCS power limits"
        )

    best_s, best_p = best[1]
    actual_nom = round(best_s * best_p * e_mod_f, 3)
    actual_usable = round(actual_nom * dod, 3)
    actual_v = round(best_s * v_mod_f, 2)
    actual_metric = actual_usable if metric_kind == "usable_kwh" else actual_nom
    dev_pct = round(((actual_metric - target_metric) / target_metric) * 100.0, 2)
    v_dev_pct = round(((actual_v - v_target) / max(1.0, v_target)) * 100.0, 2)
    power_binding = min_mods_for_power > max_mods_for_target and (best_s * max(0, best_p - 1)) < min_mods_for_power
    v_warn = (
        f"Resolved battery pack voltage {actual_v:.1f} V ({best_s}S x {v_mod_f:.1f} V) deviates by {v_dev_pct:+.1f}% "
        f"from target_pack_voltage_v={v_target:.1f} V; verify PCS DC bus window compatibility."
        if abs(v_dev_pct) > 15.0
        else None
    )

    summary = {
        "mode": f"auto_from_{metric_kind}",
        "requested_target_usable_kwh": round(req_usable, 3) if target_usable_kwh is not None else None,
        "requested_target_nominal_kwh": round(req_nom, 3) if target_nominal_kwh is not None else None,
        "target_pack_voltage_v": round(v_target, 2),
        "voltage_anchor_source": v_anchor_source,
        "resolved_series_count": best_s,
        "resolved_parallel_count": best_p,
        "actual_pack_voltage_v": actual_v,
        "voltage_deviation_pct": v_dev_pct,
        "actual_nominal_energy_kwh": actual_nom,
        "actual_usable_energy_kwh": actual_usable,
        "capacity_deviation_pct": dev_pct,
        "power_ceiling_binding": power_binding,
    }
    if v_warn is not None:
        summary["voltage_warning"] = v_warn
    return best_s, best_p, summary

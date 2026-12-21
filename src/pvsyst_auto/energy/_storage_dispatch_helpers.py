"""Pure battery strategy, SOC validation, dispatch-window and TOU helpers.

Kept independent from storage.py so callers can continue importing legacy symbols.
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

from pvsyst_auto.pvobject import finite
from pvsyst_auto.validation import pos_finite as _pos_finite

STRATEGIES = {"self_consumption": "SelfConsumption", "weak_grid": "WeakGrid", "peak_shaving": "PeakShaving", "power_shift": "PowerShift"}
CHARGING_STRATEGIES = {
    "pv_available": "PVAvailable", "pv_above_thresh": "PVaboveThresh",
    "pv_to_grid_min": "PVToGridMin", "pv_prod_fraction": "PVProdFraction", "spec_charg_power": "SpecChargPower",
}
DISCHARGING_STRATEGIES = {
    "immediate": "Immediate", "after_sunset": "AfterSunset", "night": "Night",
    "hour_window": "MinMaxHour", "specified_hours": "SpecifiedHours",
}
KNOWN_PAIRS = frozenset({
    ("SelfConsumption", "PVAvailable", "Immediate"), ("WeakGrid", "PVAvailable", "Immediate"),
    ("PeakShaving", "PVToGridMin", "Immediate"), ("PeakShaving", "PVToGridMin", "AfterSunset"), ("PeakShaving", "PVToGridMin", "MinMaxHour"),
    ("PeakShaving", "PVaboveThresh", "Immediate"), ("PeakShaving", "PVaboveThresh", "AfterSunset"), ("PeakShaving", "PVaboveThresh", "MinMaxHour"),
    ("PowerShift", "PVProdFraction", "SpecifiedHours"), ("PowerShift", "PVProdFraction", "Night"), ("PowerShift", "PVProdFraction", "MinMaxHour"),
    ("PowerShift", "SpecChargPower", "SpecifiedHours"), ("PowerShift", "SpecChargPower", "Night"), ("PowerShift", "SpecChargPower", "MinMaxHour"),
    ("PowerShift", "PVToGridMin", "SpecifiedHours"), ("PowerShift", "PVToGridMin", "Night"), ("PowerShift", "PVToGridMin", "MinMaxHour"),
})
STRATEGY_KEYS = ("strategy", "charging_strategy", "discharging_strategy")
CONTROL_UPDATE_KEYS = frozenset({
    "strategy", "charging_strategy", "discharging_strategy", "grid_limit_kw",
    "charging_pv_fraction", "charging_power_kw", "charging_schedule_48",
    "discharging_power_kw", "discharging_schedule_48", "discharge_start_hour", "discharge_end_hour",
})
WINDOW = "MinMaxHour"

def _validate_48_slots(sched, maximum: float, require_positive: bool, error: str) -> None:
    if sched is None:
        return
    if len(sched) != 48 or any(not 0 <= v <= maximum for v in sched) or (require_positive and max(sched) <= 0):
        raise ValueError(error)


def validate_storage(state, *, allow_weak=False, preserved=None):
    if not state["soc_min"] < state["soc_max"]:
        raise ValueError("Require soc_min < soc_max")
    for name in ("initial_soc", "reserve_soc"):
        if not state["soc_min"] <= state[name] <= state["soc_max"]:
            raise ValueError(name + " must lie within the declared SOC bounds")
    for prefix in ("charger", "battery_inverter"):
        if state[prefix + "_euro_efficiency_pct"] > state[prefix + "_max_efficiency_pct"]:
            raise ValueError(prefix + " Euro efficiency must not exceed max efficiency")
    pair = tuple(state[name] for name in STRATEGY_KEYS)
    if pair not in KNOWN_PAIRS:
        raise ValueError(f"Unsupported storage triplet {pair}")
    if state["strategy"] == "WeakGrid" and not allow_weak:
        raise ValueError("WeakGrid requires separately validated grid availability input")
    if preserved is not None and pair == tuple(preserved[name] for name in STRATEGY_KEYS):
        return
    if state["strategy"] == "PeakShaving" and state.get("grid_limit_kw") is None and state.get("grid_limit_kva") is None:
        raise ValueError("PeakShaving requires an enabled PLimGrid")
    if state["strategy"] == "PowerShift":
        chg, dis = state["charging_strategy"], state["discharging_strategy"]
        if chg == "PVProdFraction":
            frac = state.get("charging_pv_fraction")
            if frac is None or not 0 < frac <= 1:
                raise ValueError("PowerShift PVProdFraction requires charging_pv_fraction in (0, 1]")
            _validate_48_slots(state.get("charging_schedule_48"), 1, True, "PVProdFraction charging_schedule_48 must contain 48 slots in [0, 1] with at least one > 0")
        elif chg == "SpecChargPower":
            if (state.get("charging_power_kw") or 0) <= 0:
                raise ValueError("PowerShift SpecChargPower requires positive charging_power_kw")
            _validate_48_slots(state.get("charging_schedule_48"), math.inf, True, "SpecChargPower charging_schedule_48 must contain 48 non-negative slots with at least one > 0")
        elif chg == "PVToGridMin":
            pwr = state.get("charging_power_kw")
            if pwr is None or pwr < 0:
                raise ValueError("PowerShift PVToGridMin requires non-negative charging_power_kw")
            _validate_48_slots(state.get("charging_schedule_48"), math.inf, False, "PVToGridMin charging_schedule_48 must contain 48 non-negative slots")
        if (state.get("discharging_power_kw") or 0) <= 0:
            raise ValueError(f"PowerShift {dis} requires positive discharging_power_kw")
        if dis == "SpecifiedHours":
            _validate_48_slots(state.get("discharging_schedule_48"), math.inf, True, "SpecifiedHours discharging_schedule_48 must contain 48 non-negative slots with at least one > 0")


def _apply_hour_window_bounds(spec: dict, base: dict | None, *, allow_inherit: bool, dis: str, resolved: dict) -> None:
    if dis == WINDOW:
        sh = spec.get("discharge_start_hour", base.get("HourBegDisch") if allow_inherit and base else None)
        eh = spec.get("discharge_end_hour", base.get("HourEndDisch") if allow_inherit and base else None)
        if type(sh) is not int or type(eh) is not int or not (0 <= sh <= 23 and 0 <= eh <= 23) or sh == eh:
            raise ValueError("hour_window requires distinct integer discharge_start_hour and discharge_end_hour in 0..23")
        resolved.update(HourBegDisch=sh, HourEndDisch=eh)
    elif "discharge_start_hour" in spec or "discharge_end_hour" in spec:
        raise ValueError("discharge_start_hour/discharge_end_hour apply only to discharging_strategy='hour_window'")


def _resolve_48_slot_schedule(spec: dict, base: dict | None, *, same_mode: bool, schedule_key: str,
                              scalar_key: str, maximum: float, require_positive: bool, mode_label: str) -> tuple[float, list[float]]:
    sched = spec.get(schedule_key, base.get(schedule_key) if same_mode and base else None)
    scalar = spec.get(scalar_key, base.get(scalar_key) if same_mode and base else None)
    if sched is not None:
        if not isinstance(sched, list) or len(sched) != 48:
            raise ValueError(f"{schedule_key} must contain 48 values")
        sched = [finite(v, f"{schedule_key} slot", 0, maximum) for v in sched]
        if require_positive and max(sched) <= 0:
            raise ValueError(f"{mode_label} {schedule_key} requires at least one slot > 0")
        if scalar is None:
            scalar = max(sched)
    elif scalar is not None:
        scalar = finite(scalar, scalar_key, 0, maximum, positive=require_positive)
        sched = [scalar] * 48
    else:
        raise ValueError(f"PowerShift {mode_label} requires {scalar_key} and/or {schedule_key}")
    return finite(scalar, scalar_key, 0, maximum, positive=require_positive), sched


def resolve_storage_controls(spec: dict, *, base: dict | None = None, inherited_limit: dict | None = None) -> dict:
    """Resolve and strictly validate strategy, charging/discharging modes, schedules, and limits."""
    strat_key = spec.get("strategy")
    if strat_key is not None:
        if strat_key not in STRATEGIES:
            raise ValueError("strategy must be self_consumption, weak_grid, peak_shaving, or power_shift")
        strategy = STRATEGIES[strat_key]
    elif base is not None:
        strategy = base["strategy"]
    else:
        raise ValueError("strategy is required")

    def _map(raw, mapping, label, default_val):
        if raw is None:
            return default_val
        if raw not in mapping:
            raise ValueError(f"Invalid {label}: {raw!r}")
        return mapping[raw]

    same_strategy = base is not None and strategy == base["strategy"]
    if strategy in ("SelfConsumption", "WeakGrid"):
        chg = _map(spec.get("charging_strategy"), CHARGING_STRATEGIES, "charging_strategy", "PVAvailable")
        dis = _map(spec.get("discharging_strategy"), DISCHARGING_STRATEGIES, "discharging_strategy", "Immediate")
        if (chg, dis) != ("PVAvailable", "Immediate"):
            raise ValueError(f"{strategy} requires charging_strategy='pv_available' and discharging_strategy='immediate'")
        present = (CONTROL_UPDATE_KEYS - {"strategy", "charging_strategy", "discharging_strategy"}) & set(spec)
        if present:
            raise ValueError(f"{strategy} does not accept {sorted(present)}")
        return {"strategy": strategy, "charging_strategy": chg, "discharging_strategy": dis}

    if strategy == "PeakShaving":
        chg = _map(spec.get("charging_strategy"), CHARGING_STRATEGIES, "charging_strategy", base["charging_strategy"] if same_strategy else "PVaboveThresh")
        dis = _map(spec.get("discharging_strategy"), DISCHARGING_STRATEGIES, "discharging_strategy", base["discharging_strategy"] if same_strategy else "Immediate")
        if (strategy, chg, dis) not in KNOWN_PAIRS:
            raise ValueError(f"Unsupported PeakShaving pair ({chg}, {dis})")
        present = {"charging_pv_fraction", "charging_power_kw", "charging_schedule_48", "discharging_power_kw", "discharging_schedule_48"} & set(spec)
        if present:
            raise ValueError(f"PeakShaving does not accept PowerShift fields {sorted(present)}")
        resolved = {"strategy": strategy, "charging_strategy": chg, "discharging_strategy": dis}
        if "grid_limit_kw" in spec:
            resolved["grid_limit_kw"] = finite(spec["grid_limit_kw"], "grid_limit_kw", 0, math.inf, positive=True)
        else:
            limits = base if base is not None else inherited_limit or {}
            if "grid_limit_kw" in limits:
                resolved["grid_limit_kw"] = limits["grid_limit_kw"]
            elif "grid_limit_kva" in limits:
                if not same_strategy:
                    raise ValueError("Native apparent grid limits use kVA and cannot be inherited as grid_limit_kw")
                resolved["grid_limit_kva"] = limits["grid_limit_kva"]
            else:
                raise ValueError("PeakShaving requires grid_limit_kw (or an existing PLimGrid on pvSystem)")
        _apply_hour_window_bounds(spec, base, allow_inherit=same_strategy, dis=dis, resolved=resolved)
        return resolved

    chg = _map(spec.get("charging_strategy"), CHARGING_STRATEGIES, "charging_strategy", base["charging_strategy"] if same_strategy else "PVProdFraction")
    dis = _map(spec.get("discharging_strategy"), DISCHARGING_STRATEGIES, "discharging_strategy", base["discharging_strategy"] if same_strategy else "SpecifiedHours")
    if (strategy, chg, dis) not in KNOWN_PAIRS:
        raise ValueError(f"Unsupported PowerShift pair ({chg}, {dis}); note AfterSunset is rejected by PVsyst for PowerShift")
    resolved = {"strategy": strategy, "charging_strategy": chg, "discharging_strategy": dis}
    if "grid_limit_kw" in spec:
        resolved["grid_limit_kw"] = finite(spec["grid_limit_kw"], "grid_limit_kw", 0, math.inf, positive=True)
    same_chg = same_strategy and chg == base["charging_strategy"]
    if chg == "PVProdFraction":
        if "charging_power_kw" in spec:
            raise ValueError("PVProdFraction uses charging_pv_fraction, not charging_power_kw")
        frac, sched = _resolve_48_slot_schedule(spec, base, same_mode=same_chg, schedule_key="charging_schedule_48", scalar_key="charging_pv_fraction", maximum=1, require_positive=True, mode_label="PVProdFraction")
        resolved.update(charging_pv_fraction=frac, charging_schedule_48=sched)
    else:
        if "charging_pv_fraction" in spec:
            raise ValueError(f"{chg} uses charging_power_kw, not charging_pv_fraction")
        pwr, sched = _resolve_48_slot_schedule(spec, base, same_mode=same_chg, schedule_key="charging_schedule_48", scalar_key="charging_power_kw", maximum=math.inf, require_positive=(chg == "SpecChargPower"), mode_label=chg)
        resolved.update(charging_power_kw=pwr, charging_schedule_48=sched)
    same_dis = same_strategy and dis == base["discharging_strategy"]
    if dis == "SpecifiedHours":
        if "discharge_start_hour" in spec or "discharge_end_hour" in spec:
            raise ValueError("discharge_start_hour/discharge_end_hour apply only to hour_window")
        dpwr, dsched = _resolve_48_slot_schedule(spec, base, same_mode=same_dis, schedule_key="discharging_schedule_48", scalar_key="discharging_power_kw", maximum=math.inf, require_positive=True, mode_label="SpecifiedHours")
        resolved.update(discharging_power_kw=dpwr, discharging_schedule_48=dsched)
    else:
        if "discharging_schedule_48" in spec:
            raise ValueError(f"discharging_schedule_48 applies only to discharging_strategy='specified_hours', not {dis}")
        dpwr = spec.get("discharging_power_kw", base.get("discharging_power_kw") if same_dis else None)
        if dpwr is None:
            raise ValueError(f"PowerShift {dis} requires discharging_power_kw")
        resolved["discharging_power_kw"] = finite(dpwr, "discharging_power_kw", 0, math.inf, positive=True)
        _apply_hour_window_bounds(spec, base, allow_inherit=same_dis, dis=dis, resolved=resolved)
    return resolved



def _resolve_hourly_rates(tariff: dict, *, month: int, day_type: str) -> list[dict[str, Any]]:
    if day_type not in ("weekday", "weekend"):
        raise ValueError("Resolve one concrete day type at a time")
    is_weekend = day_type == "weekend"
    resolved: list[dict[str, Any]] = []
    for hour in range(24):
        name, imp, exp = "default", tariff["import_tariff"], tariff["feed_in_tariff"]
        for period in tariff["tou_schedule"]:
            if ((period["months"] is None or month in period["months"])
                    and not (period["day_type"] == "weekday" and is_weekend)
                    and not (period["day_type"] == "weekend" and not is_weekend)
                    and hour in period["hours"]):
                name, imp, exp = period["name"], period["import_rate"], period["export_rate"]
                break
        resolved.append({"hour": hour, "period": name, "import_rate": round(imp, 6), "export_rate": round(exp, 6)})
    return resolved


def _segment_day(hourly: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse consecutive hours with identical import_rate into contiguous segments."""
    segments: list[dict[str, Any]] = []
    for rec in hourly:
        if segments and abs(segments[-1]["rate"] - rec["import_rate"]) < 1e-9:
            segments[-1]["hours"].append(rec["hour"])
        else:
            segments.append({"period": rec["period"], "rate": rec["import_rate"], "hours": [rec["hour"]]})
    return segments


def plan_tou_storage_schedule(
    *, tou_schedule: list[dict[str, Any]], charge_power_kw: float, discharge_power_kw: float | None = None,
    usable_energy_kwh: float | None = None, cycles_per_day: int = 2, round_trip_efficiency: float = 0.88,
    min_spread: float = 0.05, month: int = 7, day_type: str = "weekday", charging_strategy: str = "spec_charg_power",
    default_import_rate: float = 0.0, default_export_rate: float = 0.0,
) -> dict[str, Any]:
    """Derive a PVsyst PowerShift 48-slot (half-hour) schedule from a TOU tariff schedule."""
    from pvsyst_auto.engineering.economics import _validate_tariff

    ch_kw = _pos_finite(charge_power_kw, "charge_power_kw")
    dis_kw = _pos_finite(discharge_power_kw, "discharge_power_kw") if discharge_power_kw is not None else ch_kw
    usable_kwh = _pos_finite(usable_energy_kwh, "usable_energy_kwh") if usable_energy_kwh is not None else None
    if type(cycles_per_day) is not int or cycles_per_day not in (1, 2):
        raise ValueError("cycles_per_day must be 1 or 2")
    rte = _pos_finite(round_trip_efficiency, "round_trip_efficiency")
    if not 0.5 <= rte <= 1.0:
        raise ValueError("round_trip_efficiency must be in [0.5, 1.0]")
    min_sp = _pos_finite(min_spread, "min_spread", allow_zero=True)
    if type(month) is not int or not 1 <= month <= 12:
        raise ValueError("month must be an integer in 1..12")
    if day_type not in ("all", "weekday", "weekend"):
        raise ValueError("day_type must be 'all', 'weekday', or 'weekend'")
    if charging_strategy not in ("spec_charg_power", "pv_prod_fraction"):
        raise ValueError("charging_strategy must be 'spec_charg_power' or 'pv_prod_fraction'")

    tar = _validate_tariff({"mode": "tou", "import_tariff": default_import_rate, "feed_in_tariff": default_export_rate, "tou_schedule": tou_schedule})
    if day_type == "all":
        plans = {
            day: plan_tou_storage_schedule(
                tou_schedule=tou_schedule, charge_power_kw=ch_kw, discharge_power_kw=dis_kw,
                usable_energy_kwh=usable_kwh, cycles_per_day=cycles_per_day, round_trip_efficiency=rte,
                min_spread=min_sp, month=month, day_type=day, charging_strategy=charging_strategy,
                default_import_rate=default_import_rate, default_export_rate=default_export_rate,
            ) for day in ("weekday", "weekend")
        }
        weekday = plans["weekday"]
        if weekday["hourly_rates"] == plans["weekend"]["hourly_rates"]:
            return {**weekday, "day_type": "all"}
        return {
            "status": "split", "month": month, "day_type": "all", "schedules_by_day_type": plans,
            "warnings": ["Weekday and weekend rates differ. Apply the corresponding day's storage_updates."],
        }
    hourly = _resolve_hourly_rates(tar, month=month, day_type=day_type)
    rates, segments = [h["import_rate"] for h in hourly], _segment_day(hourly)
    min_rate, max_rate, warnings, raw_cycles = min(rates), max(rates), [], []
    meets_spread = lambda high, low: (Decimal(str(high)) - Decimal(str(min_sp))) * Decimal(str(rte)) >= Decimal(str(low))

    if not meets_spread(max_rate, min_rate):
        warnings.append(f"Maximum effective spread ({max_rate - min_rate / rte:.4f}) is below min_spread ({min_sp:.4f}); returning idle 48-slot schedules to avoid unprofitable cycling.")
    else:
        n_seg = len(segments)
        peak_indices = [
            i for i, seg in enumerate(segments)
            if meets_spread(seg["rate"], min_rate) and (i == 0 or seg["rate"] >= segments[i - 1]["rate"]) and (i == n_seg - 1 or seg["rate"] >= segments[i + 1]["rate"])
        ] or [i for i, seg in enumerate(segments) if abs(seg["rate"] - max_rate) < 1e-9]
        chosen_peaks = sorted(sorted(peak_indices, key=lambda i: (-segments[i]["rate"], segments[i]["hours"][0]))[:cycles_per_day])
        used_hours = {h for idx in chosen_peaks for h in segments[idx]["hours"]}
        prev_peak_idx = -1
        for peak_idx in chosen_peaks:
            peak_seg = segments[peak_idx]
            cands = [j for j in range(prev_peak_idx + 1, peak_idx) if not (used_hours & set(segments[j]["hours"]))]
            if peak_idx == chosen_peaks[0]:
                cands.extend(range(chosen_peaks[-1] + 1, n_seg))
            best_ch_idx, best_spread = None, -1e9
            for j in cands:
                spread = peak_seg["rate"] - (segments[j]["rate"] / rte)
                if meets_spread(peak_seg["rate"], segments[j]["rate"]) and spread > best_spread:
                    best_ch_idx, best_spread = j, spread
            if best_ch_idx is not None:
                ch_seg = segments[best_ch_idx]
                used_hours.update(ch_seg["hours"])
                raw_cycles.append({
                    "charge_hours": list(ch_seg["hours"]), "discharge_hours": list(peak_seg["hours"]),
                    "charge_period": ch_seg["period"], "discharge_period": peak_seg["period"],
                    "avg_charge_rate": ch_seg["rate"], "avg_discharge_rate": peak_seg["rate"],
                    "effective_spread": round(best_spread, 5),
                })
                prev_peak_idx = peak_idx
        if not raw_cycles:
            warnings.append("No chronological charge-then-discharge window pair satisfied min_spread; returning idle schedules.")

    ch_48, dis_48, eta_one, planned_cycles = [0.0] * 48, [0.0] * 48, math.sqrt(rte), []
    for c_idx, cyc in enumerate(raw_cycles, start=1):
        ch_hours, dis_hours = cyc["charge_hours"], cyc["discharge_hours"]
        ch_slots = [s for h in ch_hours for s in (2 * h, 2 * h + 1)]
        dis_slots = [s for h in dis_hours for s in (2 * h, 2 * h + 1)]
        eff_ch_kw, eff_dis_kw = ch_kw, dis_kw
        if usable_kwh is not None:
            if ch_slots:
                eff_ch_kw = min(ch_kw, (usable_kwh / eta_one) / (len(ch_slots) * 0.5))
            if dis_slots:
                eff_dis_kw = min(dis_kw, (usable_kwh * eta_one) / (len(dis_slots) * 0.5))
        eff_ch_kw, eff_dis_kw = round(eff_ch_kw, 3), round(eff_dis_kw, 3)
        if charging_strategy == "spec_charg_power":
            eff_dis_kw = min(eff_dis_kw, math.floor((eff_ch_kw * len(ch_slots) * rte / len(dis_slots)) * 1000) / 1000)
        for s in ch_slots:
            ch_48[s] = eff_ch_kw
        for s in dis_slots:
            dis_48[s] = eff_dis_kw
        planned_cycles.append({
            "cycle": c_idx, "charge_period": cyc["charge_period"], "discharge_period": cyc["discharge_period"],
            "charge_hours": ch_hours, "discharge_hours": dis_hours,
            "charge_power_kw": eff_ch_kw, "discharge_power_kw": eff_dis_kw,
            "avg_charge_rate": round(cyc["avg_charge_rate"], 4), "avg_discharge_rate": round(cyc["avg_discharge_rate"], 4),
            "effective_spread": cyc["effective_spread"],
            "planned_charge_kwh": round(eff_ch_kw * len(ch_slots) * 0.5, 2),
            "planned_discharge_kwh": round(eff_dis_kw * len(dis_slots) * 0.5, 2),
        })

    storage_updates: dict[str, Any] = {
        "coupling": "ac_coupled", "strategy": "power_shift", "charging_strategy": charging_strategy,
        "discharging_strategy": "specified_hours", "max_charge_ac_kw": round(ch_kw, 3),
        "max_discharge_ac_kw": round(dis_kw, 3), "discharging_schedule_48": dis_48,
    }
    if charging_strategy == "spec_charg_power":
        storage_updates["charging_schedule_48"] = ch_48
    else:
        storage_updates["charging_pv_fraction"] = 1.0

    return {
        "status": "ok" if planned_cycles else "idle", "month": month, "day_type": day_type,
        "requested_cycles_per_day": cycles_per_day, "planned_cycles_count": len(planned_cycles),
        "round_trip_efficiency": rte, "min_spread": min_sp, "cycles": planned_cycles,
        "charging_schedule_48": ch_48, "discharging_schedule_48": dis_48,
        "storage_updates": storage_updates, "hourly_rates": hourly, "warnings": warnings,
    }


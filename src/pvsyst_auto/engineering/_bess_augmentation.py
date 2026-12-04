"""25-year BESS SOH degradation, capacity augmentation tranches, LCOS, and P50/P75/P90 DSCR summary."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.validation import finite_number as _finite

_ALLOWED_AUG_KEYS = frozenset({
    "enabled",
    "calendar_fade_pct_per_year",
    "cycle_fade_pct_per_1000_efc",
    "min_soh_threshold",
    "target_soh",
    "augmentation_cost_per_kwh",
    "annual_cost_decline_pct",
    "augmentation_years",
    "annual_efc",
    "bess_opex_pct_capex",
    "charging_cost_per_kwh",
})


def validate_bess_augmentation(raw: dict | None, life: int) -> dict | None:
    """Validate optional ``financial.bess_augmentation`` configuration."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("financial.bess_augmentation must be an object")
    unknown = sorted(set(raw.keys()) - _ALLOWED_AUG_KEYS)
    if unknown:
        raise ValueError(f"financial.bess_augmentation contains unsupported key(s): {', '.join(unknown)}")
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("financial.bess_augmentation.enabled must be a boolean")
    if not enabled:
        return None

    min_soh = _finite(raw.get("min_soh_threshold", 0.80), "financial.bess_augmentation.min_soh_threshold", minimum=0.50, maximum=0.98)
    target_soh = _finite(raw.get("target_soh", 1.00), "financial.bess_augmentation.target_soh", minimum=0.60, maximum=1.05)
    if target_soh <= min_soh:
        raise ValueError("financial.bess_augmentation.target_soh must be > min_soh_threshold")

    aug_years_raw = raw.get("augmentation_years")
    aug_years: list[int] | None = None
    if aug_years_raw is not None:
        if not isinstance(aug_years_raw, list) or not aug_years_raw:
            raise ValueError("financial.bess_augmentation.augmentation_years must be a non-empty list of years")
        parsed_years: list[int] = []
        for idx, yr in enumerate(aug_years_raw):
            if isinstance(yr, bool) or not isinstance(yr, int) or not (1 <= yr <= life):
                raise ValueError(f"financial.bess_augmentation.augmentation_years[{idx}] must be an int in 1..{life}")
            if yr not in parsed_years:
                parsed_years.append(yr)
        aug_years = sorted(parsed_years)

    return {
        "enabled": True,
        "calendar_fade_pct_per_year": _finite(raw.get("calendar_fade_pct_per_year", 2.0), "financial.bess_augmentation.calendar_fade_pct_per_year", minimum=0.0, maximum=15.0),
        "cycle_fade_pct_per_1000_efc": _finite(raw.get("cycle_fade_pct_per_1000_efc", 3.0), "financial.bess_augmentation.cycle_fade_pct_per_1000_efc", minimum=0.0, maximum=25.0),
        "min_soh_threshold": min_soh,
        "target_soh": target_soh,
        "augmentation_cost_per_kwh": (
            _finite(raw["augmentation_cost_per_kwh"], "financial.bess_augmentation.augmentation_cost_per_kwh", minimum=0.0)
            if raw.get("augmentation_cost_per_kwh") is not None else None
        ),
        "annual_cost_decline_pct": _finite(raw.get("annual_cost_decline_pct", 4.0), "financial.bess_augmentation.annual_cost_decline_pct", minimum=-10.0, maximum=25.0),
        "augmentation_years": aug_years,
        "annual_efc": (
            _finite(raw["annual_efc"], "financial.bess_augmentation.annual_efc", minimum=0.0, maximum=1500.0)
            if raw.get("annual_efc") is not None else None
        ),
        "bess_opex_pct_capex": _finite(raw.get("bess_opex_pct_capex", 1.5), "financial.bess_augmentation.bess_opex_pct_capex", minimum=0.0, maximum=20.0),
        "charging_cost_per_kwh": _finite(raw.get("charging_cost_per_kwh", 0.0), "financial.bess_augmentation.charging_cost_per_kwh", minimum=0.0),
    }


def build_bess_augmentation_plan(
    *,
    aug_cfg: dict[str, Any],
    battery_kwh: float,
    battery_capex_per_kwh: float | None,
    life: int,
    discount_rate_pct: float,
    annual_discharge_kwh: float | None = None,
    has_measured_discharge: bool = False,
    full_replacement_events: list[dict[str, Any]] | None = None,
    currency: str = "CNY",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Simulate year-by-year BESS SOH, augmentation top-up tranches, unified full replacements, and standalone LCOS."""
    if battery_kwh <= 0.0:
        return [], {"enabled": False, "reason": "no_battery_capacity"}

    base_unit_cost = aug_cfg["augmentation_cost_per_kwh"]
    if base_unit_cost is None:
        if battery_capex_per_kwh is None or battery_capex_per_kwh <= 0.0:
            raise ValueError(
                "financial.bess_augmentation requires augmentation_cost_per_kwh or financial.battery_capex_per_kwh > 0"
            )
        base_unit_cost = battery_capex_per_kwh * 0.65

    init_bess_capex = battery_kwh * float(battery_capex_per_kwh if battery_capex_per_kwh is not None else base_unit_cost)
    cal_fade = aug_cfg["calendar_fade_pct_per_year"] / 100.0
    cyc_fade = aug_cfg["cycle_fade_pct_per_1000_efc"] / 100.0
    min_soh = aug_cfg["min_soh_threshold"]
    target_soh = aug_cfg["target_soh"]
    decline = aug_cfg["annual_cost_decline_pct"] / 100.0
    explicit_years = set(aug_cfg["augmentation_years"]) if aug_cfg["augmentation_years"] is not None else None
    r = discount_rate_pct / 100.0

    full_repl_by_year: dict[int, float] = {}
    for ev in (full_replacement_events or ()):
        yr = int(ev.get("year", 0))
        cost = float(ev.get("cost", 0.0))
        if 1 <= yr <= life and cost >= 0.0:
            full_repl_by_year[yr] = full_repl_by_year.get(yr, 0.0) + cost

    if aug_cfg["annual_efc"] is not None:
        efc = float(aug_cfg["annual_efc"])
        base_dis_kwh = efc * battery_kwh
    elif has_measured_discharge and annual_discharge_kwh is not None:
        base_dis_kwh = max(0.0, float(annual_discharge_kwh))
        efc = base_dis_kwh / battery_kwh
    elif annual_discharge_kwh is not None and annual_discharge_kwh > 0.0:
        base_dis_kwh = float(annual_discharge_kwh)
        efc = base_dis_kwh / battery_kwh
    else:
        efc = 300.0
        base_dis_kwh = efc * battery_kwh

    assumed_rte = 0.88
    annual_fade = cal_fade + cyc_fade * (efc / 1000.0)
    bess_annual_opex = init_bess_capex * (aug_cfg["bess_opex_pct_capex"] / 100.0)
    charge_rate = float(aug_cfg["charging_cost_per_kwh"])

    soh = 1.0
    rep_events: list[dict[str, Any]] = []
    schedule: list[dict[str, Any]] = []
    pv_costs = init_bess_capex
    pv_energy = 0.0
    tot_aug_kwh = 0.0
    tot_aug_cost = 0.0
    tot_repl_cost = 0.0
    tot_dis_kwh = 0.0

    for year in range(1, life + 1):
        soh_start = soh
        soh_after_fade = max(0.20, soh_start - annual_fade)
        added_kwh = 0.0
        unit_cost_y = max(0.0, base_unit_cost * ((1.0 - decline) ** (year - 1)))
        aug_cost_y = 0.0
        repl_cost_y = full_repl_by_year.get(year, 0.0)
        soh_end = soh_after_fade

        if year in full_repl_by_year:
            # Full pack replacement (including $0 warranty swap) restores SOH to 100% and suppresses same-year top-up.
            soh_end = 1.0
            tot_repl_cost += repl_cost_y
        else:
            need_aug = (
                (year in explicit_years)
                if explicit_years is not None
                else (soh_after_fade < min_soh and year < life)
            )
            if need_aug and soh_after_fade < target_soh:
                added_kwh = battery_kwh * (target_soh - soh_after_fade)
                aug_cost_y = added_kwh * unit_cost_y
                soh_end = target_soh
                rep_events.append({
                    "year": year,
                    "cost": round(aug_cost_y, 2),
                    "label": f"bess_augmentation_y{year}",
                })
                tot_aug_kwh += added_kwh
                tot_aug_cost += aug_cost_y

        avg_soh_y = 0.5 * (soh_start + soh_end)
        dis_y = base_dis_kwh * min(1.0, avg_soh_y)
        chg_cost_y = (dis_y / assumed_rte) * charge_rate if (charge_rate > 0.0 and dis_y > 0.0) else 0.0
        disc_f = 1.0 / ((1.0 + r) ** year)
        pv_costs += (bess_annual_opex + aug_cost_y + repl_cost_y + chg_cost_y) * disc_f
        pv_energy += dis_y * disc_f
        tot_dis_kwh += dis_y

        schedule.append({
            "year": year,
            "soh_start": round(soh_start, 4),
            "soh_pre_augmentation": round(soh_after_fade, 4),
            "soh_end": round(soh_end, 4),
            "annual_efc": round(efc, 1),
            "discharged_kwh": round(dis_y, 2),
            "augmented_kwh": round(added_kwh, 2),
            "augmentation_unit_cost": round(unit_cost_y, 2),
            "augmentation_cost": round(aug_cost_y, 2),
            "replacement_cost": round(repl_cost_y, 2),
            "bess_opex": round(bess_annual_opex, 2),
            "charging_cost": round(chg_cost_y, 2),
            "discount_factor": round(disc_f, 6),
        })
        soh = soh_end

    lcos = (pv_costs / pv_energy) if pv_energy > 0.0 else None
    summary = {
        "enabled": True,
        "currency": currency,
        "initial_battery_kwh": round(battery_kwh, 2),
        "initial_bess_capex": round(init_bess_capex, 2),
        "charging_cost_per_kwh": round(charge_rate, 6),
        "assumed_rte": assumed_rte,
        "annual_efc": round(efc, 1),
        "annual_fade_pct": round(annual_fade * 100.0, 3),
        "min_soh_threshold": min_soh,
        "target_soh": target_soh,
        "tranche_count": len(rep_events),
        "augmentation_years": [ev["year"] for ev in rep_events],
        "full_replacement_years": sorted(full_repl_by_year.keys()),
        "total_augmented_kwh": round(tot_aug_kwh, 2),
        "total_augmentation_cost": round(tot_aug_cost, 2),
        "total_replacement_cost": round(tot_repl_cost, 2),
        "lifetime_discharged_kwh": round(tot_dis_kwh, 2),
        "lcos": round(lcos, 5) if (lcos is not None and math.isfinite(lcos)) else None,
        "schedule": schedule,
    }
    return rep_events, summary

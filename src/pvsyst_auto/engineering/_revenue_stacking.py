"""Multi-layer revenue stacking: capacity lease, ancillary reserve, and PPA/CfD hedge schedules.

Re-exports spot-price loader/settlement helpers from ``_spot_prices`` for backward compatibility.
"""
from __future__ import annotations
from typing import Sequence

from array import array
from typing import Any

from pvsyst_auto.engineering._spot_prices import (
    load_spot_price_series,
    settle_spot_multi_csv_year1,
    validate_spot_price_config,
)
from pvsyst_auto.validation import finite_number as _finite

__all__ = [
    "validate_spot_price_config",
    "load_spot_price_series",
    "settle_spot_multi_csv_year1",
    "validate_revenue_stacking_config",
    "compute_dispatch_export_rates",
    "compute_ppa_cfd_year1_delta",
    "resolve_ancillary_reserve",
    "build_revenue_stacking_schedule",
    "resolve_scenario_revenue_stacking",
    "scale_stacking_revenues",
]


def _strict_bool(val: Any, label: str) -> bool:
    if type(val) is not bool:
        raise ValueError(f"{label} must be a strict boolean")
    return val


def _strict_int_range(val: Any, label: str, lo: int, hi: int) -> int:
    if type(val) is not int or not (lo <= val <= hi):
        raise ValueError(f"{label} must be an integer in {lo}..{hi}")
    return val


def validate_revenue_stacking_config(raw: Any, life: int) -> dict[str, Any] | None:
    """Validate optional ``financial.revenue_stacking`` multi-layer revenue configuration."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("financial.revenue_stacking must be an object")

    cap_rate = _finite(raw.get("capacity_lease_per_kw_year", 0.0), "revenue_stacking.capacity_lease_per_kw_year", minimum=0.0)
    cap_basis = raw.get("capacity_basis", "pcs_kw")
    if cap_basis not in ("pcs_kw", "installed_dc_kw", "effective_kw"):
        raise ValueError("revenue_stacking.capacity_basis must be 'pcs_kw', 'installed_dc_kw', or 'effective_kw'")
    cap_eff_kw = (
        _finite(raw["capacity_effective_kw"], "revenue_stacking.capacity_effective_kw", minimum=0.0)
        if raw.get("capacity_effective_kw") is not None else None
    )
    if cap_basis == "effective_kw" and cap_rate > 0.0 and cap_eff_kw is None:
        raise ValueError("revenue_stacking.capacity_effective_kw is required when capacity_basis='effective_kw'")
    cap_term = _strict_int_range(raw.get("capacity_term_years", life), "revenue_stacking.capacity_term_years", 1, life)
    cap_esc = _finite(raw.get("capacity_escalation_pct", 0.0), "revenue_stacking.capacity_escalation_pct", minimum=-10.0, maximum=20.0)
    cap_soh = _strict_bool(raw.get("capacity_degrades_with_soh", False), "revenue_stacking.capacity_degrades_with_soh")

    anc_rate = _finite(raw.get("ancillary_rate_per_kw_year", 0.0), "revenue_stacking.ancillary_rate_per_kw_year", minimum=0.0)
    anc_res_kw = _finite(raw.get("ancillary_reserve_kw", 0.0), "revenue_stacking.ancillary_reserve_kw", minimum=0.0)
    anc_soc_pct = _finite(raw.get("ancillary_soc_reserve_pct", 0.0), "revenue_stacking.ancillary_soc_reserve_pct", minimum=0.0, maximum=80.0)
    anc_term = _strict_int_range(raw.get("ancillary_term_years", life), "revenue_stacking.ancillary_term_years", 1, life)
    anc_esc = _finite(raw.get("ancillary_escalation_pct", 0.0), "revenue_stacking.ancillary_escalation_pct", minimum=-10.0, maximum=20.0)

    ppa_raw = raw.get("ppa_cfd")
    ppa_cfg: dict[str, Any] | None = None
    if ppa_raw is not None:
        if not isinstance(ppa_raw, dict):
            raise ValueError("revenue_stacking.ppa_cfd must be an object")
        p_mode = ppa_raw.get("mode", "none")
        if p_mode not in ("none", "fixed_ppa", "two_way_cfd", "floor_collar"):
            raise ValueError("revenue_stacking.ppa_cfd.mode must be 'none', 'fixed_ppa', 'two_way_cfd', or 'floor_collar'")
        if p_mode != "none":
            term_y = _strict_int_range(ppa_raw.get("term_years", life), "revenue_stacking.ppa_cfd.term_years", 1, life)
            cov_share = _finite(ppa_raw.get("covered_share", 1.0), "revenue_stacking.ppa_cfd.covered_share", minimum=0.0, maximum=1.0)
            ppa_esc = _finite(ppa_raw.get("escalation_pct", 0.0), "revenue_stacking.ppa_cfd.escalation_pct", minimum=-10.0, maximum=20.0)
            settle_neg = _strict_bool(ppa_raw.get("settle_negative_hours", False), "revenue_stacking.ppa_cfd.settle_negative_hours")
            strike = floor_p = cap_p = None
            if p_mode in ("fixed_ppa", "two_way_cfd"):
                strike = _finite(ppa_raw.get("strike_price"), "revenue_stacking.ppa_cfd.strike_price", minimum=0.0)
            else:
                floor_p = _finite(ppa_raw.get("floor_price"), "revenue_stacking.ppa_cfd.floor_price", minimum=0.0)
                cap_p = _finite(ppa_raw.get("cap_price"), "revenue_stacking.ppa_cfd.cap_price", minimum=0.0)
                if floor_p > cap_p:
                    raise ValueError("revenue_stacking.ppa_cfd.floor_price must be <= cap_price")
            ppa_cfg = {
                "mode": p_mode, "strike_price": strike, "floor_price": floor_p, "cap_price": cap_p,
                "term_years": term_y, "covered_share": cov_share, "escalation_pct": ppa_esc,
                "settle_negative_hours": settle_neg,
            }

    return {
        "capacity_lease_per_kw_year": cap_rate, "capacity_basis": cap_basis, "capacity_effective_kw": cap_eff_kw,
        "capacity_term_years": cap_term, "capacity_escalation_pct": cap_esc, "capacity_degrades_with_soh": cap_soh,
        "ancillary_rate_per_kw_year": anc_rate, "ancillary_reserve_kw": anc_res_kw,
        "ancillary_soc_reserve_pct": anc_soc_pct, "ancillary_term_years": anc_term,
        "ancillary_escalation_pct": anc_esc, "ppa_cfd": ppa_cfg,
    }


def compute_dispatch_export_rates(
    exp_rates: array,
    *,
    curtail_on_negative_export: bool,
    ppa_cfd: dict[str, Any] | None = None,
) -> array:
    """Compute effective marginal export rate per step seen by DP dispatch (accounting for curtailment & PPA/CfD)."""
    n = len(exp_rates)
    out = array("d", [0.0]) * n
    has_ppa = ppa_cfd is not None and ppa_cfd.get("mode") not in (None, "none")
    p_mode = ppa_cfd["mode"] if has_ppa else "none"
    cov = float(ppa_cfd["covered_share"]) if has_ppa else 0.0
    settle_neg = bool(ppa_cfd["settle_negative_hours"]) if has_ppa else False
    strike = float(ppa_cfd["strike_price"]) if (has_ppa and ppa_cfd.get("strike_price") is not None) else 0.0
    floor_p = float(ppa_cfd["floor_price"]) if (has_ppa and ppa_cfd.get("floor_price") is not None) else 0.0
    cap_p = float(ppa_cfd["cap_price"]) if (has_ppa and ppa_cfd.get("cap_price") is not None) else 0.0

    for i in range(n):
        er = exp_rates[i]
        if curtail_on_negative_export and er < 0.0:
            out[i] = 0.0
            continue
        if not has_ppa or cov <= 0.0 or (er < 0.0 and not settle_neg):
            out[i] = er
            continue
        eff_cov = strike if p_mode in ("fixed_ppa", "two_way_cfd") else min(cap_p, max(floor_p, er))
        out[i] = cov * eff_cov + (1.0 - cov) * er
    return out


def compute_ppa_cfd_year1_delta(
    export_kwh_series: Any,
    exp_rates: Any,
    ppa_cfd: dict[str, Any] | None,
) -> dict[str, float]:
    """Compute exact Year-1 PPA/CfD settlement delta plus covered merchant/strike reference revenues."""
    if ppa_cfd is None or ppa_cfd.get("mode") in (None, "none"):
        return {
            "covered_export_kwh": 0.0, "merchant_export_revenue": 0.0,
            "covered_merchant_revenue": 0.0, "covered_strike_revenue": 0.0,
            "ppa_cfd_settlement_delta": 0.0, "post_cfd_export_revenue": 0.0,
        }
    p_mode = ppa_cfd["mode"]
    cov = float(ppa_cfd["covered_share"])
    settle_neg = bool(ppa_cfd["settle_negative_hours"])
    strike = float(ppa_cfd["strike_price"]) if ppa_cfd.get("strike_price") is not None else 0.0
    floor_p = float(ppa_cfd["floor_price"]) if ppa_cfd.get("floor_price") is not None else 0.0
    cap_p = float(ppa_cfd["cap_price"]) if ppa_cfd.get("cap_price") is not None else 0.0

    cov_kwh_tot = merch_rev = cov_merch = cov_strike = delta_tot = 0.0
    for ek, er in zip(export_kwh_series, exp_rates):
        if ek <= 0.0:
            continue
        merch_rev += ek * er
        if cov <= 0.0 or (er < 0.0 and not settle_neg):
            continue
        ck = ek * cov
        cov_kwh_tot += ck
        eff_p = strike if p_mode in ("fixed_ppa", "two_way_cfd") else min(cap_p, max(floor_p, er))
        cov_merch += ck * er
        cov_strike += ck * eff_p
        delta_tot += ck * (eff_p - er)
    return {
        "covered_export_kwh": cov_kwh_tot, "merchant_export_revenue": merch_rev,
        "covered_merchant_revenue": cov_merch, "covered_strike_revenue": cov_strike,
        "ppa_cfd_settlement_delta": delta_tot, "post_cfd_export_revenue": merch_rev + delta_tot,
    }


def resolve_ancillary_reserve(
    stack_cfg: dict[str, Any] | None,
    *,
    pcs_kw: float,
    bess_kwh: float,
    soc_min: float,
    soc_max: float,
) -> tuple[float, float]:
    """Return ``(reserve_power_kw, reserve_soc_frac)`` strictly deducted from arbitrage hardware."""
    if stack_cfg is None or bess_kwh <= 0.0 or pcs_kw <= 0.0:
        return 0.0, 0.0
    res_kw = min(float(stack_cfg["ancillary_reserve_kw"]), float(pcs_kw))
    res_soc_frac = float(stack_cfg["ancillary_soc_reserve_pct"]) / 100.0
    if res_soc_frac >= 1.0 - 1e-6 and res_kw > 0.0:
        raise ValueError("revenue_stacking.ancillary_soc_reserve_pct leaves zero usable SOC window")
    if soc_max <= soc_min:
        return res_kw, 0.0
    return res_kw, res_soc_frac


def _compute_collar_delta_escalated(
    ek_seq: Sequence[float],
    er_seq: Sequence[float],
    ppa_cfg: dict[str, Any],
    *,
    esc_m: float,
    esc_p: float,
) -> float:
    """Reprice a Floor-Collar contract for a given merchant/PPA escalation pair."""
    cov = float(ppa_cfg["covered_share"])
    floor_p = float(ppa_cfg["floor_price"]) * esc_p
    cap_p = float(ppa_cfg["cap_price"]) * esc_p
    settle_neg = bool(ppa_cfg["settle_negative_hours"])
    delta = 0.0
    for ek, er in zip(ek_seq, er_seq):
        if ek <= 0.0:
            continue
        if er < 0.0 and not settle_neg:
            continue
        er_y = er * esc_m
        if er_y < floor_p:
            delta += ek * cov * (floor_p - er_y)
        elif er_y > cap_p:
            delta += ek * cov * (cap_p - er_y)
    return delta


def build_revenue_stacking_schedule(
    *,
    stack_cfg: dict[str, Any] | None,
    life: int,
    pcs_kw: float = 0.0,
    bess_kwh: float = 0.0,
    installed_dc_kw: float | None = None,
    year1_cfd_delta: float = 0.0,
    year1_covered_merchant_rev: float | None = None,
    year1_covered_strike_rev: float | None = None,
    annual_dispatch_delta_by_year: list[float] | None = None,
    annual_demand_delta_by_year: list[float] | None = None,
    annual_cfd_override_by_year: dict[int, tuple[float, float, float]] | None = None,
    year1_collar_pairs: tuple[Sequence[float], Sequence[float]] | None = None,
    annual_collar_override_by_year: dict[int, tuple[Sequence[float], Sequence[float]]] | None = None,
    tariff_escalation_pct: float = 0.0,
    deg1_pct: float = 1.0,
    deg_ann_pct: float = 0.4,
    yearly_deg_factors: dict[int, float] | None = None,
    bess_soh_by_year: dict[int, float] | None = None,
) -> dict[str, Any] | None:
    """Build 1..life annual revenue-stacking schedule with exact CfD hedge and multi-regime dispatch adjustments."""
    if stack_cfg is None:
        return None

    cap_rate = float(stack_cfg["capacity_lease_per_kw_year"])
    cap_basis = stack_cfg["capacity_basis"]
    if cap_basis == "pcs_kw":
        cap_kw = max(0.0, float(pcs_kw))
    elif cap_basis == "installed_dc_kw":
        cap_kw = max(0.0, float(installed_dc_kw or 0.0))
    else:
        cap_kw = max(0.0, float(stack_cfg["capacity_effective_kw"] or 0.0))
    cap_term = int(stack_cfg["capacity_term_years"])
    cap_esc = float(stack_cfg["capacity_escalation_pct"]) / 100.0
    cap_soh = bool(stack_cfg["capacity_degrades_with_soh"])
    if cap_soh and cap_rate > 0.0 and cap_kw > 0.0 and bess_soh_by_year is None:
        raise ValueError(
            "revenue_stacking.capacity_degrades_with_soh=True requires financial.bess_augmentation "
            "(with battery_kwh > 0) to provide an annual BESS SOH schedule"
        )

    anc_rate = float(stack_cfg["ancillary_rate_per_kw_year"])
    anc_kw = min(float(stack_cfg["ancillary_reserve_kw"]), max(0.0, float(pcs_kw))) if (bess_kwh > 0.0 and pcs_kw > 0.0) else 0.0
    anc_term = int(stack_cfg["ancillary_term_years"])
    anc_esc = float(stack_cfg["ancillary_escalation_pct"]) / 100.0

    ppa_cfg = stack_cfg.get("ppa_cfd")
    has_ppa = ppa_cfg is not None and ppa_cfg.get("mode") not in (None, "none")
    ppa_mode = ppa_cfg["mode"] if has_ppa else "none"
    ppa_term = int(ppa_cfg["term_years"]) if has_ppa else 0
    ppa_esc = float(ppa_cfg["escalation_pct"]) / 100.0 if has_ppa else 0.0
    tar_esc = float(tariff_escalation_pct) / 100.0

    is_exact_hedge = has_ppa and ppa_mode in ("fixed_ppa", "two_way_cfd") and (
        year1_covered_merchant_rev is not None and year1_covered_strike_rev is not None
    )
    deg1, deg_ann = deg1_pct / 100.0, deg_ann_pct / 100.0

    extra_fixed = [0.0] * (life + 1)
    extra_energy = [0.0] * (life + 1)
    covered_merch_arr = [0.0] * (life + 1)
    covered_strike_arr = [0.0] * (life + 1)
    extra_total = [0.0] * (life + 1)
    rows: list[dict[str, Any]] = []
    tot_cap = tot_anc = tot_cfd = 0.0

    for yr in range(1, life + 1):
        deg_f = yearly_deg_factors[yr] if yearly_deg_factors is not None else ((1.0 - deg1) * ((1.0 - deg_ann) ** (yr - 1)))
        soh_f = float(bess_soh_by_year.get(yr, 1.0)) if (cap_soh and bess_soh_by_year is not None) else 1.0
        cap_y = (cap_kw * cap_rate * ((1.0 + cap_esc) ** (yr - 1)) * soh_f) if (yr <= cap_term and cap_rate > 0.0) else 0.0
        anc_y = (anc_kw * anc_rate * ((1.0 + anc_esc) ** (yr - 1))) if (yr <= anc_term and anc_rate > 0.0 and anc_kw > 0.0) else 0.0

        esc_m = (1.0 + tar_esc) ** (yr - 1)
        esc_p = (1.0 + ppa_esc) ** (yr - 1)
        if has_ppa and yr <= ppa_term:
            if annual_cfd_override_by_year and yr in annual_cfd_override_by_year:
                yr_cfd_d, yr_cov_m, yr_cov_s = annual_cfd_override_by_year[yr]
            else:
                yr_cfd_d = year1_cfd_delta
                yr_cov_m = float(year1_covered_merchant_rev or 0.0)
                yr_cov_s = float(year1_covered_strike_rev or 0.0)
            if is_exact_hedge:
                cov_m_y, cov_s_y = yr_cov_m * deg_f, yr_cov_s * deg_f * esc_p
                covered_merch_arr[yr], covered_strike_arr[yr] = cov_m_y, cov_s_y
                cfd_y = cov_s_y - cov_m_y * esc_m
                eng_extra_y = 0.0
            elif ppa_mode == "floor_collar" and (
                (annual_collar_override_by_year and yr in annual_collar_override_by_year)
                or year1_collar_pairs is not None
            ):
                ek_s, er_s = (
                    annual_collar_override_by_year[yr]
                    if (annual_collar_override_by_year and yr in annual_collar_override_by_year)
                    else year1_collar_pairs  # type: ignore[misc]
                )
                cfd_y = _compute_collar_delta_escalated(ek_s, er_s, ppa_cfg, esc_m=esc_m, esc_p=esc_p) * deg_f
                eng_extra_y = cfd_y
            else:
                cfd_y = yr_cfd_d * deg_f * esc_p
                eng_extra_y = cfd_y
        else:
            cfd_y = eng_extra_y = 0.0

        tail_adj_y = (
            float(annual_dispatch_delta_by_year[yr]) * deg_f * esc_m
            if (annual_dispatch_delta_by_year is not None and yr < len(annual_dispatch_delta_by_year))
            else 0.0
        )
        dem_adj_y = (
            float(annual_demand_delta_by_year[yr]) * esc_m
            if (annual_demand_delta_by_year is not None and yr < len(annual_demand_delta_by_year))
            else 0.0
        )

        extra_fixed[yr] = cap_y + anc_y + dem_adj_y
        extra_energy[yr] = eng_extra_y + tail_adj_y
        extra_total[yr] = cap_y + anc_y + cfd_y + tail_adj_y + dem_adj_y
        tot_cap += cap_y
        tot_anc += anc_y
        tot_cfd += cfd_y
        rows.append({
            "year": yr,
            "capacity_revenue": round(cap_y, 2),
            "ancillary_revenue": round(anc_y, 2),
            "ppa_cfd_delta": round(cfd_y, 2),
            "regime_dispatch_adj": round(tail_adj_y + dem_adj_y, 2),
            "stacked_total": round(cap_y + anc_y + cfd_y + tail_adj_y + dem_adj_y, 2),
            "ppa_active": bool(has_ppa and yr <= ppa_term),
        })

    return {
        "enabled": True, "capacity_basis": cap_basis, "capacity_kw": round(cap_kw, 3),
        "ancillary_reserved_kw": round(anc_kw, 3),
        "ancillary_soc_reserve_pct": float(stack_cfg["ancillary_soc_reserve_pct"]) if anc_kw > 0.0 else 0.0,
        "ppa_cfd_mode": ppa_mode, "ppa_cfd_term_years": ppa_term if has_ppa else 0,
        "year1_capacity_revenue": round(rows[0]["capacity_revenue"], 2) if rows else 0.0,
        "year1_ancillary_revenue": round(rows[0]["ancillary_revenue"], 2) if rows else 0.0,
        "year1_ppa_cfd_delta": round(rows[0]["ppa_cfd_delta"], 2) if rows else 0.0,
        "year1_stacked_total": round(rows[0]["stacked_total"], 2) if rows else 0.0,
        "lifetime_capacity_revenue": round(tot_cap, 2), "lifetime_ancillary_revenue": round(tot_anc, 2),
        "lifetime_ppa_cfd_delta": round(tot_cfd, 2), "lifetime_stacked_total": round(sum(extra_total[1:]), 2),
        "extra_fixed_rev_by_year": extra_fixed, "extra_energy_rev_by_year": extra_energy,
        "covered_merch_rev_by_year": covered_merch_arr if is_exact_hedge else None,
        "covered_strike_rev_by_year": covered_strike_arr if is_exact_hedge else None,
        "extra_total_by_year": extra_total, "schedule": rows,
    }


def resolve_scenario_revenue_stacking(
    *,
    stack_cfg: dict[str, Any] | None,
    fin_cfg: dict[str, Any],
    tar_cfg: dict[str, Any],
    settlement: dict[str, Any] | None,
    y1_energy: float,
    pcs_kw: float,
    bat_kwh: float,
    dc_kw: float | None,
    sc_deg_factors: dict[int, float] | None,
    bess_aug_plan: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute public revenue-stacking summary and per-year cashflow/hedge arrays for ``evaluate_economics``."""
    empty = {"plan": None, "extra_total": None, "extra_fixed": None, "extra_energy": None, "covered_merch": None, "covered_strike": None}
    if stack_cfg is None:
        return empty
    ppa_cfg = stack_cfg.get("ppa_cfd")
    y1_cfd_delta = 0.0
    y1_cov_m = y1_cov_s = None
    collar_pairs: tuple[Sequence[float], Sequence[float]] | None = None
    if ppa_cfg is not None and ppa_cfg.get("mode") not in (None, "none"):
        if settlement is not None and "_export_kwh_series" in settlement and "_exp_rates" in settlement:
            ek_s, er_s = settlement["_export_kwh_series"], settlement["_exp_rates"]
            cfd = compute_ppa_cfd_year1_delta(ek_s, er_s, ppa_cfg)
            collar_pairs = (ek_s, er_s)
        elif settlement is not None and settlement.get("tou_breakdown"):
            # Reconstruct exact per-period TOU export volumes and realized export rates!
            ek_list: list[float] = []
            er_list: list[float] = []
            for rec in settlement["tou_breakdown"].values():
                ek = float(rec.get("export_kwh") or 0.0)
                if ek > 0.0:
                    ek_list.append(ek)
                    er_list.append(float(rec.get("export_revenue") or 0.0) / ek)
            cfd = compute_ppa_cfd_year1_delta(ek_list, er_list, ppa_cfg)
            collar_pairs = (ek_list, er_list)
        elif settlement is not None:
            exp_kwh = float(settlement["energy_summary"].get("pv_export_kwh") or 0.0)
            exp_rev = float(settlement["energy_summary"].get("export_revenue") or 0.0)
            realized_rate = (exp_rev / exp_kwh) if exp_kwh > 1e-9 else float(tar_cfg.get("feed_in_tariff") or 0.0)
            cfd = compute_ppa_cfd_year1_delta([exp_kwh], [realized_rate], ppa_cfg)
            collar_pairs = ([exp_kwh], [realized_rate])
        else:
            if tar_cfg["mode"] == "tou":
                raise ValueError("revenue_stacking.ppa_cfd with tariff.mode='tou' requires hourly/sub-hourly result CSVs")
            sc_ratio = float(tar_cfg.get("self_consumption_ratio") or 0.0) if tar_cfg["mode"] != "feed_in" else 0.0
            exp_kwh = float(y1_energy) * max(0.0, 1.0 - sc_ratio)
            fit_rate = float(tar_cfg.get("feed_in_tariff") or 0.0)
            cfd = compute_ppa_cfd_year1_delta([exp_kwh], [fit_rate], ppa_cfg)
            collar_pairs = ([exp_kwh], [fit_rate])
        y1_cfd_delta = cfd["ppa_cfd_settlement_delta"]
        y1_cov_m = cfd["covered_merchant_revenue"]
        y1_cov_s = cfd["covered_strike_revenue"]

    soh_map = (
        {int(r["year"]): float(r["soh_end"]) for r in bess_aug_plan.get("schedule", ())}
        if (bess_aug_plan and bess_aug_plan.get("enabled")) else None
    )
    plan = build_revenue_stacking_schedule(
        stack_cfg=stack_cfg, life=fin_cfg["project_life_years"], pcs_kw=pcs_kw, bess_kwh=bat_kwh,
        installed_dc_kw=dc_kw, year1_cfd_delta=y1_cfd_delta, year1_covered_merchant_rev=y1_cov_m,
        year1_covered_strike_rev=y1_cov_s,
        year1_collar_pairs=collar_pairs if (ppa_cfg and ppa_cfg.get("mode") == "floor_collar") else None,
        tariff_escalation_pct=fin_cfg["tariff_escalation_pct"],
        deg1_pct=fin_cfg["first_year_degradation_pct"], deg_ann_pct=fin_cfg["annual_degradation_pct"],
        yearly_deg_factors=sc_deg_factors, bess_soh_by_year=soh_map,
    )
    if plan is None:
        return empty
    collar_spec = None
    if ppa_cfg and ppa_cfg.get("mode") == "floor_collar" and collar_pairs is not None:
        life = fin_cfg["project_life_years"]
        deg1, deg_ann = fin_cfg["first_year_degradation_pct"] / 100.0, fin_cfg["annual_degradation_pct"] / 100.0
        deg_list = [0.0] + [
            (sc_deg_factors[yr] if sc_deg_factors is not None else ((1.0 - deg1) * ((1.0 - deg_ann) ** (yr - 1))))
            for yr in range(1, life + 1)
        ]
        collar_spec = {
            "ek": collar_pairs[0], "er": collar_pairs[1], "ppa_cfg": ppa_cfg,
            "term": int(ppa_cfg["term_years"]), "ppa_esc": float(ppa_cfg["escalation_pct"]) / 100.0,
            "deg_list": deg_list,
        }
    return {
        "extra_total": plan.pop("extra_total_by_year"),
        "extra_fixed": plan.pop("extra_fixed_rev_by_year"),
        "extra_energy": plan.pop("extra_energy_rev_by_year"),
        "covered_merch": plan.pop("covered_merch_rev_by_year"),
        "covered_strike": plan.pop("covered_strike_rev_by_year"),
        "collar_spec": collar_spec,
        "plan": plan,
    }


def scale_stacking_revenues(stack_bundle: dict[str, Any] | None, *, yield_scale: float, tariff_esc_pct: float = 0.0) -> list[float] | None:
    """Scale energy-linked stacked revenues (CfD/tail) by ``yield_scale`` while keeping fixed capacity/ancillary constant."""
    if not stack_bundle or stack_bundle.get("extra_total") is None:
        return None
    ef = stack_bundle["extra_fixed"]
    ee = stack_bundle["extra_energy"]
    cm = stack_bundle.get("covered_merch")
    cs = stack_bundle.get("covered_strike")
    tar_esc = tariff_esc_pct / 100.0
    out = [0.0] * len(ef)
    for yr in range(1, len(ef)):
        esc_m = (1.0 + tar_esc) ** (yr - 1)
        cfd_y = ((cs[yr] - cm[yr] * esc_m) * yield_scale) if (cm is not None and cs is not None) else 0.0
        out[yr] = ef[yr] + ee[yr] * yield_scale + cfd_y
    return out

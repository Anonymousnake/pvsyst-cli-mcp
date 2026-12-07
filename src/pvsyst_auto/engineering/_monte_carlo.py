"""Probabilistic Monte-Carlo & Tornado financial analysis powered by Rust rayon."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

_VALID_DISTRIBUTIONS = ("normal", "triangular")
_ALLOWED_MC_KEYS = frozenset({
    "enabled",
    "trials",
    "seed",
    "distribution",
    "yield_std_pct",
    "capex_std_pct",
    "tariff_std_pct",
    "opex_std_pct",
    "degradation_std_pp",
    "discount_rate_std_pp",
    "hurdle_irr_pct",
    "min_dscr_threshold",
})
MAX_AGGREGATE_MONTE_CARLO_TRIALS = 100_000


def _finite_float(val: Any, label: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"{label} must be a finite number")
    out = float(val)
    if minimum is not None and out < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return out


def _int_bounds(val: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
        raise ValueError(f"{label} must be an integer between {lo} and {hi}")
    return val


def validate_monte_carlo(raw: dict | None) -> dict | None:
    """Validate optional ``monte_carlo`` configuration dict for ``evaluate_economics``."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("monte_carlo must be an object")
    unknown = sorted(set(raw.keys()) - _ALLOWED_MC_KEYS)
    if unknown:
        raise ValueError(f"monte_carlo contains unsupported key(s): {', '.join(unknown)}")
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("monte_carlo.enabled must be a boolean")
    if not enabled:
        return None
    dist = str(raw.get("distribution", "normal"))
    if dist not in _VALID_DISTRIBUTIONS:
        raise ValueError(f"monte_carlo.distribution must be one of: {', '.join(_VALID_DISTRIBUTIONS)}")
    hurdle_raw = raw.get("hurdle_irr_pct")
    hurdle = _finite_float(hurdle_raw, "monte_carlo.hurdle_irr_pct", minimum=-50.0, maximum=100.0) if hurdle_raw is not None else None
    return {
        "enabled": True,
        "trials": _int_bounds(raw.get("trials", 2000), "monte_carlo.trials", 100, 50000),
        "seed": _int_bounds(raw.get("seed", 42), "monte_carlo.seed", 0, (1 << 31) - 1),
        "distribution": dist,
        "yield_std_pct": _finite_float(raw.get("yield_std_pct", 5.0), "monte_carlo.yield_std_pct", minimum=0.0, maximum=50.0),
        "capex_std_pct": _finite_float(raw.get("capex_std_pct", 8.0), "monte_carlo.capex_std_pct", minimum=0.0, maximum=50.0),
        "tariff_std_pct": _finite_float(raw.get("tariff_std_pct", 6.0), "monte_carlo.tariff_std_pct", minimum=0.0, maximum=50.0),
        "opex_std_pct": _finite_float(raw.get("opex_std_pct", 10.0), "monte_carlo.opex_std_pct", minimum=0.0, maximum=50.0),
        "degradation_std_pp": _finite_float(raw.get("degradation_std_pp", 0.15), "monte_carlo.degradation_std_pp", minimum=0.0, maximum=5.0),
        "discount_rate_std_pp": _finite_float(raw.get("discount_rate_std_pp", 0.5), "monte_carlo.discount_rate_std_pp", minimum=0.0, maximum=10.0),
        "hurdle_irr_pct": hurdle,
        "min_dscr_threshold": _finite_float(raw.get("min_dscr_threshold", 1.2), "monte_carlo.min_dscr_threshold", minimum=0.5, maximum=5.0),
    }


def _format_metric_summary(tup: tuple[int, float, float, float, float, float, float, float, float, float], decimals: int) -> dict[str, Any]:
    n, mean, std, p05, p10, p25, p50, p75, p90, p95 = tup
    if n == 0:
        return {"valid_trials": 0, "mean": None, "std": None, "p05": None, "p10": None, "p25": None, "p50": None, "p75": None, "p90": None, "p95": None}
    return {
        "valid_trials": int(n),
        "mean": round(mean, decimals),
        "std": round(std, decimals),
        "p05": round(p05, decimals),
        "p10": round(p10, decimals),
        "p25": round(p25, decimals),
        "p50": round(p50, decimals),
        "p75": round(p75, decimals),
        "p90": round(p90, decimals),
        "p95": round(p95, decimals),
    }


def compute_monte_carlo(
    *,
    mc_cfg: dict,
    year1_energy_kwh: float,
    year1_energy_benefit: float,
    year1_demand_savings: float,
    capex_total: float,
    base_fixed_opex: float,
    base_opex_pct_capex: float = 0.0,
    replacement_events: list[dict],
    financial: dict,
    dc_kw: float | None = None,
    yearly_deg_factors: dict[int, float] | None = None,
    extra_fixed_rev_by_year: list[float] | None = None,
    extra_energy_rev_by_year: list[float] | None = None,
    covered_merch_rev_by_year: list[float] | None = None,
    covered_strike_rev_by_year: list[float] | None = None,
) -> dict[str, Any]:
    """Run Monte-Carlo & Tornado financial risk simulation via Rust rayon."""
    life = financial["project_life_years"]
    rep_by_year = [0.0] * (life + 1)
    for ev in replacement_events:
        yr = ev["year"]
        if 1 <= yr <= life:
            rep_by_year[yr] += float(ev["cost"])
    ydf_list = ([1.0] + [float(yearly_deg_factors[y]) for y in range(1, life + 1)]) if yearly_deg_factors is not None else None
    dc_kw_val = float(dc_kw) if dc_kw is not None else 0.0

    # Validate opex_tiers dc_kw prerequisite once upfront before launching parallel trials.
    opex_tiers = financial.get("opex_tiers") or []
    tiers_rs: list[tuple[int, int, bool, float, float, float, float, bool]] = []
    for tier in opex_tiers:
        has_override = any(tier[k] is not None for k in ("annual_opex", "opex_per_kw_year", "opex_pct_capex"))
        per_kw = float(tier["opex_per_kw_year"] or 0.0)
        if has_override and per_kw > 0.0 and dc_kw is None:
            raise ValueError(
                f"installed_dc_kw is required when financial.opex_tiers ({tier['label']}) sets opex_per_kw_year > 0"
            )
        tiers_rs.append((
            int(tier["start_year"]),
            int(tier["end_year"]),
            bool(has_override),
            float(tier["annual_opex"] or 0.0),
            per_kw,
            float(tier["opex_pct_capex"] or 0.0),
            float(tier["extra_annual_opex"] or 0.0),
            bool(tier["escalate"]),
        ))

    vat_cfg, cit_cfg, fin_loan = financial.get("vat"), financial.get("cit"), financial.get("financing")
    has_vat = vat_cfg is not None
    has_cit = cit_cfg is not None
    has_financing = fin_loan is not None

    rust_mod = require_rust_core()
    raw = rust_mod.run_monte_carlo_economics_rs(
        mc_cfg["trials"],
        mc_cfg["seed"],
        mc_cfg["distribution"] == "triangular",
        mc_cfg["yield_std_pct"],
        mc_cfg["capex_std_pct"],
        mc_cfg["tariff_std_pct"],
        mc_cfg["opex_std_pct"],
        mc_cfg["degradation_std_pp"],
        mc_cfg["discount_rate_std_pp"],
        mc_cfg["hurdle_irr_pct"],
        mc_cfg["min_dscr_threshold"],
        life,
        float(financial["discount_rate_pct"]),
        float(financial["first_year_degradation_pct"]),
        float(financial["annual_degradation_pct"]),
        float(financial["opex_escalation_pct"]),
        float(financial["tariff_escalation_pct"]),
        float(financial["salvage_value_pct"]),
        float(financial.get("upfront_opex") or 0.0),
        float(year1_energy_kwh),
        float(year1_energy_benefit),
        float(year1_demand_savings),
        float(capex_total),
        float(base_fixed_opex),
        float(base_opex_pct_capex),
        dc_kw_val,
        rep_by_year,
        ydf_list,
        tiers_rs,
        has_vat,
        float(vat_cfg["rate_pct"]) if has_vat else 0.0,
        bool(vat_cfg["tariff_includes_vat"]) if has_vat else True,
        float(vat_cfg["input_vat_credit"]) if (has_vat and vat_cfg["input_vat_credit"] is not None) else None,
        float(vat_cfg["deductible_capex_share"]) if (has_vat and vat_cfg["deductible_capex_share"] is not None) else None,
        float(vat_cfg["surtax_pct"]) if has_vat else 0.0,
        float(vat_cfg["opex_input_vat_pct"]) if has_vat else 0.0,
        has_cit,
        float(cit_cfg["rate_pct"]) if has_cit else 0.0,
        int(cit_cfg["exempt_years"]) if has_cit else 0,
        int(cit_cfg["half_rate_years"]) if has_cit else 0,
        int(cit_cfg["depreciation_years"]) if has_cit else life,
        float(cit_cfg["residual_value_pct"]) if has_cit else 0.0,
        int(cit_cfg["loss_carryforward_years"]) if has_cit else 0,
        has_financing,
        float(fin_loan["equity_ratio_pct"]) if has_financing else 100.0,
        int(fin_loan["loan_tenor_years"]) if has_financing else 0,
        int(fin_loan["loan_grace_years"]) if has_financing else 0,
        float(fin_loan["loan_interest_rate_pct"]) if has_financing else 0.0,
        bool(has_financing and fin_loan["repayment_method"] == "equal_payment"),
        float(fin_loan["equity_discount_rate_pct"]) if (has_financing and fin_loan["equity_discount_rate_pct"] is not None) else None,
        extra_fixed_rev_by_year,
        extra_energy_rev_by_year,
        covered_merch_rev_by_year,
        covered_strike_rev_by_year,
    )
    backend = "rust_rayon"

    metrics_out: dict[str, Any] = {
        "npv": _format_metric_summary(raw["npv"], 2),
        "irr_pct": _format_metric_summary(raw["irr_pct"], 3),
        "lcoe": _format_metric_summary(raw["lcoe"], 5),
        "simple_payback_years": _format_metric_summary(raw["simple_payback_years"], 2),
        "discounted_payback_years": _format_metric_summary(raw["discounted_payback_years"], 2),
    }
    if has_financing:
        metrics_out["equity_irr_pct"] = _format_metric_summary(raw["equity_irr_pct"], 3)
        metrics_out["min_dscr"] = _format_metric_summary(raw["min_dscr"], 3)

    probs: dict[str, Any] = {
        "npv_positive_pct": round(float(raw["npv_positive_pct"]), 2),
        "irr_above_discount_rate_pct": round(float(raw["irr_above_discount_rate_pct"]), 2),
    }
    if raw.get("irr_above_hurdle_pct") is not None:
        probs["irr_above_hurdle_pct"] = round(float(raw["irr_above_hurdle_pct"]), 2)
    if raw.get("min_dscr_above_threshold_pct") is not None:
        probs["min_dscr_above_threshold_pct"] = round(float(raw["min_dscr_above_threshold_pct"]), 2)

    tornado_out = [
        {
            "factor": factor,
            "rank_correlation": round(float(rho), 4),
            "rank_importance_pct": round(float(share), 2),
            "low_decile_mean_npv": round(float(low_m), 2) if math.isfinite(low_m) else None,
            "high_decile_mean_npv": round(float(high_m), 2) if math.isfinite(high_m) else None,
        }
        for factor, rho, share, low_m, high_m in raw["tornado_npv"]
    ]

    return {
        "backend": backend,
        "trials": mc_cfg["trials"],
        "seed": mc_cfg["seed"],
        "distribution": mc_cfg["distribution"],
        "inputs": {
            "yield_std_pct": mc_cfg["yield_std_pct"],
            "capex_std_pct": mc_cfg["capex_std_pct"],
            "tariff_std_pct": mc_cfg["tariff_std_pct"],
            "opex_std_pct": mc_cfg["opex_std_pct"],
            "degradation_std_pp": mc_cfg["degradation_std_pp"],
            "discount_rate_std_pp": mc_cfg["discount_rate_std_pp"],
            "hurdle_irr_pct": mc_cfg["hurdle_irr_pct"],
            "min_dscr_threshold": mc_cfg["min_dscr_threshold"],
        },
        "metrics": metrics_out,
        "probabilities": probs,
        "tornado_npv": tornado_out,
    }

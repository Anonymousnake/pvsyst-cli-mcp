"""Helpers for multi-root IRR solving and interval-vs-annual economics scoping."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.validation import finite_number as _finite

def _int_range_h(val: Any, label: str, lo: int, hi: int) -> int:
    if type(val) is not int or not lo <= val <= hi:
        raise ValueError(f"{label} must be an integer in {lo}..{hi}")
    return val


def _strict_bool_h(raw: dict, key: str, label: str, default: bool) -> bool:
    val = raw.get(key, default)
    if type(val) is not bool:
        raise ValueError(f"{label} must be a strict boolean")
    return val


def _opt_fin_h(raw: dict, key: str, label: str, **kw) -> float | None:
    return _finite(raw[key], label, **kw) if raw.get(key) is not None else None


def validate_vat_config(raw_vat: dict | None) -> dict | None:
    if raw_vat is None:
        return None
    if not isinstance(raw_vat, dict):
        raise ValueError("financial.vat must be an object")
    rate_pct = _finite(raw_vat.get("rate_pct", 0.0), "financial.vat.rate_pct", minimum=0.0, maximum=50.0)
    includes_vat = _strict_bool_h(raw_vat, "tariff_includes_vat", "financial.vat.tariff_includes_vat", True)
    input_credit = _opt_fin_h(raw_vat, "input_vat_credit", "financial.vat.input_vat_credit", minimum=0.0)
    ded_share = _opt_fin_h(raw_vat, "deductible_capex_share", "financial.vat.deductible_capex_share", minimum=0.0, maximum=1.0)
    if input_credit is not None and ded_share is not None:
        raise ValueError("financial.vat: specify either input_vat_credit or deductible_capex_share, not both")
    return {
        "rate_pct": rate_pct,
        "tariff_includes_vat": includes_vat,
        "input_vat_credit": input_credit,
        "deductible_capex_share": ded_share,
        "surtax_pct": _finite(raw_vat.get("surtax_pct", 0.0), "financial.vat.surtax_pct", minimum=0.0, maximum=50.0),
        "opex_input_vat_pct": _finite(raw_vat.get("opex_input_vat_pct", 0.0), "financial.vat.opex_input_vat_pct", minimum=0.0, maximum=50.0),
    }


def validate_cit_config(raw_cit: dict | None, life: int) -> dict | None:
    if raw_cit is None:
        return None
    if not isinstance(raw_cit, dict):
        raise ValueError("financial.cit must be an object")
    dep_raw = raw_cit.get("depreciation_years")
    dep_years = life if dep_raw is None else _int_range_h(dep_raw, "financial.cit.depreciation_years", 1, 50)
    return {
        "rate_pct": _finite(raw_cit.get("rate_pct", 0.0), "financial.cit.rate_pct", minimum=0.0, maximum=60.0),
        "exempt_years": _int_range_h(raw_cit.get("exempt_years", 0), "financial.cit.exempt_years", 0, 30),
        "half_rate_years": _int_range_h(raw_cit.get("half_rate_years", 0), "financial.cit.half_rate_years", 0, 30),
        "depreciation_years": dep_years,
        "residual_value_pct": _finite(raw_cit.get("residual_value_pct", 0.0), "financial.cit.residual_value_pct", minimum=0.0, maximum=50.0),
        "loss_carryforward_years": _int_range_h(raw_cit.get("loss_carryforward_years", 5), "financial.cit.loss_carryforward_years", 0, 50),
    }


def validate_financing_config(raw_fin: dict | None) -> dict | None:
    if raw_fin is None:
        return None
    if not isinstance(raw_fin, dict):
        raise ValueError("financial.financing must be an object")
    tenor = _int_range_h(raw_fin.get("loan_tenor_years", 15), "financial.financing.loan_tenor_years", 1, 50)
    grace = _int_range_h(raw_fin.get("loan_grace_years", 0), "financial.financing.loan_grace_years", 0, 10)
    if grace >= tenor:
        raise ValueError("financial.financing.loan_grace_years must be strictly less than loan_tenor_years")
    method = raw_fin.get("repayment_method", "equal_principal")
    if method not in ("equal_principal", "equal_payment"):
        raise ValueError("financial.financing.repayment_method must be 'equal_principal' or 'equal_payment'")
    return {
        "equity_ratio_pct": _finite(raw_fin.get("equity_ratio_pct", 100.0), "financial.financing.equity_ratio_pct", minimum=1.0, maximum=100.0),
        "loan_tenor_years": tenor,
        "loan_grace_years": grace,
        "loan_interest_rate_pct": _finite(raw_fin.get("loan_interest_rate_pct", 0.0), "financial.financing.loan_interest_rate_pct", minimum=0.0, maximum=30.0),
        "repayment_method": method,
        "equity_discount_rate_pct": _opt_fin_h(raw_fin, "equity_discount_rate_pct", "financial.financing.equity_discount_rate_pct", minimum=0.0, maximum=50.0),
    }


FULL_YEAR_MIN_HOURS: float = 8736.0  # 364 full days (matches verification_gate.py)

# Dense sorted grid spanning (-100%, +1000%] to catch multiple real IRR roots
# (e.g., non-conventional cashflows such as [-100, 230, -132] with roots 10% and 20%).
_IRR_GRID: tuple[float, ...] = tuple(
    sorted(
        {
            *[round(-0.99 + 0.01 * i, 6) for i in range(50)],   # -0.99 .. -0.50 (step 0.01)
            *[round(-0.50 + 0.005 * i, 6) for i in range(201)], # -0.50 .. +0.50 (step 0.005)
            *[round(0.50 + 0.02 * i, 6) for i in range(76)],    # +0.50 .. +2.00 (step 0.02)
            *[round(2.0 + 0.1 * i, 6) for i in range(81)],      # +2.00 .. +10.00 (step 0.1)
        }
    )
)


def compute_irr_roots(cashflows: list[float]) -> list[float]:
    """Find all distinct real IRR roots in (-0.99, 10.0] for ``cashflows``."""
    if not cashflows or len(cashflows) < 2:
        return []
    if not (any(c < 0 for c in cashflows) and any(c > 0 for c in cashflows)):
        return []

    max_abs = max(abs(c) for c in cashflows)
    if max_abs <= 0.0 or not math.isfinite(max_abs):
        return []
    # Scale cashflows to unit magnitude so root tolerance is scale-invariant.
    scaled = [c / max_abs for c in cashflows]
    zero_tol = 1e-11

    def _npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return math.nan
        total = 0.0
        for t, cf in enumerate(scaled):
            total += cf / (base ** t)
        return total

    def _npv_and_deriv(rate: float) -> tuple[float, float]:
        base = 1.0 + rate
        if base <= 0.0:
            return math.nan, math.nan
        inv = 1.0 / base
        pow_inv = 1.0
        total = 0.0
        deriv = 0.0
        for t, cf in enumerate(scaled):
            total += cf * pow_inv
            if t > 0:
                deriv -= t * cf * pow_inv * inv
            pow_inv *= inv
        return total, deriv

    def _bisect_root(lo: float, hi: float, f_lo: float) -> float:
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            f_mid = _npv(mid)
            if not math.isfinite(f_mid) or abs(f_mid) <= zero_tol or abs(hi - lo) < 1e-11:
                return mid
            if (f_lo > 0.0 and f_mid > 0.0) or (f_lo < 0.0 and f_mid < 0.0):
                lo, f_lo = mid, f_mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    # With one initial outflow followed only by inflows (or the reverse),
    # NPV is monotone. Find the same adjacent grid points as the full scan
    # so the existing bisection and rounding stay identical. Unusual flows
    # and grid hits within tolerance still use the multi-root search below.
    if scaled[0] and all(math.isfinite(c) for c in scaled) and (
        (scaled[0] < 0 and all(c >= 0 for c in scaled[1:]))
        or (scaled[0] > 0 and all(c <= 0 for c in scaled[1:]))
    ):
        lo, hi = 0, len(_IRR_GRID) - 1
        rising = scaled[0] > 0
        while hi - lo > 1:
            mid = (lo + hi) // 2
            value, _ = _npv_and_deriv(_IRR_GRID[mid])
            if not math.isfinite(value) or abs(value) <= zero_tol:
                break
            if (value < 0) == rising:
                lo = mid
            else:
                hi = mid
        else:
            left, _ = _npv_and_deriv(_IRR_GRID[lo])
            right, _ = _npv_and_deriv(_IRR_GRID[hi])
            if all(math.isfinite(v) and abs(v) > zero_tol for v in (left, right)):
                if (left < 0) == (right < 0):
                    return []
                return [_bisect_root(_IRR_GRID[lo], _IRR_GRID[hi], left)]

    roots: list[float] = []

    def _record(r: float) -> None:
        if not math.isfinite(r):
            return
        for prev in roots:
            if abs(prev - r) < 1e-4:
                return
        roots.append(r)

    prev_r = _IRR_GRID[0]
    prev_v, prev_d = _npv_and_deriv(prev_r)
    if math.isfinite(prev_v) and abs(prev_v) <= zero_tol:
        _record(prev_r)

    for r in _IRR_GRID[1:]:
        v, d = _npv_and_deriv(r)
        if not math.isfinite(v):
            prev_r, prev_v, prev_d = r, v, d
            continue
        if abs(v) <= zero_tol:
            _record(r)
        elif math.isfinite(prev_v) and abs(prev_v) > zero_tol and ((prev_v > 0.0 and v < 0.0) or (prev_v < 0.0 and v > 0.0)):
            _record(_bisect_root(prev_r, r, prev_v))
        if (
            math.isfinite(prev_v)
            and math.isfinite(prev_d)
            and math.isfinite(d)
            and ((prev_d > 0.0 and d < 0.0) or (prev_d < 0.0 and d > 0.0))
        ):
            # Rolle's theorem: derivative sign change inside [prev_r, r] may hide close roots
            # (including when an endpoint is itself a root).
            d_lo, d_hi, fd_lo = prev_r, r, prev_d
            for _ in range(80):
                mid = 0.5 * (d_lo + d_hi)
                _, fd_mid = _npv_and_deriv(mid)
                if not math.isfinite(fd_mid) or abs(fd_mid) <= 1e-13 or abs(d_hi - d_lo) < 1e-11:
                    d_lo = d_hi = mid
                    break
                if (fd_lo > 0.0 and fd_mid > 0.0) or (fd_lo < 0.0 and fd_mid < 0.0):
                    d_lo, fd_lo = mid, fd_mid
                else:
                    d_hi = mid
            r_ext = 0.5 * (d_lo + d_hi)
            v_ext = _npv(r_ext)
            if math.isfinite(v_ext):
                if abs(v_ext) <= zero_tol:
                    _record(r_ext)
                else:
                    if abs(prev_v) > zero_tol and ((prev_v > 0.0 and v_ext < 0.0) or (prev_v < 0.0 and v_ext > 0.0)):
                        _record(_bisect_root(prev_r, r_ext, prev_v))
                    if abs(v) > zero_tol and ((v_ext > 0.0 and v < 0.0) or (v_ext < 0.0 and v > 0.0)):
                        _record(_bisect_root(r_ext, r, v_ext))
        prev_r, prev_v, prev_d = r, v, d

    roots.sort()
    return roots


def resolve_irr(cashflows: list[float]) -> tuple[float | None, list[float], bool]:
    """Return ``(unique_irr, all_roots, has_multiple_roots)``.

    When multiple real roots exist (non-conventional cashflow sign changes),
    ``unique_irr`` is ``None`` so downstream ranking never selects an arbitrary root.
    """
    roots = compute_irr_roots(cashflows)
    if len(roots) == 1:
        return roots[0], roots, False
    if len(roots) > 1:
        return None, roots, True
    return None, [], False


def format_multi_root_warning(label: str, roots: list[float], discount_rate_pct: float) -> str:
    roots_str = ", ".join(f"{r * 100.0:.2f}%" for r in roots)
    return (
        f"Multiple {label} roots detected ({roots_str}) due to non-conventional cashflow sign changes; "
        f"single {label} value was withheld to prevent misleading ranking—evaluate using NPV at the "
        f"{discount_rate_pct:g}% discount rate."
    )


def build_withheld_financials(
    *,
    currency: str,
    capex_total: float,
    base_annual_opex: float,
    year1_energy_benefit: float,
    year1_demand_savings: float,
    first_year_degradation_pct: float,
    reason: str,
    include_cashflow_schedule: bool,
) -> dict[str, Any]:
    """Build a financials block for partial-period or incomplete-data CSVs.

    Preserves interval settlement figures (year1_energy_benefit / year1_demand_savings /
    year1_gross_benefit) while withholding multi-year NPV, IRR, LCOE, payback, and
    lifetime cashflow schedules so short or incomplete intervals cannot be misread as
    annual investment projections.
    """
    deg1 = first_year_degradation_pct / 100.0
    y1_e_deg = year1_energy_benefit * (1.0 - deg1)
    y1_gross_deg = y1_e_deg + year1_demand_savings
    out: dict[str, Any] = {
        "currency": currency,
        "capex_total": round(capex_total, 2),
        "base_annual_opex": round(base_annual_opex, 4),
        "year1_opex": None,
        "year1_energy_benefit": round(y1_e_deg, 2),
        "year1_demand_savings": round(year1_demand_savings, 2),
        "year1_gross_benefit": round(y1_gross_deg, 2),
        "year1_net_benefit": None,
        "lifetime_energy_kwh": None,
        "lifetime_gross_benefit": None,
        "lifetime_opex": None,
        "lcoe": None,
        "npv": None,
        "irr_pct": None,
        "simple_payback_years": None,
        "discounted_payback_years": None,
        "annual_projection_withheld": True,
        "annual_projection_withheld_reason": reason,
    }
    if include_cashflow_schedule:
        out["cashflow_schedule"] = []
    return out


def summarize_economics_status(results: list[dict[str, Any]]) -> tuple[str, str]:
    """Derive top-level ``(status, evaluation_scope)`` across all evaluated scenarios."""
    scopes = [str(item.get("evaluation_scope") or "annual_projection") for item in results]
    if all(s == "annual_projection" for s in scopes):
        return "ok", "annual_projection"
    if all(s == "incomplete_data_settlement_only" for s in scopes):
        return "incomplete_data", "incomplete_data_settlement_only"
    if all(s == "interval_settlement_only" for s in scopes):
        return "partial_period_settlement", "interval_settlement_only"
    if any(s == "annual_projection" for s in scopes):
        return "partial_ok", "mixed"
    # Mix of partial_period and incomplete_data with zero annual_projection scenarios
    if any(s == "incomplete_data_settlement_only" for s in scopes):
        return "incomplete_data", "mixed"
    return "partial_period_settlement", "interval_settlement_only"


def apply_loss_carryforward(ebt: float, year: int, carry_years: int, losses: list[list[float]]) -> float:
    """Apply FIFO operating tax-loss carryforward and return taxable income (>= 0)."""
    if carry_years <= 0:
        losses.clear()
        return max(0.0, ebt)
    while losses and (year - int(losses[0][0])) > carry_years:
        losses.pop(0)
    if ebt < 0.0:
        losses.append([float(year), -ebt])
        return 0.0
    remaining = ebt
    while remaining > 0.0 and losses:
        used = min(losses[0][1], remaining)
        remaining -= used
        losses[0][1] -= used
        if losses[0][1] <= 1e-9:
            losses.pop(0)
    return max(0.0, remaining)


def resolve_year_opex(
    year: int,
    *,
    base_annual_opex: float,
    opex_esc: float,
    opex_tiers: list[dict],
    capex_total: float,
    dc_kw: float | None,
) -> float:
    """Resolve annual OPEX for a given operating year (1..life) with optional staged tiers."""
    esc_factor = (1.0 + opex_esc) ** (year - 1)
    base_override: float | None = None
    extra_sum = 0.0
    for tier in opex_tiers:
        if not (tier["start_year"] <= year <= tier["end_year"]):
            continue
        tier_esc = esc_factor if tier["escalate"] else 1.0
        if any(tier[k] is not None for k in ("annual_opex", "opex_per_kw_year", "opex_pct_capex")):
            amt = float(tier["annual_opex"] or 0.0)
            if tier["opex_per_kw_year"] is not None and tier["opex_per_kw_year"] > 0:
                if dc_kw is None:
                    raise ValueError(
                        f"installed_dc_kw is required when financial.opex_tiers ({tier['label']}) sets opex_per_kw_year > 0"
                    )
                amt += dc_kw * tier["opex_per_kw_year"]
            if tier["opex_pct_capex"] is not None and tier["opex_pct_capex"] > 0:
                amt += capex_total * (tier["opex_pct_capex"] / 100.0)
            base_override = amt * tier_esc
        if tier["extra_annual_opex"] is not None:
            extra_sum += tier["extra_annual_opex"] * tier_esc
    return (base_override if base_override is not None else base_annual_opex * esc_factor) + extra_sum


def compute_sensitivity(
    *,
    sens_cfg: dict,
    base_metrics: dict,
    year1_energy_kwh: float,
    year1_energy_benefit: float,
    year1_demand_savings: float,
    capex_total: float,
    base_annual_opex: float,
    replacement_events: list[dict],
    financial: dict,
    dc_kw: float | None = None,
    yearly_deg_factors: dict[int, float] | None = None,
    stack_bundle: dict[str, Any] | None = None,
    compute_cashflow_fn: Any,
) -> dict:
    """Deterministic +/- variation_pct one-at-a-time sensitivity sweep sorted for tornado plotting."""
    var_pct = sens_cfg["variation_pct"]
    frac = var_pct / 100.0
    life = financial["project_life_years"]
    tar_esc = financial["tariff_escalation_pct"] / 100.0

    def _stacked_for(y_scale: float, t_scale: float) -> list[float] | None:
        if not stack_bundle or stack_bundle.get("extra_total") is None:
            return None
        ef = stack_bundle["extra_fixed"]
        ee = stack_bundle["extra_energy"]
        cm = stack_bundle.get("covered_merch")
        cs = stack_bundle.get("covered_strike")
        cspec = stack_bundle.get("collar_spec")
        out = [0.0] * (life + 1)
        if cspec is not None and abs(t_scale - 1.0) > 1e-12:
            from pvsyst_auto.engineering._revenue_stacking import _compute_collar_delta_escalated
            ek_s, er_s, pcfg = cspec["ek"], cspec["er"], cspec["ppa_cfg"]
            p_term, p_esc, deg_list = cspec["term"], cspec["ppa_esc"], cspec["deg_list"]
            for yr in range(1, life + 1):
                if yr <= p_term:
                    esc_m = ((1.0 + tar_esc) ** (yr - 1)) * t_scale
                    esc_p = (1.0 + p_esc) ** (yr - 1)
                    col_y = _compute_collar_delta_escalated(ek_s, er_s, pcfg, esc_m=esc_m, esc_p=esc_p) * deg_list[yr]
                    out[yr] = ef[yr] + col_y * y_scale
                else:
                    out[yr] = ef[yr] + ee[yr] * y_scale
            return out
        for yr in range(1, life + 1):
            esc_m = (1.0 + tar_esc) ** (yr - 1)
            cfd_y = ((cs[yr] - cm[yr] * t_scale * esc_m) * y_scale) if (cm is not None and cs is not None) else 0.0
            out[yr] = ef[yr] + ee[yr] * y_scale + cfd_y
        return out

    def _run_case(factor: str, sign: float) -> dict:
        scale = 1.0 + sign * frac
        e_kwh, e_ben, d_sav, capex, fin, scen_deg = (
            year1_energy_kwh, year1_energy_benefit, year1_demand_savings, capex_total, financial, yearly_deg_factors,
        )
        y_sc, t_sc = 1.0, 1.0
        if factor == "tariff":
            e_ben, d_sav, t_sc = year1_energy_benefit * scale, year1_demand_savings * scale, scale
        elif factor == "capex":
            capex = capex_total * scale
        elif factor == "yield":
            e_kwh, e_ben, y_sc = year1_energy_kwh * scale, year1_energy_benefit * scale, scale
        elif factor == "degradation":
            if yearly_deg_factors is not None:
                scen_deg = {y: max(0.0, 1.0 - (1.0 - f) * scale) for y, f in yearly_deg_factors.items()}
            else:
                fin = dict(financial)
                fin["first_year_degradation_pct"] = max(0.0, min(25.0, financial["first_year_degradation_pct"] * scale))
                fin["annual_degradation_pct"] = max(0.0, min(10.0, financial["annual_degradation_pct"] * scale))
        m = compute_cashflow_fn(
            year1_energy_kwh=e_kwh, year1_gross_benefit=e_ben + d_sav, year1_demand_savings=d_sav,
            capex_total=capex, base_annual_opex=base_annual_opex, replacement_events=replacement_events,
            financial=fin, dc_kw=dc_kw, yearly_deg_factors=scen_deg,
            extra_annual_revenues=_stacked_for(y_sc, t_sc),
        )
        return {k: m[k] for k in ("npv", "irr_pct", "lcoe", "simple_payback_years")}

    rows: list[dict] = []
    for factor in sens_cfg["factors"]:
        low, high = _run_case(factor, -1.0), _run_case(factor, +1.0)
        irr_swing = (
            round(abs(high["irr_pct"] - low["irr_pct"]), 3)
            if (low["irr_pct"] is not None and high["irr_pct"] is not None)
            else None
        )
        rows.append({
            "factor": factor, "low_label": f"-{var_pct:g}%", "high_label": f"+{var_pct:g}%",
            "low": low, "high": high, "npv_swing": round(abs(high["npv"] - low["npv"]), 2),
            "irr_swing_pct": irr_swing,
        })
    rows.sort(key=lambda item: -item["npv_swing"])
    return {
        "variation_pct": var_pct,
        "base": {k: base_metrics[k] for k in ("npv", "irr_pct", "lcoe", "simple_payback_years")},
        "factors": rows,
    }

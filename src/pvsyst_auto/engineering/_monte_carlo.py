"""Probabilistic Monte-Carlo & Tornado financial analysis with Rust rayon + pure-Python parity."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering._economics_helpers import (
    apply_loss_carryforward,
    resolve_irr,
    resolve_year_opex,
)

_MASK64 = 0xFFFFFFFFFFFFFFFF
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


def _splitmix64(state: int) -> tuple[int, int]:
    state = (state + 0x9E3779B97F4A7C15) & _MASK64
    z = state
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    z = (z ^ (z >> 31)) & _MASK64
    return state, z


def _uniform_open01(state: int) -> tuple[int, float]:
    state, z = _splitmix64(state)
    return state, ((z >> 11) + 0.5) * (1.0 / 9007199254740992.0)


def _normal_pair(state: int) -> tuple[int, float, float]:
    state, u1 = _uniform_open01(state)
    state, u2 = _uniform_open01(state)
    r = math.sqrt(-2.0 * math.log(u1))
    theta = math.tau * u2
    return state, r * math.cos(theta), r * math.sin(theta)


def _triangular_zero_mean(state: int, std: float) -> tuple[int, float]:
    if std <= 0.0:
        return state, 0.0
    state, u = _uniform_open01(state)
    a = std * math.sqrt(6.0)
    if u < 0.5:
        return state, a * (math.sqrt(2.0 * u) - 1.0)
    return state, a * (1.0 - math.sqrt(2.0 * (1.0 - u)))


def _percentile_sorted(vals: list[float], q: float) -> float:
    n = len(vals)
    if n == 0:
        return math.nan
    if n == 1:
        return vals[0]
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    frac = pos - lo
    return vals[lo] * (1.0 - frac) + vals[hi] * frac


def _summarize_metric_py(values: list[float]) -> tuple[int, float, float, float, float, float, float, float, float, float]:
    valid = sorted(v for v in values if math.isfinite(v))
    n = len(valid)
    if n == 0:
        return (0, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan)
    mean = sum(valid) / n
    var = sum((v - mean) ** 2 for v in valid) / n
    return (
        n,
        mean,
        math.sqrt(var),
        _percentile_sorted(valid, 0.05),
        _percentile_sorted(valid, 0.10),
        _percentile_sorted(valid, 0.25),
        _percentile_sorted(valid, 0.50),
        _percentile_sorted(valid, 0.75),
        _percentile_sorted(valid, 0.90),
        _percentile_sorted(valid, 0.95),
    )


def _average_ranks_py(vals: list[float]) -> list[float]:
    n = len(vals)
    order = sorted(range(n), key=lambda idx: vals[idx])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and vals[order[j]] == vals[order[i]]:
            j += 1
        avg_rank = 0.5 * (i + j - 1) + 1.0
        for idx in order[i:j]:
            ranks[idx] = avg_rank
        i = j
    return ranks


def _spearman_and_decile_py(factor_vals: list[float], npv_vals: list[float], npv_ranks: list[float]) -> tuple[float, float, float]:
    n = len(factor_vals)
    if n < 2:
        return 0.0, math.nan, math.nan
    if abs(max(factor_vals) - min(factor_vals)) <= 1e-15:
        mean_npv = sum(npv_vals) / n
        return 0.0, mean_npv, mean_npv
    f_ranks = _average_ranks_py(factor_vals)
    mean_r = 0.5 * (n + 1)
    num = sum((f_ranks[i] - mean_r) * (npv_ranks[i] - mean_r) for i in range(n))
    den_f = sum((f_ranks[i] - mean_r) ** 2 for i in range(n))
    den_y = sum((npv_ranks[i] - mean_r) ** 2 for i in range(n))
    rho = max(-1.0, min(1.0, num / math.sqrt(den_f * den_y))) if (den_f > 0.0 and den_y > 0.0) else 0.0
    order = sorted(range(n), key=lambda idx: factor_vals[idx])
    decile = max(1, n // 10)
    low_mean = sum(npv_vals[idx] for idx in order[:decile]) / decile
    high_mean = sum(npv_vals[idx] for idx in order[n - decile:]) / decile
    return rho, low_mean, high_mean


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


def _run_monte_carlo_python(
    *,
    mc_cfg: dict,
    year1_energy_kwh: float,
    year1_energy_benefit: float,
    year1_demand_savings: float,
    capex_total: float,
    base_fixed_opex: float,
    base_opex_pct_capex: float,
    replacement_by_year: list[float],
    financial: dict,
    dc_kw: float,
    yearly_deg_factors: list[float] | None,
    extra_fixed_rev_by_year: list[float] | None = None,
    extra_energy_rev_by_year: list[float] | None = None,
    covered_merch_rev_by_year: list[float] | None = None,
    covered_strike_rev_by_year: list[float] | None = None,
) -> dict[str, Any]:
    trials = mc_cfg["trials"]
    seed = mc_cfg["seed"]
    use_tri = mc_cfg["distribution"] == "triangular"
    y_std = mc_cfg["yield_std_pct"] / 100.0
    c_std = mc_cfg["capex_std_pct"] / 100.0
    t_std = mc_cfg["tariff_std_pct"] / 100.0
    o_std = mc_cfg["opex_std_pct"] / 100.0
    d_std = mc_cfg["degradation_std_pp"] / 100.0
    r_std = mc_cfg["discount_rate_std_pp"] / 100.0
    hurdle = mc_cfg["hurdle_irr_pct"]
    dscr_thr = mc_cfg["min_dscr_threshold"]

    life = financial["project_life_years"]
    disc_base_pct = financial["discount_rate_pct"]
    deg1 = financial["first_year_degradation_pct"] / 100.0
    deg_ann_base = financial["annual_degradation_pct"] / 100.0
    opex_esc = financial["opex_escalation_pct"] / 100.0
    tariff_esc = financial["tariff_escalation_pct"] / 100.0
    salvage_r = financial["salvage_value_pct"] / 100.0
    upfront_opex = float(financial.get("upfront_opex") or 0.0)
    opex_tiers = financial.get("opex_tiers") or []
    vat_cfg, cit_cfg, fin_loan = financial.get("vat"), financial.get("cit"), financial.get("financing")
    has_vat = vat_cfg is not None
    vat_r = (vat_cfg["rate_pct"] / 100.0) if has_vat else 0.0
    vat_surtax_r = (vat_cfg["surtax_pct"] / 100.0) if has_vat else 0.0
    opex_vat_r = (vat_cfg["opex_input_vat_pct"] / 100.0) if has_vat else 0.0
    has_cit = cit_cfg is not None
    cit_r = (cit_cfg["rate_pct"] / 100.0) if has_cit else 0.0
    cit_exempt = cit_cfg["exempt_years"] if has_cit else 0
    cit_half = cit_cfg["half_rate_years"] if has_cit else 0
    dep_years = cit_cfg["depreciation_years"] if has_cit else life
    residual_pct = (cit_cfg["residual_value_pct"] / 100.0) if has_cit else 0.0
    carry_years = cit_cfg["loss_carryforward_years"] if has_cit else 0
    has_financing = fin_loan is not None
    eq_ratio = (fin_loan["equity_ratio_pct"] / 100.0) if has_financing else 1.0
    loan_tenor = fin_loan["loan_tenor_years"] if has_financing else 0
    loan_grace = fin_loan["loan_grace_years"] if has_financing else 0
    loan_r = (fin_loan["loan_interest_rate_pct"] / 100.0) if has_financing else 0.0
    repay_years = max(1, loan_tenor - loan_grace)
    equal_payment = bool(has_financing and fin_loan["repayment_method"] == "equal_payment")

    npvs: list[float] = []
    irrs: list[float] = []
    lcoes: list[float] = []
    spbs: list[float] = []
    dpbs: list[float] = []
    eq_irrs: list[float] = []
    dscrs: list[float] = []
    f_yields: list[float] = []
    f_capexs: list[float] = []
    f_tariffs: list[float] = []
    f_opexs: list[float] = []
    f_degs: list[float] = []
    f_discs: list[float] = []

    for trial_idx in range(trials):
        state = (seed + ((trial_idx * 16) * 0x9E3779B97F4A7C15)) & _MASK64
        if use_tri:
            state, z_y = _triangular_zero_mean(state, y_std)
            state, z_c = _triangular_zero_mean(state, c_std)
            state, z_t = _triangular_zero_mean(state, t_std)
            state, z_o = _triangular_zero_mean(state, o_std)
            state, z_d = _triangular_zero_mean(state, d_std)
            state, z_r = _triangular_zero_mean(state, r_std)
        else:
            state, n0, n1 = _normal_pair(state)
            state, n2, n3 = _normal_pair(state)
            state, n4, n5 = _normal_pair(state)
            z_y, z_c, z_t, z_o, z_d, z_r = n0 * y_std, n1 * c_std, n2 * t_std, n3 * o_std, n4 * d_std, n5 * r_std

        yield_mult = max(0.1, 1.0 + z_y)
        capex_mult = max(0.1, 1.0 + z_c)
        tariff_mult = max(0.1, 1.0 + z_t)
        opex_mult = max(0.1, 1.0 + z_o)
        deg_ann = max(0.0, min(0.25, deg_ann_base + z_d))
        disc_r = max(-0.5, min(1.0, (disc_base_pct / 100.0) + z_r))

        capex_t = capex_total * capex_mult
        base_annual_opex_t = base_fixed_opex + capex_t * (base_opex_pct_capex / 100.0)
        y1_energy_t = year1_energy_kwh * yield_mult
        y1_energy_ben_t = year1_energy_benefit * yield_mult * tariff_mult
        y1_demand_t = year1_demand_savings * tariff_mult

        if not has_vat:
            init_vat_credit = 0.0
        elif vat_cfg["input_vat_credit"] is not None:
            init_vat_credit = float(vat_cfg["input_vat_credit"]) * capex_mult
        elif vat_cfg["deductible_capex_share"] is not None and vat_r > 0.0:
            init_vat_credit = capex_t * vat_cfg["deductible_capex_share"] * (vat_r / (1.0 + vat_r))
        else:
            init_vat_credit = 0.0
        vat_credit_rem = init_vat_credit
        annual_dep = (max(0.0, capex_t - init_vat_credit) * (1.0 - residual_pct) / dep_years) if (has_cit and dep_years > 0) else 0.0
        proj_losses: list[list[float]] = []
        eq_losses: list[list[float]] = []

        if has_financing:
            debt_init = capex_t * (1.0 - eq_ratio)
            eq_inv = capex_t * eq_ratio + upfront_opex * opex_mult
            if equal_payment and debt_init > 0.0:
                level_annuity = (debt_init * loan_r / (1.0 - ((1.0 + loan_r) ** (-repay_years)))) if loan_r > 0.0 else (debt_init / repay_years)
            else:
                level_annuity = 0.0
            debt_bal = debt_init
        else:
            debt_init = eq_inv = level_annuity = debt_bal = 0.0

        init_out = capex_t + upfront_opex * opex_mult
        primary_cfs = [-init_out]
        equity_cfs = [-eq_inv] if has_financing else []
        cum_nom = cum_disc = npv = -init_out
        spb = 0.0 if init_out == 0.0 else math.nan
        dpb = 0.0 if init_out == 0.0 else math.nan
        pv_costs = init_out
        pv_energy = 0.0
        min_dscr = math.inf
        has_dscr = False

        for year in range(1, life + 1):
            if yearly_deg_factors is not None:
                base_f = yearly_deg_factors[year]
                if z_d != 0.0 and year > 1:
                    ratio = ((1.0 - deg_ann) / max(1e-9, 1.0 - deg_ann_base)) ** (year - 1)
                    deg_factor = max(0.0, min(1.5, base_f * ratio))
                else:
                    deg_factor = base_f
            else:
                deg_factor = (1.0 - deg1) * ((1.0 - deg_ann) ** (year - 1))

            energy_y = y1_energy_t * deg_factor
            base_deg_f = yearly_deg_factors[year] if yearly_deg_factors is not None else ((1.0 - deg1) * ((1.0 - deg_ann_base) ** (year - 1)))
            deg_ratio = (deg_factor / base_deg_f) if base_deg_f > 1e-12 else 0.0
            esc_m = (1.0 + tariff_esc) ** (year - 1)
            extra_fix_y = extra_fixed_rev_by_year[year] if extra_fixed_rev_by_year is not None else 0.0
            extra_eng_y = (extra_energy_rev_by_year[year] * yield_mult * deg_ratio) if extra_energy_rev_by_year is not None else 0.0
            cfd_hedge_y = (
                (covered_strike_rev_by_year[year] - covered_merch_rev_by_year[year] * tariff_mult * esc_m) * yield_mult * deg_ratio
                if (covered_merch_rev_by_year is not None and covered_strike_rev_by_year is not None) else 0.0
            )
            gross_y = (y1_energy_ben_t * deg_factor + y1_demand_t) * esc_m + extra_fix_y + extra_eng_y + cfd_hedge_y
            opex_y = resolve_year_opex(
                year,
                base_annual_opex=base_annual_opex_t,
                opex_esc=opex_esc,
                opex_tiers=opex_tiers,
                capex_total=capex_t,
                dc_kw=dc_kw,
            ) * opex_mult
            rep_y = replacement_by_year[year] * capex_mult
            salvage_y = capex_t * salvage_r if year == life else 0.0

            if has_vat:
                if vat_cfg["tariff_includes_vat"]:
                    rev_ex = gross_y / (1.0 + vat_r)
                    out_vat = gross_y - rev_ex
                else:
                    rev_ex, out_vat = gross_y, gross_y * vat_r
                opex_in_vat = opex_y * (opex_vat_r / (1.0 + opex_vat_r)) if opex_vat_r > 0.0 else 0.0
                opex_ex, net_vat_before = opex_y - opex_in_vat, out_vat - opex_in_vat
                if net_vat_before > 0.0:
                    used = min(vat_credit_rem, net_vat_before)
                    vat_credit_rem = max(0.0, vat_credit_rem - used)
                    vat_pay = net_vat_before - used
                else:
                    vat_credit_rem += -net_vat_before
                    vat_pay = 0.0
                vat_surtax, cash_in_y = vat_pay * vat_surtax_r, rev_ex + out_vat
            else:
                rev_ex, opex_ex, vat_pay, vat_surtax, cash_in_y = gross_y, opex_y, 0.0, 0.0, gross_y

            if has_financing and year <= loan_tenor and debt_bal > 1e-9:
                intr = debt_bal * loan_r
                if year == life:
                    princ = debt_bal
                elif year <= loan_grace:
                    princ = 0.0
                elif not equal_payment:
                    princ = min(debt_bal, debt_init / repay_years)
                else:
                    princ = min(debt_bal, max(0.0, level_annuity - intr))
                debt_bal = max(0.0, debt_bal - princ)
                debt_svc = princ + intr
            else:
                intr = debt_svc = 0.0

            dep_y = annual_dep if (has_cit and year <= dep_years) else 0.0
            if has_cit:
                eff_r = 0.0 if year <= cit_exempt else (0.5 * cit_r if year <= cit_exempt + cit_half else cit_r)
                ebit = rev_ex - opex_ex - vat_surtax - dep_y
                cit_p = apply_loss_carryforward(ebit, year, carry_years, proj_losses) * eff_r
                cit_e = apply_loss_carryforward(ebit - intr, year, carry_years, eq_losses) * eff_r if has_financing else cit_p
            else:
                cit_p = cit_e = 0.0

            pre_tax_y = cash_in_y - opex_y - vat_pay - vat_surtax - rep_y + salvage_y
            net_y = (pre_tax_y - cit_p) if has_cit else pre_tax_y
            disc_f = 1.0 / ((1.0 + disc_r) ** year)
            disc_net = net_y * disc_f
            prev_n, prev_d = cum_nom, cum_disc
            cum_nom += net_y
            cum_disc += disc_net
            npv += disc_net
            if math.isnan(spb) and prev_n < 0.0 <= cum_nom and net_y > 0.0:
                spb = (year - 1) + (-prev_n / net_y)
            if math.isnan(dpb) and prev_d < 0.0 <= cum_disc and disc_net > 0.0:
                dpb = (year - 1) + (-prev_d / disc_net)
            pv_costs += (opex_y + rep_y - salvage_y) * disc_f
            pv_energy += energy_y * disc_f
            primary_cfs.append(net_y)
            if has_financing:
                cfads_y = pre_tax_y - cit_e
                equity_cfs.append(cfads_y - debt_svc)
                if debt_svc > 1e-9:
                    min_dscr = min(min_dscr, cfads_y / debt_svc)
                    has_dscr = True

        irr_val = resolve_irr(primary_cfs)[0]
        eq_irr_val = resolve_irr(equity_cfs)[0] if has_financing else None
        npvs.append(npv)
        irrs.append(irr_val * 100.0 if irr_val is not None else math.nan)
        lcoes.append(pv_costs / pv_energy if pv_energy > 0.0 else math.nan)
        spbs.append(spb)
        dpbs.append(dpb)
        eq_irrs.append(eq_irr_val * 100.0 if eq_irr_val is not None else math.nan)
        dscrs.append(min_dscr if has_dscr else math.nan)
        f_yields.append(yield_mult)
        f_capexs.append(capex_mult)
        f_tariffs.append(tariff_mult)
        f_opexs.append(opex_mult)
        f_degs.append(deg_ann * 100.0)
        f_discs.append(disc_r * 100.0)

    npv_ranks = _average_ranks_py(npvs)
    raw_tornado: list[tuple[str, float, float, float]] = []
    sq_sum = 0.0
    for name, series in (
        ("yield", f_yields),
        ("capex", f_capexs),
        ("tariff", f_tariffs),
        ("opex", f_opexs),
        ("degradation", f_degs),
        ("discount_rate", f_discs),
    ):
        rho, low_m, high_m = _spearman_and_decile_py(series, npvs, npv_ranks)
        sq_sum += rho * rho
        raw_tornado.append((name, rho, low_m, high_m))
    raw_tornado.sort(key=lambda item: abs(item[1]), reverse=True)
    tornado_list = [
        (name, rho, (rho * rho / sq_sum * 100.0) if sq_sum > 1e-15 else 0.0, low_m, high_m)
        for name, rho, low_m, high_m in raw_tornado
    ]

    out: dict[str, Any] = {
        "npv": _summarize_metric_py(npvs),
        "irr_pct": _summarize_metric_py(irrs),
        "lcoe": _summarize_metric_py(lcoes),
        "simple_payback_years": _summarize_metric_py(spbs),
        "discounted_payback_years": _summarize_metric_py(dpbs),
        "npv_positive_pct": sum(1 for v in npvs if v > 0.0) * 100.0 / trials,
        "irr_above_discount_rate_pct": sum(1 for v, d in zip(irrs, f_discs) if math.isfinite(v) and v > d + 1e-6) * 100.0 / trials,
        "irr_above_hurdle_pct": (sum(1 for v in irrs if math.isfinite(v) and v >= hurdle - 1e-6) * 100.0 / trials) if hurdle is not None else None,
        "min_dscr_above_threshold_pct": None,
        "tornado_npv": tornado_list,
    }
    if has_financing:
        out["equity_irr_pct"] = _summarize_metric_py(eq_irrs)
        out["min_dscr"] = _summarize_metric_py(dscrs)
        valid_d = [v for v in dscrs if math.isfinite(v)]
        if valid_d:
            out["min_dscr_above_threshold_pct"] = sum(1 for v in valid_d if v >= dscr_thr - 1e-6) * 100.0 / len(valid_d)
    return out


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
    """Run Monte-Carlo & Tornado financial risk simulation via Rust rayon or pure-Python fallback."""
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

    rust_mod = get_rust_core()
    if rust_mod is not None and hasattr(rust_mod, "run_monte_carlo_economics_rs"):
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
    else:
        raw = _run_monte_carlo_python(
            mc_cfg=mc_cfg,
            year1_energy_kwh=year1_energy_kwh,
            year1_energy_benefit=year1_energy_benefit,
            year1_demand_savings=year1_demand_savings,
            capex_total=capex_total,
            base_fixed_opex=base_fixed_opex,
            base_opex_pct_capex=base_opex_pct_capex,
            replacement_by_year=rep_by_year,
            financial=financial,
            dc_kw=dc_kw_val,
            yearly_deg_factors=ydf_list,
            extra_fixed_rev_by_year=extra_fixed_rev_by_year,
            extra_energy_rev_by_year=extra_energy_rev_by_year,
            covered_merch_rev_by_year=covered_merch_rev_by_year,
            covered_strike_rev_by_year=covered_strike_rev_by_year,
        )
        backend = "python"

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

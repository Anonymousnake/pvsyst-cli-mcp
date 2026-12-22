"""Exact month-end VAT, CIT and debt settlement for calendar economics."""
from __future__ import annotations

import math
from typing import Any, Callable

from pvsyst_auto.engineering._economics_helpers import resolve_irr


def _loss_carry(value: float, year: int, carry_years: int, losses: list[list[float]]) -> float:
    if value < 0:
        if carry_years > 0:
            losses.append([float(year), -value])
        return 0.0
    taxable = value
    kept: list[list[float]] = []
    for born, amount in losses:
        if year - int(born) <= carry_years and taxable > 0:
            used = min(amount, taxable)
            amount -= used
            taxable -= used
        if amount > 1e-9:
            kept.append([born, amount])
    losses[:] = kept
    return max(0.0, taxable)


def _payback_monthly(flows: list[float]) -> float | None:
    if not flows:
        return None
    balance = flows[0]
    if balance >= 0:
        return 0.0
    for month, value in enumerate(flows[1:], 1):
        if balance + value >= 0:
            return (month - 1 - balance / value) / 12.0 if value != 0 else None
        balance += value
    return None


def _cfg(financial: dict, key: str) -> dict | None:
    value = financial.get(key)
    return value if isinstance(value, dict) else None


def settle_bankable_monthly(
    months: list[dict],
    annual: list[dict],
    financial: dict,
    capex: float,
    *,
    include: bool = True,
) -> dict[str, Any]:
    """Settle annual VAT, CIT, and loan debt service at each operating year's final month."""
    if not months:
        return {}
    vat, cit, loan = _cfg(financial, "vat"), _cfg(financial, "cit"), _cfg(financial, "financing")
    if vat is None and cit is None and loan is None:
        return {}

    life = int(financial["project_life_years"])
    rate = float(financial["discount_rate_pct"]) / 100.0
    upfront = float(financial.get("upfront_opex") or 0.0)

    vat_r = float(vat.get("rate_pct", 0.0)) / 100.0 if vat else 0.0
    surtax_r = float(vat.get("surtax_pct", 0.0)) / 100.0 if vat else 0.0
    opex_vat_r = float(vat.get("opex_input_vat_pct", 0.0)) / 100.0 if vat else 0.0
    if vat and vat.get("input_vat_credit") is not None:
        vat_credit = float(vat["input_vat_credit"])
    elif vat and vat.get("deductible_capex_share") is not None and vat_r > 0.0:
        vat_credit = capex * float(vat["deductible_capex_share"]) * vat_r / (1.0 + vat_r)
    else:
        vat_credit = 0.0
    initial_credit = vat_credit
    credit_exhausted: int | None = None

    cit_r = float(cit.get("rate_pct", 0.0)) / 100.0 if cit else 0.0
    exempt = int(cit.get("exempt_years", 0)) if cit else 0
    half = int(cit.get("half_rate_years", 0)) if cit else 0
    dep_years = int(cit.get("depreciation_years") or life) if cit else life
    residual = float(cit.get("residual_value_pct", 0.0)) / 100.0 if cit else 0.0
    carry = int(cit.get("loss_carryforward_years", 0)) if cit else 0
    dep_base = max(0.0, capex - initial_credit)
    annual_dep = dep_base * (1.0 - residual) / dep_years if cit and dep_years > 0 else 0.0

    if loan:
        eq_ratio = float(loan.get("equity_ratio_pct", 100.0)) / 100.0
        debt_initial = capex * (1.0 - eq_ratio)
        equity_initial = capex * eq_ratio + upfront
        tenor = int(loan.get("loan_tenor_years", 15))
        grace = int(loan.get("loan_grace_years", 0))
        loan_r = float(loan.get("loan_interest_rate_pct", 0.0)) / 100.0
        method = str(loan.get("repayment_method", "equal_principal"))
        eq_disc = float(
            loan.get("equity_discount_rate_pct")
            if loan.get("equity_discount_rate_pct") is not None
            else financial["discount_rate_pct"]
        ) / 100.0
        repay_years = max(1, tenor - grace)
        annuity = (
            debt_initial * loan_r / (1.0 - (1.0 + loan_r) ** -repay_years)
            if method == "equal_payment" and loan_r > 0.0
            else debt_initial / repay_years
        )
        debt_balance = debt_initial
    else:
        eq_ratio = debt_initial = equity_initial = 0.0
        tenor = grace = 0
        loan_r = 0.0
        method, eq_disc, annuity, debt_balance = "equal_principal", rate, 0.0, 0.0

    by_year: dict[int, list[int]] = {}
    out_months = [dict(row) for row in months]
    out_annual = [dict(row) for row in annual]
    for idx, row in enumerate(out_months):
        by_year.setdefault(int(row["year"]), []).append(idx)

    proj_losses: list[list[float]] = []
    eq_losses: list[list[float]] = []
    project_cfs = [-capex - upfront]
    project_disc_cfs = [-capex - upfront]
    equity_cfs = [-equity_initial] if loan else []
    tax_total = vat_total = surtax_total = cit_total = cit_eq_total = 0.0
    interest_total = principal_total = debt_total = 0.0
    dscr_values: list[float] = []
    llcr_cfads_pv = 0.0

    for year in sorted(by_year):
        idxs = by_year[year]
        rows = [out_months[i] for i in idxs]
        gross = math.fsum(float(r.get("gross_benefit", 0.0)) for r in rows)
        opex = math.fsum(float(r.get("opex", 0.0)) for r in rows)
        replace = math.fsum(float(r.get("replacement_cost", 0.0)) for r in rows)
        salvage = math.fsum(float(r.get("salvage_value", 0.0)) for r in rows)
        year_pre_net = math.fsum(float(r.get("net_cashflow", 0.0)) for r in rows)

        if vat:
            if vat.get("tariff_includes_vat", True):
                rev_ex = gross / (1.0 + vat_r)
                output_vat = gross - rev_ex
            else:
                rev_ex = gross
                output_vat = gross * vat_r
            input_vat = opex * (opex_vat_r / (1.0 + opex_vat_r)) if opex_vat_r > 0.0 else 0.0
            opex_ex = opex - input_vat
            net_vat = output_vat - input_vat
            if net_vat > 0.0:
                used = min(vat_credit, net_vat)
                prev = vat_credit
                vat_credit -= used
                if credit_exhausted is None and prev > 1e-6 and vat_credit <= 1e-6:
                    credit_exhausted = year
                vat_payable = net_vat - used
            else:
                vat_credit += -net_vat
                vat_payable = 0.0
            surtax = vat_payable * surtax_r
            cash_in = rev_ex + output_vat
        else:
            rev_ex, opex_ex, vat_payable, surtax, cash_in = gross, opex, 0.0, 0.0, gross

        if loan and year <= tenor and debt_balance > 1e-9:
            interest = debt_balance * loan_r
            if year == life or year == tenor:
                principal = debt_balance
            elif year <= grace:
                principal = 0.0
            elif method == "equal_principal":
                principal = min(debt_balance, debt_initial / repay_years)
            else:
                principal = min(debt_balance, max(0.0, annuity - interest))
            debt_balance = max(0.0, debt_balance - principal)
            debt_service = interest + principal
        else:
            interest = principal = debt_service = 0.0

        dep = annual_dep if cit and year <= dep_years else 0.0
        if cit:
            eff = 0.0 if year <= exempt else (0.5 * cit_r if year <= exempt + half else cit_r)
            ebit = rev_ex - opex_ex - surtax - dep
            cit_project = _loss_carry(ebit, year, carry, proj_losses) * eff
            cit_equity = (
                _loss_carry(ebit - interest, year, carry, eq_losses) * eff
                if loan
                else cit_project
            )
        else:
            cit_project = cit_equity = 0.0

        pre_tax = cash_in - opex - vat_payable - surtax - replace + salvage
        post_tax = pre_tax - cit_project
        cfads = pre_tax - cit_equity
        eq_cf = cfads - debt_service
        taxes = vat_payable + surtax + cit_project
        dscr = cfads / debt_service if debt_service > 1e-9 else None
        if dscr is not None:
            dscr_values.append(dscr)

        tax_total += taxes
        vat_total += vat_payable
        surtax_total += surtax
        cit_total += cit_project
        cit_eq_total += cit_equity
        interest_total += interest
        principal_total += principal
        debt_total += debt_service

        # Distribute the operating year's exact tax & debt deltas evenly across
        # its months so monthly sums equal post_tax/eq_cf without artificial
        # December sign-flip cliffs that break monthly IRR convergence.
        n_mo = len(idxs)
        proj_step = (post_tax - year_pre_net) / n_mo
        eq_step = (eq_cf - year_pre_net) / n_mo
        cfads_step = (cfads - year_pre_net) / n_mo
        tax_step = taxes / n_mo
        debt_step = debt_service / n_mo
        end_idx = idxs[-1]
        for i in idxs:
            row = out_months[i]
            base_net = float(row.get("net_cashflow", 0.0))
            m_proj = base_net + proj_step
            m_eq = base_net + eq_step
            m_cfads = base_net + cfads_step
            row.update(
                taxes=tax_step,
                debt_service=debt_step,
                net_cashflow=m_proj,
                equity_net_cashflow=m_eq,
            )
            if i == end_idx:
                row.update(
                    vat_payable=vat_payable,
                    vat_surtax=surtax,
                    cit_project=cit_project,
                    cit_equity=cit_equity,
                    debt_interest=interest,
                    debt_principal_repaid=principal,
                )
            if loan and year <= tenor:
                llcr_cfads_pv += m_cfads / ((1.0 + loan_r) ** (row["month_index"] / 12.0))

        out_annual_idx = max(0, min(year - 1, len(out_annual) - 1))
        out_annual and out_annual[out_annual_idx].update(
            vat_payable=vat_payable,
            vat_surtax=surtax,
            cit_project=cit_project,
            cit_equity=cit_equity,
            total_taxes=taxes,
            taxes=taxes,
            debt_interest=interest,
            debt_principal_repaid=principal,
            debt_service=debt_service,
            equity_net_cashflow=eq_cf,
            dscr=dscr,
            net_cashflow=post_tax,
        )

    cum = -capex - upfront
    disc_cum = cum
    eq_npv = -equity_initial
    for row in out_months:
        m_val = float(row["net_cashflow"])
        discount = (1.0 + rate) ** (-row["month_index"] / 12.0)
        disc_val = m_val * discount
        cum += m_val
        disc_cum += disc_val
        row["discounted_cashflow"] = disc_val
        row["cumulative_cashflow"] = cum
        row["cumulative_discounted_cashflow"] = disc_cum
        project_cfs.append(m_val)
        project_disc_cfs.append(disc_val)
        if loan:
            eq_val = float(row["equity_net_cashflow"])
            equity_cfs.append(eq_val)
            eq_npv += eq_val * ((1.0 + eq_disc) ** (-row["month_index"] / 12.0))

    for year in (sorted(by_year) if out_annual else ()):
        idxs = by_year[year]
        out_annual_idx = max(0, min(year - 1, len(out_annual) - 1))
        out_annual[out_annual_idx]["discounted_cashflow"] = math.fsum(
            out_months[i]["discounted_cashflow"] for i in idxs
        )
        out_annual[out_annual_idx]["cumulative_cashflow"] = out_months[idxs[-1]]["cumulative_cashflow"]
        out_annual[out_annual_idx]["cumulative_discounted_cashflow"] = out_months[idxs[-1]]["cumulative_discounted_cashflow"]

    npv = math.fsum(project_disc_cfs)
    irr, roots, multiple = resolve_irr(project_cfs)
    irr_pct = ((1.0 + irr) ** 12 - 1.0) * 100.0 if irr is not None else None
    if irr is None and out_annual:
        ann_proj_irr, ann_roots, ann_mult = resolve_irr(
            [-capex - upfront, *[float(a["net_cashflow"]) for a in out_annual]]
        )
        if ann_proj_irr is not None and not ann_mult:
            irr_pct = ann_proj_irr * 100.0
            multiple = False
            roots = []
    result: dict[str, Any] = {
        "months": out_months if include else [],
        "annual": out_annual,
        "npv": npv,
        "irr_pct": irr_pct,
        "irr_multiple_roots": multiple,
        "irr_roots": roots,
        "simple_payback_years": _payback_monthly(project_cfs),
        "discounted_payback_years": _payback_monthly(project_disc_cfs),
    }
    if vat is not None or cit is not None:
        result["tax_summary"] = {
            "vat_enabled": vat is not None,
            "cit_enabled": cit is not None,
            "initial_input_vat_credit": round(initial_credit, 2),
            "vat_credit_exhausted_year": credit_exhausted,
            "vat_credit_remaining_end": round(vat_credit, 2),
            "total_vat_payable": round(vat_total, 2),
            "lifetime_vat_payable": round(vat_total, 2),
            "total_vat_surtax": round(surtax_total, 2),
            "lifetime_vat_surtax": round(surtax_total, 2),
            "total_cit": round(cit_total, 2),
            "lifetime_cit_project": round(cit_total, 2),
            "total_cit_equity": round(cit_eq_total, 2),
            "lifetime_cit_equity": round(cit_eq_total, 2),
            "total_taxes": round(tax_total, 2),
            "depreciable_base": round(dep_base, 2),
            "annual_depreciation": round(annual_dep, 2),
        }
    if loan is not None:
        eq_irr, _, _ = resolve_irr(equity_cfs)
        eq_irr_pct = ((1.0 + eq_irr) ** 12 - 1.0) * 100.0 if eq_irr is not None else None
        if eq_irr_pct is None and out_annual:
            ann_eq_irr, _, ann_eq_mult = resolve_irr(
                [-equity_initial, *[float(a["equity_net_cashflow"]) for a in out_annual]]
            )
            if ann_eq_irr is not None and not ann_eq_mult:
                eq_irr_pct = ann_eq_irr * 100.0
        llcr = llcr_cfads_pv / debt_initial if debt_initial > 1e-9 else None
        fin_summary = {
            "equity_ratio_pct": round(eq_ratio * 100.0, 2),
            "equity_investment": round(equity_initial, 2),
            "debt_principal": round(debt_initial, 2),
            "loan_tenor_years": int(tenor),
            "loan_grace_years": int(grace),
            "loan_interest_rate_pct": round(loan_r * 100.0, 4),
            "repayment_method": method,
            "equity_discount_rate_pct": round(eq_disc * 100.0, 4),
            "equity_npv": round(eq_npv, 2),
            "equity_irr_pct": round(eq_irr_pct, 4) if eq_irr_pct is not None else None,
            "equity_simple_payback_years": _payback_monthly(equity_cfs),
            "min_dscr": round(min(dscr_values), 4) if dscr_values else None,
            "avg_dscr": round(sum(dscr_values) / len(dscr_values), 4) if dscr_values else None,
            "llcr": round(llcr, 4) if llcr is not None else None,
            "total_debt_service": round(debt_total, 2),
            "total_interest": round(interest_total, 2),
            "lifetime_interest": round(interest_total, 2),
            "total_principal_repaid": round(principal_total, 2),
            "lifetime_cit_equity": round(cit_eq_total, 2),
        }
        result["financing_summary"] = fin_summary
        result["equity_npv"] = eq_npv
        result["equity_irr_pct"] = eq_irr_pct
    return result


def _bisect(fn: Callable[[float], float], lo: float, hi: float) -> float | None:
    f_lo, f_hi = fn(lo), fn(hi)
    if not (math.isfinite(f_lo) and math.isfinite(f_hi)):
        return None
    if abs(f_lo) < 1e-6:
        return lo if lo > 0 else None
    if abs(f_hi) < 1e-6:
        return hi if hi > 0 else None
    if f_lo * f_hi > 0:
        return None
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        val = fn(mid)
        if not math.isfinite(val):
            return None
        if abs(val) < 1e-4 or abs(hi - lo) / max(abs(mid), 1.0) < 1e-7:
            return mid
        if f_lo * val <= 0:
            hi, f_hi = mid, val
        else:
            lo, f_lo = mid, val
    return 0.5 * (lo + hi)


def bisect_break_even_capex(
    npv_for_capex: Callable[[float], float], *, lo: float = 1e-6, hi: float | None = None
) -> float | None:
    """Find positive CAPEX where full after-tax monthly NPV crosses zero."""
    f0 = npv_for_capex(lo)
    if not math.isfinite(f0) or f0 <= 0.0:
        return None
    if hi is None:
        hi = max(1000.0, lo * 2.0)
        while hi < 1e12 and npv_for_capex(hi) > 0.0:
            hi *= 2.0
        if hi >= 1e12 and npv_for_capex(hi) > 0.0:
            return None
    return _bisect(npv_for_capex, lo, hi)


def bisect_break_even_yield(
    npv_for_scale: Callable[[float], float],
    base_yield_kwh: float,
    *,
    lo: float = 1e-6,
    hi: float | None = None,
) -> float | None:
    """Find positive Year-1 yield (kWh) where full after-tax monthly NPV crosses zero."""
    if base_yield_kwh <= 0.0:
        return None
    f0 = npv_for_scale(lo)
    if not math.isfinite(f0) or f0 >= 0.0:
        return None
    if hi is None:
        hi = 1.0
        while hi < 1e4 and npv_for_scale(hi) < 0.0:
            hi *= 2.0
        if hi >= 1e4 and npv_for_scale(hi) < 0.0:
            return None
    scale_root = _bisect(npv_for_scale, lo, hi)
    return scale_root * base_yield_kwh if scale_root is not None else None

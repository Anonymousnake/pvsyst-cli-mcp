"""Unified financial presentation model and HTML/chart helpers for report generation."""
from __future__ import annotations

import html
import math
from typing import Any

from pvsyst_auto.contracts.reporting import (
    ReportBessSummary,
    ReportFinancialModel,
    ReportFinancialScenario,
)


def _finite_opt(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _fmt(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:,.{decimals}f}{suffix}"


def _build_bess_summary(bess_optimization: dict[str, Any] | None) -> ReportBessSummary | None:
    if not isinstance(bess_optimization, dict):
        return None
    screening_best = bess_optimization.get("best") if isinstance(bess_optimization.get("best"), dict) else {}
    screening_label = str(screening_best["label"]) if screening_best.get("label") else None
    rec = bess_optimization.get("recommendation") if isinstance(bess_optimization.get("recommendation"), dict) else None
    candidates = {
        str(c["label"]): c
        for c in (bess_optimization.get("candidates") or ())
        if isinstance(c, dict) and c.get("label")
    }
    verified_rows = {
        str(r["label"]): r
        for r in (((bess_optimization.get("stage2_verification") or {}).get("verified_comparisons")) or ())
        if isinstance(r, dict) and r.get("label")
    }
    if rec is not None:
        scope = str(rec.get("scope") or "screening")
        if scope == "withheld":
            return ReportBessSummary(
                selected_label=None,
                screening_best_label=screening_label,
                selection_source="withheld",
                differs_from_screening=bool(screening_label),
                withheld=True,
                withheld_reason=str(rec.get("reason") or "withheld"),
                accounting_breakdown={},
                selected_candidate={},
            )
        selected = rec.get("selected") if isinstance(rec.get("selected"), dict) else {}
        sel_label = str(selected["label"]) if selected.get("label") else None
        cand = candidates.get(sel_label or "") or {}
        vrow = verified_rows.get(sel_label or "") or {}
        acct = (
            selected.get("accounting_breakdown")
            or vrow.get("accounting_breakdown")
            or cand.get("accounting_breakdown")
            or {}
        )
        return ReportBessSummary(
            selected_label=sel_label,
            screening_best_label=screening_label,
            selection_source=str(rec.get("metric_source") or scope),
            differs_from_screening=bool(sel_label and screening_label and sel_label != screening_label),
            withheld=False,
            withheld_reason=None,
            accounting_breakdown=dict(acct) if isinstance(acct, dict) else {},
            selected_candidate=dict(selected or cand),
        )
    if screening_best:
        acct = screening_best.get("accounting_breakdown")
        return ReportBessSummary(
            selected_label=screening_label,
            screening_best_label=screening_label,
            selection_source=str(bess_optimization.get("best_source") or "screening"),
            differs_from_screening=False,
            withheld=False,
            withheld_reason=None,
            accounting_breakdown=dict(acct) if isinstance(acct, dict) else {},
            selected_candidate=dict(screening_best),
        )
    return None


def build_report_financial_model(
    econ_result: dict[str, Any] | None,
    *,
    parsed_scenarios: list[dict[str, Any]],
    sc_red_labels: set[str],
    suppress_econ: bool = False,
    bess_optimization: dict[str, Any] | None = None,
    rank_by: str = "npv",
    financial: dict[str, Any] | None = None,
    display_ranking: list[dict[str, Any]] | None = None,
    primary_label: str | None = None,
) -> ReportFinancialModel | None:
    """Build one immutable financial projection model shared by HTML and Excel."""
    bess = _build_bess_summary(bess_optimization)
    if econ_result is None and bess is None:
        return None
    econ_by_label = {
        str(s["label"]): s
        for s in ((econ_result or {}).get("scenarios") or ())
        if isinstance(s, dict) and s.get("label")
    }
    rank_by_label = {
        str(r["label"]): r.get("rank")
        for r in (display_ranking or (econ_result or {}).get("ranking") or ())
        if isinstance(r, dict) and r.get("label")
    }
    ordered_labels: list[str] = []
    for src in (display_ranking or (), (econ_result or {}).get("scenarios") or (), parsed_scenarios):
        for item in src:
            lbl = str(item.get("label") or "")
            if lbl and lbl not in ordered_labels:
                ordered_labels.append(lbl)
    parsed_by_label = {str(s["label"]): s for s in parsed_scenarios}
    default_upfront = _finite_opt((financial or {}).get("upfront_opex")) or 0.0
    calendar_meta: dict[str, Any] = {}
    warnings: list[str] = []
    scenarios: list[ReportFinancialScenario] = []
    for lbl in ordered_labels:
        sc_e = econ_by_label.get(lbl) or {}
        fin = sc_e.get("financials") if isinstance(sc_e.get("financials"), dict) else {}
        psc = parsed_by_label.get(lbl) or {}
        is_red = (
            lbl in sc_red_labels
            or suppress_econ
            or str(sc_e.get("gate_status", "")).lower() == "red"
            or sc_e.get("eligible_for_headline") is False
        )
        gate_reasons: list[str] = []
        if lbl in sc_red_labels:
            gate_reasons.append("scenario_red_gate")
        if suppress_econ:
            gate_reasons.append("primary_red_gate")
        capex = _finite_opt(fin.get("capex_total"))
        if capex is None:
            capex = _finite_opt(psc.get("capex_total"))
        upfront = _finite_opt(fin.get("upfront_opex"))
        if upfront is None:
            upfront = default_upfront
        year0 = -(capex + upfront) if capex is not None else None
        comp = sc_e.get("comparison") if isinstance(sc_e.get("comparison"), dict) else {}
        cal_sum = fin.get("calendar_summary") if isinstance(fin.get("calendar_summary"), dict) else {}
        if cal_sum and not calendar_meta:
            calendar_meta = dict(cal_sum)
        # Calendar load/demand summaries are evaluator outputs.  Keep them in the
        # immutable presentation model, but never expose them for a red-gated
        # scenario (the same rule as sensitivity and P50/P90).
        def _summary(key: str) -> dict[str, Any] | None:
            for source in (sc_e, fin, cal_sum):
                value = source.get(key) if isinstance(source, dict) else None
                if isinstance(value, dict):
                    return dict(value)
            return None
        load_profile_summary = None if is_red else _summary("load_profile_summary")
        demand_charge_summary = None if is_red else _summary("demand_charge_summary")
        raw_scenario = {
            k: v for k, v in sc_e.items()
            if not is_red or k not in (
                "sensitivity", "p50_p90",
                "load_profile_summary", "demand_charge_summary",
                "financing_summary", "tax_summary",
            )
        }
        if is_red and isinstance(raw_scenario.get("financials"), dict):
            raw_fin = dict(raw_scenario["financials"])
            for key in ("financing_summary", "tax_summary"):
                raw_fin.pop(key, None)
            raw_cal = raw_fin.get("calendar_summary")
            if isinstance(raw_cal, dict):
                raw_cal = dict(raw_cal)
                for key in ("load_profile_summary", "demand_charge_summary", "financing_summary", "tax_summary"):
                    raw_cal.pop(key, None)
                raw_fin["calendar_summary"] = raw_cal
            raw_scenario["financials"] = raw_fin
        if is_red and isinstance(raw_scenario.get("calendar_summary"), dict):
            raw_cal = dict(raw_scenario["calendar_summary"])
            for key in ("load_profile_summary", "demand_charge_summary", "financing_summary", "tax_summary"):
                raw_cal.pop(key, None)
            raw_scenario["calendar_summary"] = raw_cal
        be = {
            k: _finite_opt(fin.get(k))
            for k in ("break_even_capex", "break_even_yield_kwh", "break_even_pr_pct")
            if fin.get(k) is not None
        }
        fin_sum = next((dict(src["financing_summary"]) for src in (sc_e, fin)
                        if isinstance(src.get("financing_summary"), dict)), {})
        tax_sum = next((dict(src["tax_summary"]) for src in (sc_e, fin)
                       if isinstance(src.get("tax_summary"), dict)), {})
        for w in sc_e.get("warnings") or ():
            if str(w) not in warnings:
                warnings.append(str(w))
        yield_val = _finite_opt(sc_e.get("year1_energy_kwh"))
        if yield_val is None:
            yield_val = _finite_opt((psc.get("stats") or {}).get("annual_e_grid_kwh"))
        scenarios.append(
            ReportFinancialScenario(
                label=lbl,
                rank=None if is_red else rank_by_label.get(lbl),
                eligible_for_headline=not is_red,
                gate_status="red" if is_red else "green",
                gate_reasons=tuple(gate_reasons),
                annual_yield_kwh=yield_val,
                installed_dc_kw=_finite_opt(psc.get("installed_dc_kw")),
                capex_total=capex,
                upfront_opex=upfront,
                year0_cumulative_cashflow=year0,
                npv=_finite_opt(fin.get("npv")),
                irr_pct=_finite_opt(fin.get("irr_pct")),
                equity_irr_pct=_finite_opt(fin_sum.get("equity_irr_pct")),
                lcoe=_finite_opt(fin.get("lcoe")),
                simple_payback_years=_finite_opt(fin.get("simple_payback_years")),
                discounted_payback_years=_finite_opt(fin.get("discounted_payback_years")),
                year1_net_benefit=_finite_opt(fin.get("year1_net_benefit")),
                compare_to=str(comp["baseline_label"]) if comp.get("baseline_label") else None,
                delta_npv=_finite_opt(comp.get("delta_npv")),
                delta_capex=_finite_opt(comp.get("delta_capex")),
                delta_yield_kwh=_finite_opt(comp.get("delta_year1_energy_kwh")),
                delta_lcoe=None,
                break_even=be,
                annual_cashflows=tuple(fin.get("cashflow_schedule") or ()),
                monthly_cashflows=tuple(fin.get("monthly_cashflow_schedule") or ()),
                phase_subtotals=tuple(cal_sum.get("phase_breakdown") or ()),
                sensitivity=None if is_red else sc_e.get("sensitivity"),
                p50_p90=None if is_red else sc_e.get("p50_p90"),
                load_profile_summary=load_profile_summary,
                demand_charge_summary=demand_charge_summary,
                financing_summary=None if is_red else (dict(fin_sum) or None),
                tax_summary=None if is_red else (dict(tax_sum) or None),
                raw_scenario=raw_scenario,
            )
        )
    explicit_baselines = [s.compare_to for s in scenarios if s.compare_to]
    default_baseline = explicit_baselines[0] if explicit_baselines else (ordered_labels[0] if ordered_labels else None)
    is_monthly = bool(calendar_meta) or any(bool(s.monthly_cashflows or s.phase_subtotals) for s in scenarios)
    currency = str((econ_result or {}).get("currency") or (financial or {}).get("currency") or "USD")
    return ReportFinancialModel(
        currency=currency,
        rank_by=rank_by,
        is_monthly_calendar=is_monthly,
        calendar_meta=calendar_meta,
        primary_label=primary_label,
        default_baseline_label=default_baseline,
        scenarios=tuple(scenarios),
        bess=bess,
        warnings=tuple(warnings),
    )


def select_bess_accounting_breakdown(
    model: ReportFinancialModel | None,
    bess_optimization: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return accounting breakdown strictly bound to recommendation.selected (never screening best when withheld)."""
    if model is not None and model.bess is not None:
        if model.bess.withheld:
            return None
        return model.bess.accounting_breakdown or None
    if isinstance(bess_optimization, dict):
        rec = bess_optimization.get("recommendation")
        if isinstance(rec, dict) and rec.get("scope") == "withheld":
            return None
        best = bess_optimization.get("best")
        if isinstance(best, dict):
            return best.get("accounting_breakdown")
    return None


def build_cashflow_figure(model: ReportFinancialModel, *, palette: list[str], t: dict[str, Any]):
    """Build cumulative nominal & discounted cashflow figure starting at -(CAPEX + upfront_opex)."""
    import plotly.graph_objects as go

    if not any(sc.annual_cashflows for sc in model.scenarios):
        return None
    fig_cf = go.Figure()
    for i, sc in enumerate(model.scenarios):
        if not sc.annual_cashflows:
            continue
        color = palette[i % len(palette)]
        y0 = sc.year0_cumulative_cashflow if sc.year0_cumulative_cashflow is not None else -(sc.capex_total or 0.0)
        years = [0] + [r["year"] for r in sc.annual_cashflows]
        fig_cf.add_trace(
            go.Scatter(
                name=f"{sc.label} ({t['cum_nom']})",
                x=years,
                y=[y0] + [r["cumulative_cashflow"] for r in sc.annual_cashflows],
                mode="lines+markers",
                line=dict(color=color, width=2.5),
            )
        )
        fig_cf.add_trace(
            go.Scatter(
                name=f"{sc.label} ({t['cum_disc']})",
                x=years,
                y=[y0] + [r["cumulative_discounted_cashflow"] for r in sc.annual_cashflows],
                mode="lines",
                line=dict(color=color, width=2, dash="dash"),
            )
        )
    fig_cf.add_hline(y=0, line_width=1, line_dash="dot", line_color="#6b7280")
    fig_cf.update_layout(
        template="plotly_white",
        height=400,
        margin=dict(l=65, r=30, t=30, b=45),
        xaxis_title=t["yr_unit"],
        yaxis_title=model.currency,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
    )
    return fig_cf


def phase_effective_rate(phase: dict) -> float | None:
    rate = _finite_opt(phase.get("effective_tariff"))
    if rate is not None:
        return rate
    energy = _finite_opt(phase.get("energy_kwh"))
    benefit = _finite_opt(phase.get("gross_benefit"))
    return benefit / energy if benefit is not None and energy and energy > 0 else None


def monthly_risk_rows(model: ReportFinancialModel):
    """Project evaluator results for both renderers; never infer missing metrics."""
    sensitivity, probabilities = [], []
    for sc in model.scenarios:
        if not sc.eligible_for_headline or sc.gate_status.lower() == "red":
            continue
        sens = sc.sensitivity or {}
        for item in sens.get("factors") or ():
            sensitivity.append((sc.label, item["factor"], sens.get("variation_pct"),
                                item["low"].get("npv"), sens["base"].get("npv"),
                                item["high"].get("npv"), item.get("npv_swing")))
        levels = (sc.p50_p90 or {}).get("financials") or {}
        for level in ("P50", "P75", "P90", "P99"):
            if level in levels:
                values = levels[level]
                probabilities.append((sc.label, level, values.get("annual_yield_kwh"),
                                      values.get("npv"), values.get("irr_pct"), values.get("lcoe"),
                                      values.get("simple_payback_years")))
    return sensitivity, probabilities


def _risk_table(title, columns, rows, decimals):
    if not rows:
        return ""
    headings = "".join(f"<th>{html.escape(col)}</th>" for col in columns)
    body = []
    for name, detail, *numbers in rows:
        cells = [html.escape(str(name)), html.escape(str(detail))]
        cells.extend(_fmt(_finite_opt(v), d) for v, d in zip(numbers, decimals))
        body.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    return (f"<section class='card'><h2>{html.escape(title)}</h2><table><thead>"
            f"<tr>{headings}</tr></thead><tbody>{''.join(body)}</tbody></table></section>")


def _summary_phase_rows(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept the evaluator's phase-list aliases without deriving new metrics."""
    for key in ("phase_breakdown", "phases", "phase_summaries"):
        value = summary.get(key)
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, (list, tuple)):
            return [row for row in value if isinstance(row, dict)]
    return []


def _summary_card(
    model: ReportFinancialModel,
    *,
    language: str,
    title_en: str,
    title_zh: str,
    summaries: list[tuple[str, dict[str, Any]]],
    kind: str,
) -> str:
    if not summaries:
        return ""
    zh = language == "zh"
    title = title_zh if zh else title_en
    curr = html.escape(model.currency)
    label_map = {
        "csv_name": ("Load profile CSV", "负荷 CSV"),
        "annual_load_kwh": ("Annual load (kWh)", "年负荷 (kWh)"),
        "year1_self_consumed_kwh": ("Year-1 self-consumed (kWh)", "首年自用电量 (kWh)"),
        "year1_exported_kwh": ("Year-1 exported (kWh)", "首年上网电量 (kWh)"),
        "year1_self_consumption_pct": ("Year-1 self-consumption (%)", "首年自用率 (%)"),
        "baseline_peak_kw": ("Baseline peak (kW)", "基准峰值 (kW)"),
        "post_pv_peak_kw": ("Post-PV peak (kW)", "光伏后峰值 (kW)"),
        "residual_peak_kw": ("Post-PV peak (kW)", "光伏后峰值 (kW)"),
        "demand_rate_per_kw_month": ("Demand rate", "需量费率"),
        "rate_per_kw_month": ("Demand rate", "需量费率"),
        "year1_demand_savings": ("Year-1 demand savings", "首年需量节省"),
        "annual_demand_savings": ("Annual demand savings", "年度需量节省"),
        "demand_savings_pct": ("Demand savings (%)", "需量节省率 (%)"),
        "year1_baseline_demand_charge": ("Year-1 baseline demand charge", "首年基准需量费"),
        "year1_actual_demand_charge": ("Year-1 actual demand charge", "首年实际需量费"),
        "lifetime_demand_savings": ("Lifetime demand savings", "全寿命需量节省"),
        "max_monthly_peak_reduction_kw": ("Max monthly peak reduction (kW)", "月度最大峰值削减 (kW)"),
        "avg_monthly_peak_reduction_kw": ("Average monthly peak reduction (kW)", "月度平均峰值削减 (kW)"),
        "billing_mode": ("Billing mode", "计费模式"), "recommended_mode": ("Recommended billing", "推荐计费"),
        "capacity_rate_per_kva_month": ("Capacity rate", "容量费率"),
        "contract_capacity_kva": ("Contract capacity (kVA)", "合同容量 (kVA)"),
        "annual_capacity_savings": ("Annual capacity savings", "年度容量费节省"),
        "annual_demand_charge_savings": ("Annual demand-charge savings", "年度需量电费节省"),
    }
    preferred = (
        ("csv_name", "annual_load_kwh", "year1_self_consumed_kwh",
         "year1_exported_kwh", "year1_self_consumption_pct")
        if kind == "load-self-consumption"
        else ("csv_name", "baseline_peak_kw", "post_pv_peak_kw",
              "residual_peak_kw", "demand_rate_per_kw_month",
              "rate_per_kw_month", "year1_demand_savings",
              "annual_demand_savings", "annual_demand_charge_savings",
              "demand_savings_pct", "year1_baseline_demand_charge",
              "year1_actual_demand_charge", "lifetime_demand_savings",
              "max_monthly_peak_reduction_kw", "avg_monthly_peak_reduction_kw")
    )
    rows: list[str] = []
    for scenario, summary in summaries:
        consumed = set()
        for key in (*preferred, *summary.keys()):
            if key in consumed or key in ("phase_breakdown", "phases", "phase_summaries"):
                continue
            value = summary.get(key)
            if value is None or isinstance(value, (dict, list, tuple)):
                continue
            consumed.add(key)
            en, zh_label = label_map.get(key, (key, key))
            label = zh_label if zh else en
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                decimals = 2
                if key.endswith("_pct"):
                    decimals = 2
                suffix = f" {curr}" if key in (
                    "year1_demand_savings", "annual_demand_savings"
                ) else ""
                rendered = _fmt(_finite_opt(value), decimals, suffix)
            else:
                rendered = html.escape(str(value))
            rows.append(
                f"<tr><td>{html.escape(scenario)}</td><td>{html.escape(label)}</td>"
                f"<td>{rendered}</td></tr>"
            )
    if not rows:
        return ""
    phase_rows: list[str] = []
    for scenario, summary in summaries:
        for phase in _summary_phase_rows(summary):
            phase_label = phase.get("label", phase.get("phase", ""))
            details: list[str] = []
            for key, value in phase.items():
                if key in ("label", "phase") or value is None:
                    continue
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    rendered = _fmt(
                        _finite_opt(value), 2,
                        f" {curr}" if "saving" in key else "",
                    )
                elif isinstance(value, (dict, list, tuple)):
                    continue
                else:
                    rendered = html.escape(str(value))
                details.append(f"{html.escape(str(key))}: {rendered}")
            phase_rows.append(
                f"<tr><td>{html.escape(scenario)}</td><td>{html.escape(str(phase_label))}</td>"
                f"<td>{'<br>'.join(details)}</td></tr>"
            )
    phase_html = ""
    if phase_rows:
        phase_html = (
            "<h3>" + ("分阶段明细" if zh else "Per-phase detail") + "</h3>"
            "<table><thead><tr><th>" + ("方案" if zh else "Scenario") +
            "</th><th>" + ("阶段" if zh else "Phase") +
            "</th><th>" + ("指标" if zh else "Values") +
            "</th></tr></thead><tbody>" + "".join(phase_rows) + "</tbody></table>"
        )
    return (
        f"<section class='card {kind}-summary'><h2>{html.escape(title)}</h2>"
        "<table><thead><tr><th>" + ("方案" if zh else "Scenario") +
        "</th><th>" + ("指标" if zh else "Metric") +
        "</th><th>" + ("数值" if zh else "Value") +
        "</th></tr></thead><tbody>" + "".join(rows) +
        "</tbody></table>" + phase_html + "</section>"
    )


def _card_summary(sc: ReportFinancialScenario, attribute: str) -> dict[str, Any] | None:
    value = getattr(sc, attribute, None)
    if not isinstance(value, dict):
        return None
    summary = dict(value)
    if not any(summary.get(key) for key in ("phase_breakdown", "phases", "phase_summaries")):
        if sc.phase_subtotals:
            summary["phase_breakdown"] = list(sc.phase_subtotals)
    return summary


def _debt_tax_html(model: ReportFinancialModel, *, language: str) -> str:
    rows: list[str] = []
    zh = language == "zh"
    labels = {
        "min_dscr": ("最低 DSCR", "Min DSCR"), "equity_irr_pct": ("股权 IRR (%)", "Equity IRR (%)"),
        "loan_amount": ("贷款本金", "Loan amount"), "total_interest": ("总利息", "Total interest"),
        "total_cit": ("所得税总额", "Total CIT"), "total_vat": ("增值税总额", "Total VAT"),
        "taxable_income": ("应税收入", "Taxable income"), "effective_tax_rate_pct": ("实际税率 (%)", "Effective tax rate (%)"),
    }
    present = any(sc.financing_summary or sc.tax_summary for sc in model.scenarios)
    if not present:
        return ""
    for sc in model.scenarios:
        if not sc.eligible_for_headline or sc.gate_status.lower() == "red":
            rows.append(f"<tr><td>{html.escape(sc.label)}</td><td colspan='2'><strong>BLOCKED</strong> "
                        f"{'财务/税务摘要已屏蔽' if zh else 'Financing and tax summaries withheld'}</td></tr>")
            continue
        for title, summary in (("融资摘要" if zh else "Financing Summary", sc.financing_summary),
                               ("税务摘要" if zh else "Tax Summary", sc.tax_summary)):
            if not isinstance(summary, dict):
                continue
            for key, value in summary.items():
                if isinstance(value, (dict, list, tuple)) or value is None:
                    continue
                label = labels.get(key, (key, key))[0 if zh else 1]
                rendered = _fmt(_finite_opt(value), 2) if isinstance(value, (int, float)) and not isinstance(value, bool) else html.escape(str(value))
                rows.append(f"<tr><td>{html.escape(sc.label)}</td><td>{html.escape(title)} · {html.escape(label)}</td><td>{rendered}</td></tr>")
    if not rows:
        return ""
    title = "融资与税务摘要" if zh else "Financing & Tax Summary"
    return f"<section class='card debt-tax-summary'><h2>{title}</h2><table><thead><tr><th>{'方案' if zh else 'Scenario'}</th><th>{'指标' if zh else 'Metric'}</th><th>{'数值' if zh else 'Value'}</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>"


def render_monthly_calendar_html(model: ReportFinancialModel | None, *, language: str) -> str:
    """Render phased tariff subtotals and break-even thresholds when monthly calendar mode is active."""
    if model is None or not model.is_monthly_calendar:
        return ""
    zh = language == "zh"
    curr = html.escape(model.currency)
    meta = model.calendar_meta
    header_sub = (
        f"投运月: {html.escape(str(meta.get('commissioning_month', '—')))} · "
        f"终止月: {html.escape(str(meta.get('end_month', '—')))} · "
        f"总月数: {html.escape(str(meta.get('total_months', '—')))}"
        if zh
        else f"Commissioning: {html.escape(str(meta.get('commissioning_month', '—')))} · "
        f"End: {html.escape(str(meta.get('end_month', '—')))} · "
        f"Months: {html.escape(str(meta.get('total_months', '—')))}"
    )
    phase_rows: list[str] = []
    period_rows: list[str] = []
    modes = {"tou": "峰谷分时 (TOU)" if zh else "TOU",
             "feed_in": "上网电价" if zh else "Feed-in",
             "self_consumption_flat": "自用固定电价" if zh else "Flat self-consumption"}
    be_rows: list[str] = []
    for sc in model.scenarios:
        if not sc.eligible_for_headline or sc.gate_status.lower() == "red":
            be_rows.append(
                f"<tr><td><strong>{html.escape(sc.label)}</strong></td>"
                f"<td colspan='4'><span class='badge badge-high'>BLOCKED</span> "
                f"<em>{'诊断未通过，财务阈值已屏蔽' if zh else 'Diagnostic Only — Break-even suppressed.'}</em></td></tr>"
            )
            continue
        for p in sc.phase_subtotals:
            mode = str(p.get("mode", ""))
            for item in p.get("tou_period_summary") or ():
                cells = [html.escape(sc.label), html.escape(str(p.get("label", ""))),
                         html.escape(str(item.get("name", ""))),
                         _fmt(_finite_opt(item.get("energy_kwh")), 1),
                         _fmt(_finite_opt(item.get("share_pct")), 2),
                         _fmt(_finite_opt(item.get("effective_rate")), 4, f" {curr}/kWh"),
                         _fmt(_finite_opt(item.get("gross_benefit")), 2)]
                period_rows.append("<tr>" + "".join(f"<td>{v}</td>" for v in cells) + "</tr>")
            phase_rows.append(
                f"<tr><td><strong>{html.escape(sc.label)}</strong></td>"
                f"<td>{html.escape(str(p.get('label', '')))}</td>"
                f"<td>{html.escape(modes.get(mode, mode))}</td>"
                f"<td>{html.escape(str(p.get('start_month', '')))} ~ {html.escape(str(p.get('end_month', '')))}</td>"
                f"<td>{html.escape(str(p.get('months', '')))}</td>"
                f"<td>{_fmt(_finite_opt(p.get('energy_kwh')), 1)}</td>"
                f"<td>{_fmt(_finite_opt(p.get('gross_benefit')), 2)}</td>"
                f"<td>{_fmt(phase_effective_rate(p), 4, f' {curr}/kWh')}</td></tr>"
            )
        be = sc.break_even
        cmp_txt = (
            f"{html.escape(sc.compare_to)}: {_fmt(sc.delta_npv, 0, f' {curr}')}"
            if sc.compare_to and sc.delta_npv is not None
            else "—"
        )
        be_rows.append(
            f"<tr><td><strong>{html.escape(sc.label)}</strong></td>"
            f"<td>{_fmt(_finite_opt(be.get('break_even_capex')), 0, f' {curr}')}</td>"
            f"<td>{_fmt(_finite_opt(be.get('break_even_yield_kwh')), 1, ' kWh')}</td>"
            f"<td>{_fmt(_finite_opt(be.get('break_even_pr_pct')), 2, ' %')}</td>"
            f"<td>{cmp_txt}</td></tr>"
        )
    parts: list[str] = []
    if phase_rows:
        p_title = "分阶段月度电价小计" if zh else "Phased Monthly Tariff Subtotals"
        p_cols = (
            ("方案", "阶段", "模式", "起止月份", "月数", "发电量 (kWh)", f"总收益 ({curr})", "综合电价")
            if zh
            else ("Scenario", "Phase", "Mode", "Window", "Months", "Yield (kWh)", f"Gross Benefit ({curr})", "Avg Rate")
        )
        parts.append(
            f"<section class='card'><h2>{p_title}</h2><p><small>{header_sub}</small></p>"
            f"<table><thead><tr>{''.join(f'<th>{c}</th>' for c in p_cols)}</tr></thead>"
            f"<tbody>{''.join(phase_rows)}</tbody></table></section>"
        )
    if period_rows:
        title = "分阶段峰谷电价明细" if zh else "Phased TOU Period Breakdown"
        cols = (("方案", "阶段", "时段", "发电量 (kWh)", "占比 (%)", "综合电价", f"总收益 ({curr})")
                if zh else ("Scenario", "Phase", "Period", "Yield (kWh)", "Share (%)",
                            "Effective Rate", f"Gross Benefit ({curr})"))
        parts.append(
            f"<section class='card'><h2>{title}</h2>"
            f"<table><thead><tr>{''.join(f'<th>{c}</th>' for c in cols)}</tr></thead>"
            f"<tbody>{''.join(period_rows)}</tbody></table></section>"
        )
    if be_rows:
        b_title = "盈亏平衡阈值与基准对比" if zh else "Break-Even Thresholds & Baseline Delta"
        b_cols = (
            ("方案", "保本投资 (CAPEX)", "保本首年发电量", "保本 PR", "相对基准 ΔNPV")
            if zh
            else ("Scenario", "Break-Even CAPEX", "Break-Even Yield", "Break-Even PR", "Baseline ΔNPV")
        )
        parts.append(
            f"<section class='card'><h2>{b_title}</h2>"
            f"<table><thead><tr>{''.join(f'<th>{c}</th>' for c in b_cols)}</tr></thead>"
            f"<tbody>{''.join(be_rows)}</tbody></table></section>"
        )
    eligible_load = [
        (sc.label, summary)
        for sc in model.scenarios
        if sc.eligible_for_headline and sc.gate_status.lower() != "red"
        for summary in (_card_summary(sc, "load_profile_summary"),)
        if isinstance(summary, dict)
    ]
    eligible_demand = [
        (sc.label, summary)
        for sc in model.scenarios
        if sc.eligible_for_headline and sc.gate_status.lower() != "red"
        for summary in (_card_summary(sc, "demand_charge_summary"),)
        if isinstance(summary, dict)
    ]
    parts.append(_summary_card(
        model, language=language,
        title_en="Load Self-Consumption",
        title_zh="负荷自发自用",
        summaries=eligible_load, kind="load-self-consumption",
    ))
    parts.append(_summary_card(
        model, language=language,
        title_en="Demand-Charge Savings",
        title_zh="需量电费节省",
        summaries=eligible_demand, kind="demand-charge-savings",
    ))
    parts.append(_debt_tax_html(model, language=language))
    sensitivity, probabilities = monthly_risk_rows(model)
    parts.append(_risk_table(
        "概率发电与财务指标 (P50 / P75 / P90)" if zh else "Probabilistic Exceedance (P50 / P75 / P90)",
        ("方案", "概率水平", "发电量 (kWh)", "净现值", "内部收益率 (%)", "平准化度电成本", "简单回收期 (年)")
        if zh else ("Scenario", "Level", "Yield (kWh)", "NPV", "IRR (%)", "LCOE", "Simple Payback (yr)"),
        probabilities, (2, 2, 2, 4, 2)))
    parts.append(_risk_table(
        "月度现金流单因素敏感性汇总" if zh else "Monthly Calendar Sensitivity Summary",
        ("方案", "因素", "变动幅度 (±%)", "低值净现值", "基准净现值", "高值净现值", "净现值变动幅度")
        if zh else ("Scenario", "Factor", "Variation (±%)", "Low NPV", "Base NPV", "High NPV", "NPV Swing"),
        sensitivity, (2, 2, 2, 2, 2)))
    return "".join(parts)


def build_sensitivity_figure(primary_sens: dict[str, Any], *, currency: str, t: dict[str, Any]):
    """Build horizontal tornado sensitivity chart for the primary scenario."""
    import plotly.graph_objects as go

    base_npv = float(primary_sens["base"]["npv"])
    s_rows = list(reversed(primary_sens["factors"]))
    lbl_map = t["sens_factor_labels"]
    y_labels = [lbl_map.get(r["factor"], r["factor"]) for r in s_rows]
    low_npvs = [round(float(r["low"]["npv"]), 2) for r in s_rows]
    high_npvs = [round(float(r["high"]["npv"]), 2) for r in s_rows]
    var_pct = primary_sens.get("variation_pct", 15)
    fig_tor = go.Figure()
    fig_tor.add_trace(
        go.Bar(
            name=f"{t['sens_low']} (-{var_pct:g}%)",
            y=y_labels,
            x=[round(v - base_npv, 2) for v in low_npvs],
            base=base_npv,
            customdata=low_npvs,
            orientation="h",
            marker_color="#ef4444",
            opacity=0.85,
            hovertemplate="%{y} (-" + f"{var_pct:g}%): NPV=%{{customdata:,.0f}} ({currency})<extra></extra>",
        )
    )
    fig_tor.add_trace(
        go.Bar(
            name=f"{t['sens_high']} (+{var_pct:g}%)",
            y=y_labels,
            x=[round(v - base_npv, 2) for v in high_npvs],
            base=base_npv,
            customdata=high_npvs,
            orientation="h",
            marker_color="#2563eb",
            opacity=0.85,
            hovertemplate="%{y} (+" + f"{var_pct:g}%): NPV=%{{customdata:,.0f}} ({currency})<extra></extra>",
        )
    )
    fig_tor.add_vline(x=base_npv, line_width=2, line_dash="dash", line_color="#0f172a")
    fig_tor.update_layout(
        barmode="overlay",
        template="plotly_white",
        height=360,
        margin=dict(l=140, r=30, t=30, b=45),
        xaxis_title=f"NPV ({currency})",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
    )
    return fig_tor


def render_bess_selection_banner_html(model: ReportFinancialModel | None, *, language: str) -> str:
    """Clarify when verified BESS recommendation differs from screening best or is withheld."""
    if model is None or model.bess is None:
        return ""
    b = model.bess
    zh = language == "zh"
    if b.withheld:
        reason = html.escape(b.withheld_reason or "unverified")
        msg = (
            f"储能复核推荐已暂缓（原因：{reason}），已屏蔽初筛最佳方案财务明细。"
            if zh
            else f"Verified BESS recommendation withheld ({reason}); screening-only breakdown suppressed."
        )
        return f"<div class='card' style='border-left:4px solid #dc2626;background:#fef2f2;'><strong>BESS:</strong> {msg}</div>"
    if b.differs_from_screening and b.selected_label:
        sel, scr = html.escape(b.selected_label), html.escape(b.screening_best_label or "")
        msg = (
            f"已展示复核推荐方案 <strong>{sel}</strong>（不同于初筛排序第一 {scr}）。"
            if zh
            else f"Showing verified recommendation <strong>{sel}</strong> (differs from screening best {scr})."
        )
        return f"<div class='card' style='border-left:4px solid #2563eb;background:#eff6ff;'><strong>BESS:</strong> {msg}</div>"
    return ""

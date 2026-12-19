"""Scenario comparison and static, evaluator-derived phased calendars."""
from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Font

from pvsyst_auto.contracts.reporting import ReportFinancialModel, ReportFinancialScenario
from pvsyst_auto.workflows._report_finance import monthly_risk_rows, phase_effective_rate
from pvsyst_auto.workflows.excel_report import (
    _CELL_BORDER, _FONT_BOLD, _FONT_SECTION, _LABELS, _auto_fit,
    _set_num, _set_text, _style_header_row,
)


def blocked(sc: ReportFinancialScenario | None) -> bool:
    return sc is None or not sc.eligible_for_headline or sc.gate_status.lower() == "red"


def _model_rows(model, display_ranking):
    # Retain display order but never take unmasked financial values from the ranking.
    lookup = {sc.label: sc for sc in model.scenarios}
    labels = dict.fromkeys(r["label"] for r in display_ranking or () if r["label"] in lookup)
    labels.update(lookup)
    default = model.default_baseline_label or next(iter(labels), None)
    return [
        dict(label=sc.label, blocked=blocked(sc), rank=sc.rank, year1_energy_kwh=sc.annual_yield_kwh,
             capex_total=sc.capex_total, lcoe=sc.lcoe, npv=sc.npv, irr_pct=sc.irr_pct,
             simple_payback_years=sc.simple_payback_years, baseline=sc.compare_to or default,
             delta_npv=sc.delta_npv)
        for sc in labels.values()
    ]


def build_comparison(ws_comp, language, model, display_ranking, gate_blocked=False,
                     bess_optimization=None, parsed_scenarios=None, econ_result=None):
    t = _LABELS[language]
    headers = t["sc_cols"]
    if model is not None:
        headers = headers[:8] + (["NPV 差额", "基准方案"] if language == "zh" else ["NPV Delta", "Baseline"])
    ws_comp.append(headers)
    _style_header_row(ws_comp, 1, len(headers))
    if model is not None:
        ranking_rows = _model_rows(model, display_ranking)
    else:
        ranking_rows = display_ranking if display_ranking is not None else (
            (econ_result or {}).get("ranking") or [
                {"rank": i, "label": s["label"], "year1_energy_kwh": s["stats"]["annual_e_grid_kwh"], "capex_total": s.get("capex_total") or 0.0}
                for i, s in enumerate(parsed_scenarios, start=1)
            ]
        )
    def amount(value):
        if model is not None:
            return value
        return round(float(value), 2) if value is not None else 0.0

    indices = {row["label"]: i for i, row in enumerate(ranking_rows, 2)}
    for idx_c, row in enumerate(ranking_rows, start=2):
        rank_val = row["rank"] if "rank" in row else (idx_c - 1)
        baseline = row.get("baseline") if model is not None else None
        if model is not None:
            _set_text(ws_comp.cell(idx_c, 10), baseline)
        is_blocked = row["blocked"] if model is not None else gate_blocked
        if is_blocked:
            _set_text(ws_comp.cell(row=idx_c, column=1), "BLOCKED").font = Font(name="Calibri", size=10, bold=True, color="991B1B")
            _set_text(ws_comp.cell(row=idx_c, column=2), row["label"]).font = _FONT_BOLD
            _set_num(ws_comp.cell(row=idx_c, column=3), amount(row.get("year1_energy_kwh")), label="year1_energy_kwh", number_format="#,##0.0")
            for bcol in range(4, 10):
                _set_text(ws_comp.cell(row=idx_c, column=bcol), "BLOCKED (Diagnostic Only)").font = Font(name="Calibri", size=9, italic=True, color="991B1B")
        else:
            _set_num(ws_comp.cell(row=idx_c, column=1), rank_val, label=f"ranking[{idx_c - 2}].rank")
            _set_text(ws_comp.cell(row=idx_c, column=2), row["label"]).font = _FONT_BOLD
            _set_num(ws_comp.cell(row=idx_c, column=3), amount(row.get("year1_energy_kwh")), label="year1_energy_kwh", number_format="#,##0.0")
            _set_num(ws_comp.cell(row=idx_c, column=4), amount(row.get("capex_total")), label="capex_total", number_format="#,##0.00")
            _set_num(ws_comp.cell(row=idx_c, column=5), row.get("lcoe"), label="lcoe", number_format="0.0000")
            _set_num(ws_comp.cell(row=idx_c, column=6), row.get("npv"), label="npv", number_format="#,##0.00")
            _set_num(ws_comp.cell(row=idx_c, column=7), row.get("irr_pct"), label="irr_pct", number_format="0.00")
            _set_num(ws_comp.cell(row=idx_c, column=8), row.get("simple_payback_years"), label="simple_payback_years", number_format="0.00")
            base_idx = indices.get(baseline) if model is not None else 2
            delta = ws_comp.cell(idx_c, 9)
            delta.number_format = "#,##0.00"
            if model is not None and model.is_monthly_calendar:
                if baseline and not blocked(model.by_label(baseline)):
                    _set_num(delta, row["delta_npv"], label="delta_npv")
            elif base_idx:
                ref = f"$F${base_idx}"
                delta.value = f'=IF(AND(ISNUMBER(F{idx_c}),ISNUMBER({ref})),F{idx_c}-{ref},"")'
        for cc in range(1, len(headers) + 1):
            ws_comp.cell(row=idx_c, column=cc).border = _CELL_BORDER

    if isinstance(bess_optimization, dict) and bess_optimization.get("candidates"):
        b_start = len(ranking_rows) + 4
        ws_comp.cell(row=b_start - 1, column=1, value=t["bess_sec"]).font = _FONT_SECTION
        for cc, hdr in enumerate(t["bess_cols"], start=1):
            ws_comp.cell(row=b_start, column=cc, value=hdr)
        _style_header_row(ws_comp, b_start, len(t["bess_cols"]))
        for offset, c in enumerate(bess_optimization["candidates"][:10], start=1):
            rr = b_start + offset
            acct = c.get("accounting_breakdown") or {}
            pv_only = acct.get("pvsyst_native_pv_only") or {}
            delta = acct.get("extended_grid_charge_delta") or {}
            _set_text(ws_comp.cell(row=rr, column=1), c.get("label"))
            _set_text(ws_comp.cell(row=rr, column=2), c.get("strategy"))
            _set_num(ws_comp.cell(row=rr, column=3), c.get("bess_kwh"), label=f"bess[{offset}].bess_kwh")
            _set_num(ws_comp.cell(row=rr, column=4), c.get("pcs_kw"), label=f"bess[{offset}].pcs_kw")
            if gate_blocked or (model and model.bess and model.bess.withheld):
                for bcol in range(5, 10):
                    _set_text(ws_comp.cell(row=rr, column=bcol), "BLOCKED (Diagnostic Only)").font = Font(name="Calibri", size=9, italic=True, color="991B1B")
            else:
                _set_num(ws_comp.cell(row=rr, column=5), pv_only.get("year1_gross_benefit", c.get("year1_gross_benefit")), label=f"bess[{offset}].pv_only_benefit", number_format="#,##0.00")
                _set_num(ws_comp.cell(row=rr, column=6), pv_only.get("npv", c.get("npv")), label=f"bess[{offset}].pv_only_npv", number_format="#,##0.00")
                _set_num(ws_comp.cell(row=rr, column=7), delta.get("grid_to_bat_kwh", 0.0), label=f"bess[{offset}].grid_to_bat_kwh", number_format="#,##0.0")
                _set_num(ws_comp.cell(row=rr, column=8), delta.get("incremental_year1_benefit", 0.0), label=f"bess[{offset}].incremental_year1_benefit", number_format="#,##0.00")
                _set_num(ws_comp.cell(row=rr, column=9), c.get("npv"), label=f"bess[{offset}].npv", number_format="#,##0.00")
            for cc in range(1, 10):
                ws_comp.cell(row=rr, column=cc).border = _CELL_BORDER
    ws_comp.freeze_panes = "A2"


def _table(ws, title, model, fields):
    _set_text(ws["A1"], "Evaluator-derived / 评估器静态结果: " + title).font = _FONT_SECTION
    ws.merge_cells("A1:H1")
    meta = model.calendar_meta
    for column, value in enumerate(("commissioning_month", meta.get("commissioning_month"),
                                    "end_month", meta.get("end_month"), "Currency", model.currency), 1):
        _set_text(ws.cell(2, column), value)
    ws.append(fields)
    _style_header_row(ws, 3, len(fields))
    ws.freeze_panes = "B4"


def _record(ws, strings, numbers):
    row = ws.max_row + 1
    for col, value in enumerate(strings, 1):
        _set_text(ws.cell(row, col), value)
    for col, value in enumerate(numbers, len(strings) + 1):
        _set_num(ws.cell(row, col), value, label=ws.cell(3, col).value)


def _load_summary_records(sc: ReportFinancialScenario):
    load = sc.load_profile_summary
    if not isinstance(load, dict) or not load or not any(
        value is not None for value in load.values()
    ):
        return []
    summary = dict(load)
    demand = sc.demand_charge_summary if isinstance(sc.demand_charge_summary, dict) else {}
    for key, value in demand.items():
        if key not in ("phase_breakdown", "phases", "phase_summaries"):
            summary.setdefault(key, value)
    phases = summary.get("phase_breakdown") or summary.get("phases") or summary.get("phase_summaries") or ()
    if not phases and sc.phase_subtotals:
        phases = sc.phase_subtotals
    demand_phases = demand.get("phase_breakdown") or demand.get("phases") or demand.get("phase_summaries") or ()
    if isinstance(phases, dict):
        phases = phases.values()
    if isinstance(demand_phases, dict):
        demand_phases = demand_phases.values()
    demand_by_label = {
        str(row.get("label", row.get("phase", ""))): row
        for row in demand_phases if isinstance(row, dict)
    }
    rows = [(sc.label, "Total", summary)]
    for phase in phases:
        if isinstance(phase, dict):
            merged = dict(phase)
            merged.update(demand_by_label.get(str(phase.get("label", phase.get("phase", ""))), {}))
            rows.append((sc.label, phase.get("label", phase.get("phase", "")), merged))
    return rows


def _write_load_summary(ws, records, model):
    fields = [
        "Scenario", "Phase", "CSV", "Annual load (kWh)",
        "Self-consumed (kWh)", "Exported (kWh)", "Self-consumption (%)",
        "Baseline peak (kW)", "Post-PV peak (kW)", "Demand rate",
        "Demand savings", "Demand savings (%)", "Baseline demand cost",
        "Post-PV demand cost", "Peak reduction (kW)", "Capacity savings",
        "Year-1 baseline demand charge", "Year-1 actual demand charge",
        "Lifetime demand savings", "Max monthly peak reduction (kW)",
        "Average monthly peak reduction (kW)", "Billing mode", "Recommended billing",
        "Capacity rate", "Contract capacity (kVA)", "Annual capacity savings",
        "Baseline capacity charge", "Post-PV capacity charge", "Annual demand-charge savings",
    ]
    _table(ws, "Load self-consumption and demand-charge savings / 负荷自发自用与需量节省", model, fields)
    for scenario, phase, summary in records:
        demand = summary if any(
            key in summary for key in (
                "baseline_peak_kw", "post_pv_peak_kw", "residual_peak_kw",
                "demand_rate_per_kw_month", "rate_per_kw_month",
                "year1_demand_savings", "annual_demand_savings",
                "demand_savings_pct", "billing_mode", "recommended_mode",
                "capacity_rate_per_kva_month", "contract_capacity_kva",
                "capacity_savings", "annual_capacity_savings",
            )
        ) else {}
        strings = (scenario, phase, summary.get("csv_name"))
        numbers = (
            summary.get("annual_load_kwh"),
            summary.get("year1_self_consumed_kwh", summary.get("self_consumed_kwh")),
            summary.get("year1_exported_kwh", summary.get("exported_kwh")),
            summary.get(
                "year1_self_consumption_pct",
                summary.get("self_consumption_pct", summary.get("realized_self_consumption_pct")),
            ),
            demand.get("baseline_peak_kw"),
            demand.get("post_pv_peak_kw", demand.get("residual_peak_kw")),
            demand.get("demand_rate_per_kw_month", demand.get("rate_per_kw_month")),
            demand.get(
                "year1_demand_savings",
                demand.get(
                    "annual_demand_savings",
                    demand.get("annual_demand_charge_savings", demand.get("demand_savings")),
                ),
            ),
            demand.get("demand_savings_pct"),
            demand.get("baseline_demand_cost"),
            demand.get("post_pv_demand_cost", demand.get("post_pv_cost")),
            demand.get("peak_reduction_kw"),
            demand.get("capacity_savings"),
            demand.get("year1_baseline_demand_charge"),
            demand.get("year1_actual_demand_charge"),
            demand.get("lifetime_demand_savings"),
            demand.get("max_monthly_peak_reduction_kw"),
            demand.get("avg_monthly_peak_reduction_kw"),
        )
        _record(ws, strings, numbers)
        row = ws.max_row
        _set_text(ws.cell(row, 22), demand.get("billing_mode"))
        _set_text(ws.cell(row, 23), demand.get("recommended_mode"))
        for col, key in enumerate(("capacity_rate_per_kva_month", "contract_capacity_kva",
                                   "annual_capacity_savings", "baseline_capacity_charge",
                                   "post_pv_capacity_charge", "annual_demand_charge_savings"), 24):
            _set_num(ws.cell(row, col), demand.get(key), label=key)

def _write_debt_tax(ws, model):
    fields = ["Scenario", "Gate", "Financing metric", "Value", "Tax metric", "Value"]
    _table(ws, "Debt and tax summaries / 融资与税务摘要", model, fields)
    for sc in model.scenarios:
        fitems = [(k, v) for k, v in (sc.financing_summary or {}).items()
                  if not isinstance(v, (dict, list, tuple)) and v is not None]
        titems = [(k, v) for k, v in (sc.tax_summary or {}).items()
                  if not isinstance(v, (dict, list, tuple)) and v is not None]
        count = max(len(fitems), len(titems), 1)
        for i in range(count):
            row = ws.max_row + 1
            _set_text(ws.cell(row, 1), sc.label)
            _set_text(ws.cell(row, 2), "BLOCKED" if blocked(sc) else sc.gate_status)
            if blocked(sc):
                for col in range(3, 7):
                    _set_text(ws.cell(row, col), "BLOCKED (Diagnostic Only)")
                continue
            fk, fv = fitems[i] if i < len(fitems) else ("", None)
            tk, tv = titems[i] if i < len(titems) else ("", None)
            _set_text(ws.cell(row, 3), fk)
            _set_num(ws.cell(row, 4), fv, label=f"financing.{fk}") if isinstance(fv, (int, float)) and not isinstance(fv, bool) else _set_text(ws.cell(row, 4), fv)
            _set_text(ws.cell(row, 5), tk)
            _set_num(ws.cell(row, 6), tv, label=f"tax.{tk}") if isinstance(tv, (int, float)) and not isinstance(tv, bool) else _set_text(ws.cell(row, 6), tv)

def monthly_workbook(output_path, language, model: ReportFinancialModel, display_ranking, warnings):
    wb = Workbook()
    monthly = wb.active
    monthly.title = "Monthly_Schedule"
    phases = wb.create_sheet("Phase_Subtotals")
    eligible = [sc for sc in model.scenarios if not blocked(sc)]
    monthly_rates = any(r.get("effective_tariff") is not None for sc in eligible for r in sc.monthly_cashflows)
    monthly_demand = any(r.get("demand_savings") is not None for sc in eligible for r in sc.monthly_cashflows)
    periods = None
    if any(p.get("tou_period_summary") for sc in eligible for p in sc.phase_subtotals):
        periods = wb.create_sheet("TOU_Periods")
        _table(periods, "Phased TOU period breakdown / 分阶段峰谷电价明细", model,
               ["Scenario", "Phase", "Period", "Yield (kWh)", "Share (%)", "Effective rate", "Revenue"])
    load_records = [
        record
        for sc in eligible
        for record in _load_summary_records(sc)
    ]
    load_sheet = None
    if load_records:
        load_sheet = wb.create_sheet("Load_Self_Consumption")
        _write_load_summary(load_sheet, load_records, model)
    if any(sc.financing_summary or sc.tax_summary for sc in model.scenarios):
        _write_debt_tax(wb.create_sheet("Debt_And_Tax"), model)
    thresholds = wb.create_sheet("Break_Even")
    build_comparison(wb.create_sheet("Scenario_Compare"), language, model, display_ranking)
    _table(monthly, "Monthly schedule / 月度现金流", model, [
        "Scenario", "Calendar month", "Phase", "Yield (kWh)", "Revenue", "OPEX", "Net cashflow",
        "Cumulative cashflow", "Discounted cashflow", "Cumulative discounted cashflow",
        *(["Effective rate"] if monthly_rates else []),
        *(["Demand savings"] if monthly_demand else []),
    ])
    _table(phases, "Phase subtotals / 阶段小计", model, [
        "Scenario", "Phase", "Mode", "Start month", "End month", "Months", "Yield (kWh)", "Revenue", "Effective rate",
    ])
    _table(thresholds, "Break-even thresholds / 盈亏平衡", model, [
        "Scenario", "Gate", "Break-even CAPEX", "Break-even yield (kWh)", "Break-even PR (%)",
    ])
    for sc in eligible:
        for r in sc.monthly_cashflows:
            _record(monthly, (sc.label, r.get("calendar_month"), r.get("phase")), (
                r.get("energy_kwh"), r.get("gross_benefit"), r.get("opex"), r.get("net_cashflow"),
                r.get("cumulative_cashflow"), r.get("discounted_cashflow"), r.get("cumulative_discounted_cashflow"),
                *((r.get("effective_tariff"),) if monthly_rates else ()),
                *((r.get("demand_savings"),) if monthly_demand else ()),
            ))
        for p in sc.phase_subtotals:
            _record(phases, (sc.label, p.get("label"), p.get("mode"), p.get("start_month"), p.get("end_month")),
                    (p.get("months"), p.get("energy_kwh"), p.get("gross_benefit"), phase_effective_rate(p)))
            for item in p.get("tou_period_summary") or ():
                _record(periods, (sc.label, p.get("label"), item.get("name")),
                        (item.get("energy_kwh"), item.get("share_pct"),
                         item.get("effective_rate"), item.get("gross_benefit")))
    for sc in model.scenarios:
        values = sc.break_even
        _record(thresholds, (sc.label, "BLOCKED" if blocked(sc) else sc.gate_status),
                () if blocked(sc) else [values.get("break_even_" + k, values.get(k))
                                        for k in ("capex", "yield_kwh", "pr_pct")])
    for warning in dict.fromkeys([*model.warnings, *(warnings or ())]):
        _set_text(thresholds.cell(thresholds.max_row + 1, 1), warning)
    sensitivity, probabilities = monthly_risk_rows(model)
    for name, rows, columns in (
        ("Sensitivity", sensitivity, ["Scenario", "Factor", "Variation (%)", "Low NPV", "Base NPV",
                                      "High NPV", "NPV Swing"]),
        ("P50_P90", probabilities, ["Scenario", "Level", "Yield (kWh)", "NPV", "IRR (%)", "LCOE",
                                    "Simple payback (yr)"]),
    ):
        if rows:
            ws = wb.create_sheet(name)
            _table(ws, name, model, columns)
            for row in rows:
                _record(ws, row[:2], row[2:])
    for ws in wb:
        _auto_fit(ws, min_width=18)
    wb.save(output_path)
    return dict(excel_report_path=str(output_path), excel_report_name=output_path.name,
                excel_bytes=output_path.stat().st_size, excel_sheets=wb.sheetnames)

"""Live-formula bilingual (zh/en) Excel (.xlsx) financial & energy workbook generator (openpyxl)."""
from __future__ import annotations

import contextlib
import errno
import math
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from typing import Any
from weakref import WeakValueDictionary

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

_DIR_LOCKS = WeakValueDictionary()
_DIR_GUARD = threading.Lock()


def _dir_lock(path: Path):
    key = path.resolve()
    with _DIR_GUARD:
        return _DIR_LOCKS.setdefault(key, threading.Lock())


def _set_text(cell, value: Any) -> Any:
    """Write caller/external text with explicit string data_type so leading '=' never becomes a formula."""
    cell.value = "" if value is None else str(value)
    cell.data_type = "s"
    return cell


def _set_num(cell, value: Any, *, label: str = "value", number_format: str | None = None) -> Any:
    """Validate an optional numeric value before writing to prevent caller-injected Excel formulas."""
    if value is None:
        cell.value = None
    elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be a finite number or null, got {value!r}")
    else:
        cell.value = value
    if number_format:
        cell.number_format = number_format
    return cell


def _tiered_opex_formula(
    yr: int,
    row_idx: int,
    *,
    tiers: list[dict[str, Any]],
    bopex_ref: str,
    o_esc_ref: str,
    dc_kw_ref: str,
    capex_ref: str,
    life_ref: str,
) -> str:
    """Build a live Excel OPEX formula for year `yr` matching _resolve_year_opex rules."""
    esc = f"POWER(1+{o_esc_ref},A{row_idx}-1)"
    base_expr: str | None = None
    extra_parts: list[str] = []
    for tier in tiers:
        if not (int(tier["start_year"]) <= yr <= int(tier["end_year"])):
            continue
        t_esc = esc if tier.get("escalate") else "1"
        has_base = any(tier.get(k) is not None for k in ("annual_opex", "opex_per_kw_year", "opex_pct_capex"))
        if has_base:
            parts: list[str] = []
            if tier.get("annual_opex") is not None:
                parts.append(str(float(tier["annual_opex"])))
            if tier.get("opex_per_kw_year") is not None and float(tier["opex_per_kw_year"]) > 0.0:
                parts.append(f"{dc_kw_ref}*{float(tier['opex_per_kw_year'])}")
            if tier.get("opex_pct_capex") is not None and float(tier["opex_pct_capex"]) > 0.0:
                parts.append(f"{capex_ref}*{float(tier['opex_pct_capex']) / 100.0}")
            core = "+".join(parts) or "0"
            base_expr = f"({core})*{t_esc}" if t_esc != "1" else f"({core})"
        if tier.get("extra_annual_opex") is not None:
            e_val = float(tier["extra_annual_opex"])
            extra_parts.append(f"{e_val}*{t_esc}" if t_esc != "1" else str(e_val))
    full_base = base_expr if base_expr is not None else f"{bopex_ref}*{esc}"
    combined = "+".join([full_base, *extra_parts])
    return f"=IF(A{row_idx}<={life_ref},{combined},0)"

_HEADER_FILL = PatternFill("solid", fgColor="1E3A8A")
_SUBHEADER_FILL = PatternFill("solid", fgColor="F1F5F9")
_ACCENT_FILL = PatternFill("solid", fgColor="DBEAFE")
_THIN_SIDE = Side(style="thin", color="CBD5E1")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_FONT_HEADER = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_FONT_SECTION = Font(name="Calibri", size=12, bold=True, color="0F172A")
_FONT_INPUT = Font(name="Calibri", size=10, bold=False, color="0000FF")
_FONT_BODY = Font(name="Calibri", size=10, color="0F172A")
_FONT_BOLD = Font(name="Calibri", size=10, bold=True, color="0F172A")

_LABELS = {
    "zh": {
        "title": "PVsyst 光伏工程财务与能量测算底稿",
        "sheets": ("Assumptions", "Cashflow", "Monthly_Energy", "Scenario_Compare", "Sensitivity"),
        "param": "核心参数", "value": "数值", "unit": "单位", "note": "说明",
        "editable_note": "蓝字单元格为可调输入假设，修改后全表活公式自动联动重算",
        "primary_scenario": "主展示方案", "currency": "币种", "dc_kw": "直流装机容量",
        "life": "运营期年限", "disc": "项目折现率", "deg1": "首年衰减率", "deg_ann": "次年起年均衰减率",
        "t_esc": "电价年上涨率", "o_esc": "运维年通胀率", "e1_raw": "首年基准发电量（衰减前）",
        "eben_raw": "首年电能量收益（衰减前）", "dsav": "首年需量电费节省", "capex": "初始总投资 CAPEX",
        "upfront": "前置一次性费用", "bopex": "基准年运维费用 OPEX", "salv": "期末残值率",
        "eq_ratio": "资本金比例", "debt_p": "融资贷款本金", "eq_inv": "资本金初始投入",
        "tenor": "贷款期限", "grace": "宽限期", "loan_r": "贷款年利率", "eq_disc": "资本金折现率",
        "vat_flag": "启用增值税", "vat_r": "销项增值税率", "vat_inc": "电价含增值税",
        "vat_surtax_r": "附加税费率", "vat_opex_r": "运维进项税率", "vat_capex_share": "CAPEX可抵扣占比",
        "vat_init": "初始进项留抵税额", "cit_flag": "启用所得税", "cit_r": "所得税税率",
        "cit_exempt": "所得税免税期", "cit_half": "所得税减半期", "dep_years": "税法折旧年限",
        "dep_res": "税法残值率", "loss_carry": "亏损结转年限", "dep_base": "固定资产折旧基数", "ann_dep": "年折旧额",
        "net_grid_e": "PVsyst 净上网电量 (net_grid_energy_kwh)", "gross_exp_e": "正向出口电量 (gross_export_kwh)", "night_aux_e": "夜间变压器空载/厂用耗电 (night_auxiliary_import_kwh)",
        "sens_snapshot_note": "说明：敏感性分析为导出时刻按初始假设计算的静态快照；修改 Assumptions 后请重新生成报告以更新边界。",
        "kpi_block": "关键财务 KPI 汇总（全活公式）",
        "kpi_npv": "项目净现值 NPV", "kpi_irr": "项目 IRR (%)", "kpi_lcoe": "度电成本 LCOE",
        "kpi_life_e": "全生命周期总发电量", "kpi_eq_npv": "资本金 NPV", "kpi_eq_irr": "资本金 IRR (%)",
        "kpi_dscr": "最低偿债备付率 Min DSCR", "kpi_llcr": "贷款期内偿债覆盖率 LLCR",
        "cf_cols": [
            "年份", "衰减保留率", "年发电量 (kWh)", "总收益", "运维 OPEX", "电池/设备更换",
            "期末残值回收", "税金合计 (VAT+CIT)", "项目净现金流", "折现现金流",
            "累计名义现金流", "累计折现现金流", "年初贷款余额", "贷款利息", "贷款还本",
            "还本付息总额", "资本金净现金流", "DSCR",
            "不含税收入", "销项增值税", "运维进项税", "不含税运维", "期初留抵税额", "期末留抵税额",
            "应交增值税", "增值税附加", "税法折旧", "项目当期亏损", "项目期末未补亏损", "项目所得税",
            "资本金当期亏损", "资本金期末未补亏损", "资本金所得税", "税后可供偿债现金流", "贷期内偿债现金流", "有效设备更换",
        ],
        "months": ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"],
        "m_cols": ["月份", "发电量 (kWh)", "PR (%)", "自发自用 (kWh)", "余电上网 (kWh)", "电网购电 (kWh)", "基准最大需量 (kW)", "实际最大需量 (kW)", "需量削峰降幅 (kW)"],
        "m_total": "全年合计 / 均值",
        "sc_cols": ["排名", "方案名称", "首年发电 (kWh)", "总投资 CAPEX", "LCOE", "NPV", "IRR (%)", "静态回收期 (年)", "相对第1名 NPV 差额"],
        "bess_sec": "光储容量寻优 & 原生纯光充 vs 扩展谷电套利双口径拆分",
        "bess_cols": ["方案标签", "策略", "BESS (kWh)", "PCS (kW)", "纯光充基准收益", "纯光充基准 NPV", "扩展谷电电网充电(kWh)", "电网充电增收", "综合合计 NPV"],
        "sens_cols": ["敏感性因子", "波动幅度", "下调情景 NPV", "基准 NPV", "上调情景 NPV", "下调偏离", "上调偏离", "极差振幅"],
        "factors": {"tariff": "电价水平", "capex": "初始投资 CAPEX", "yield": "年发电量", "degradation": "衰减率"},
    },
    "en": {
        "title": "PVsyst PV & BESS Live-Formula Financial Model",
        "sheets": ("Assumptions", "Cashflow", "Monthly_Energy", "Scenario_Compare", "Sensitivity"),
        "param": "Assumption", "value": "Value", "unit": "Unit", "note": "Notes",
        "editable_note": "Blue cells are editable model inputs driving all downstream Excel formulas",
        "primary_scenario": "Primary Scenario", "currency": "Currency", "dc_kw": "Installed DC Power",
        "life": "Project Life", "disc": "Project Discount Rate", "deg1": "Year-1 Degradation", "deg_ann": "Annual Degradation",
        "t_esc": "Tariff Escalation", "o_esc": "OPEX Escalation", "e1_raw": "Year-1 Energy (Pre-Degrad.)",
        "eben_raw": "Year-1 Energy Benefit (Pre-Degrad.)", "dsav": "Year-1 Demand Savings", "capex": "Total CAPEX",
        "upfront": "Upfront OPEX", "bopex": "Base Annual OPEX", "salv": "Salvage Value Rate",
        "eq_ratio": "Equity Ratio", "debt_p": "Debt Principal", "eq_inv": "Initial Equity Outflow",
        "tenor": "Loan Tenor", "grace": "Grace Period", "loan_r": "Loan Interest Rate", "eq_disc": "Equity Discount Rate",
        "vat_flag": "VAT Enabled (1/0)", "vat_r": "Output VAT Rate", "vat_inc": "Tariff Includes VAT (1/0)",
        "vat_surtax_r": "VAT Surtax Rate", "vat_opex_r": "OPEX Input VAT Rate", "vat_capex_share": "Deductible CAPEX Share",
        "vat_init": "Initial Input VAT Credit", "cit_flag": "CIT Enabled (1/0)", "cit_r": "CIT Rate",
        "cit_exempt": "CIT Exempt Years", "cit_half": "CIT Half-Rate Years", "dep_years": "Tax Depreciation Life",
        "dep_res": "Tax Residual Rate", "loss_carry": "Loss Carryforward Years", "dep_base": "Depreciable Base", "ann_dep": "Annual Tax Depreciation",
        "net_grid_e": "PVsyst Net Grid Energy (net_grid_energy_kwh)", "gross_exp_e": "Gross Positive Export (gross_export_kwh)", "night_aux_e": "Night Auxiliary / No-Load Import (night_auxiliary_import_kwh)",
        "sens_snapshot_note": "Note: Sensitivity rows reflect an export-time snapshot evaluated at initial assumptions; regenerate report to refresh bounds.",
        "kpi_block": "Financial KPI Summary (Live Formulas)",
        "kpi_npv": "Project NPV", "kpi_irr": "Project IRR", "kpi_lcoe": "LCOE",
        "kpi_life_e": "Lifetime Generation", "kpi_eq_npv": "Equity NPV", "kpi_eq_irr": "Equity IRR",
        "kpi_dscr": "Min DSCR", "kpi_llcr": "LLCR",
        "cf_cols": [
            "Year", "Degrad. Factor", "Energy (kWh)", "Gross Benefit", "OPEX", "Replacement",
            "Salvage Value", "Total Taxes", "Net Project CF", "Discounted CF",
            "Cum. Nominal CF", "Cum. Discounted CF", "Beg. Debt Bal.", "Debt Interest", "Debt Principal",
            "Debt Service", "Equity Net CF", "DSCR",
            "Rev ex-VAT", "Output VAT", "OPEX In VAT", "OPEX ex-VAT", "VAT Credit Beg", "VAT Credit End",
            "VAT Payable", "VAT Surtax", "Depreciation", "Proj Loss Created", "Proj Loss End", "Proj CIT",
            "Eq Loss Created", "Eq Loss End", "Eq CIT", "CFADS (Post-Tax)", "LLCR CFADS", "Active Repl.",
        ],
        "months": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
        "m_cols": ["Month", "PV Yield (kWh)", "PR (%)", "Self-Consumed (kWh)", "Exported (kWh)", "Grid Import (kWh)", "Baseline Peak (kW)", "Actual Peak (kW)", "Peak Shaved (kW)"],
        "m_total": "Annual Total / Avg",
        "sc_cols": ["Rank", "Scenario", "Year-1 Yield (kWh)", "Total CAPEX", "LCOE", "NPV", "IRR (%)", "Simple Payback (yr)", "NPV Delta vs #1"],
        "bess_sec": "PV+BESS Sizing & PVsyst Native PV-Only vs Extended Grid-Charge Breakdown",
        "bess_cols": ["Candidate", "Strategy", "BESS (kWh)", "PCS (kW)", "PV-Only Benefit", "PV-Only NPV", "Grid Charge (kWh)", "Grid-Charge Delta", "Combined NPV"],
        "sens_cols": ["Factor", "Variation", "Low NPV", "Base NPV", "High NPV", "Low Delta", "High Delta", "NPV Swing"],
        "factors": {"tariff": "Tariff Level", "capex": "Initial CAPEX", "yield": "Annual Yield", "degradation": "Degradation Rate"},
    },
}


def _style_header_row(ws, row_idx: int, col_count: int) -> None:
    ws.row_dimensions[row_idx].height = 24
    for c in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=c)
        cell.fill = _HEADER_FILL
        cell.font = _FONT_HEADER
        cell.border = _CELL_BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _auto_fit(ws, min_width: int = 12, max_width: int = 38) -> None:
    for col in ws.columns:
        max_len = 0
        letter = get_column_letter(col[0].column)
        for cell in col:
            val = "" if cell.value is None else str(cell.value)
            if val.startswith("="):
                val = "12,345,678.90"
            max_len = max(max_len, len(val))
        ws.column_dimensions[letter].width = max(min_width, min(max_width, max_len + 4))


def generate_excel_workbook(
    *,
    output_path: Path,
    title: str,
    language: str,
    parsed_scenarios: list[dict[str, Any]],
    primary: dict[str, Any],
    econ_result: dict[str, Any] | None,
    financial: dict[str, Any] | None,
    bess_optimization: dict[str, Any] | None = None,
    display_ranking: list[dict[str, Any]] | None = None,
    report_warnings: list[str] | None = None,
    verification_gate: dict[str, Any] | None = None, electrical_bom: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and save a 5-sheet live-formula .xlsx financial & engineering workbook."""
    t = _LABELS[language]
    wb = Workbook()
    ws_assump = wb.active
    ws_assump.title = t["sheets"][0]
    ws_cf = wb.create_sheet(t["sheets"][1])
    ws_month = wb.create_sheet(t["sheets"][2])
    ws_comp = wb.create_sheet(t["sheets"][3])
    ws_sens = wb.create_sheet(t["sheets"][4])

    fin_cfg = dict(financial or {})
    econ_scenarios = {s["label"]: s for s in ((econ_result or {}).get("scenarios") or ())}
    prim_econ = econ_scenarios.get(primary["label"]) or (next(iter(econ_scenarios.values()), None))
    prim_fin = (prim_econ or {}).get("financials") or {}
    sched = prim_fin.get("cashflow_schedule") or []
    curr = (econ_result or {}).get("currency") or fin_cfg.get("currency") or "CNY"
    life = int(fin_cfg.get("project_life_years") or len(sched) or 25)
    disc_pct = float(fin_cfg.get("discount_rate_pct", (econ_result or {}).get("discount_rate_pct", 6.0)))
    deg1_pct = float(fin_cfg.get("first_year_degradation_pct", 1.0))
    deg_ann_pct = float(fin_cfg.get("annual_degradation_pct", 0.4))
    t_esc_pct = float(fin_cfg.get("tariff_escalation_pct", 0.0))
    o_esc_pct = float(fin_cfg.get("opex_escalation_pct", 2.0))
    salv_pct = float(fin_cfg.get("salvage_value_pct", 0.0))
    upfront_opex = float(fin_cfg.get("upfront_opex", prim_fin.get("upfront_opex", 0.0)) or 0.0)
    capex_total = float(prim_fin["capex_total"] if prim_fin.get("capex_total") is not None else (primary.get("capex_total") or 0.0))
    y1_e_raw = float((prim_econ or {}).get("year1_energy_kwh") or primary["stats"]["annual_e_grid_kwh"] or 0.0)
    y1_dsav = float(prim_fin.get("year1_demand_savings") or 0.0)
    custom_deg = bool(prim_econ and prim_econ.get("degradation_source") == "ageing_curve")
    if custom_deg and sched and float(sched[0].get("degradation_factor") or 0.0) > 0.0:
        y1_eben_raw = float(prim_fin.get("year1_energy_benefit") or 0.0) / float(sched[0]["degradation_factor"])
    elif not custom_deg and (1.0 - deg1_pct / 100.0) > 0.0:
        y1_eben_raw = float(prim_fin.get("year1_energy_benefit") or 0.0) / (1.0 - deg1_pct / 100.0)
    else:
        y1_eben_raw = float(prim_fin.get("year1_energy_benefit") or 0.0)
    base_opex = float(
        prim_fin["base_annual_opex"]
        if prim_fin.get("base_annual_opex") is not None
        else (prim_fin.get("year1_opex") or 0.0)
    )

    fin_loan = prim_fin.get("financing_summary") or fin_cfg.get("financing") or {}
    has_financing = bool(prim_fin.get("financing_summary") or fin_cfg.get("financing"))
    eq_ratio_pct = float(fin_loan["equity_ratio_pct"] if fin_loan.get("equity_ratio_pct") is not None else 100.0)
    loan_tenor = (int(fin_loan["loan_tenor_years"]) if fin_loan.get("loan_tenor_years") is not None else 15) if has_financing else 0
    loan_grace = (int(fin_loan["loan_grace_years"]) if fin_loan.get("loan_grace_years") is not None else 0) if has_financing else 0
    loan_r_pct = (float(fin_loan["loan_interest_rate_pct"]) if fin_loan.get("loan_interest_rate_pct") is not None else 0.0) if has_financing else 0.0
    eq_disc_pct = float(fin_loan["equity_discount_rate_pct"]) if fin_loan.get("equity_discount_rate_pct") is not None else disc_pct
    repay_method = str(fin_loan.get("repayment_method") or "equal_principal")
    has_opex_tiers = bool(fin_cfg.get("opex_tiers"))

    vat_cfg = fin_cfg.get("vat") or {}
    has_vat = bool(fin_cfg.get("vat"))
    vat_r = (float(vat_cfg["rate_pct"] if vat_cfg.get("rate_pct") is not None else 0.0) / 100.0) if has_vat else 0.0
    vat_inc = 1 if (vat_cfg.get("tariff_includes_vat") is not False) else 0
    vat_surtax_r = (float(vat_cfg["surtax_pct"] if vat_cfg.get("surtax_pct") is not None else 0.0) / 100.0) if has_vat else 0.0
    vat_opex_r = (float(vat_cfg["opex_input_vat_pct"] if vat_cfg.get("opex_input_vat_pct") is not None else 0.0) / 100.0) if has_vat else 0.0
    fixed_vat_credit = float(vat_cfg["input_vat_credit"]) if (has_vat and vat_cfg.get("input_vat_credit") is not None) else None
    deduct_share = float(vat_cfg["deductible_capex_share"]) if (has_vat and vat_cfg.get("deductible_capex_share") is not None) else 0.0

    cit_cfg = fin_cfg.get("cit") or {}
    has_cit = bool(fin_cfg.get("cit"))
    cit_r = (float(cit_cfg["rate_pct"] if cit_cfg.get("rate_pct") is not None else 0.0) / 100.0) if has_cit else 0.0
    cit_exempt = (int(cit_cfg["exempt_years"]) if cit_cfg.get("exempt_years") is not None else 0) if has_cit else 0
    cit_half = (int(cit_cfg["half_rate_years"]) if cit_cfg.get("half_rate_years") is not None else 0) if has_cit else 0
    dep_years = (int(cit_cfg["depreciation_years"]) if cit_cfg.get("depreciation_years") is not None else life) if has_cit else life
    dep_res = (float(cit_cfg["residual_value_pct"] if cit_cfg.get("residual_value_pct") is not None else 0.0) / 100.0) if has_cit else 0.0
    loss_carry = (int(cit_cfg["loss_carryforward_years"]) if cit_cfg.get("loss_carryforward_years") is not None else 5) if has_cit else 0

    # --- Sheet 1: Assumptions ---
    _set_text(ws_assump["A1"], title or t["title"]).font = _FONT_SECTION
    _set_text(ws_assump["A2"], t["editable_note"]).font = Font(name="Calibri", size=9, italic=True, color="0000FF")
    ws_assump.append([t["param"], t["value"], t["unit"], t["note"]])
    _style_header_row(ws_assump, 3, 4)

    cells: dict[str, str] = {}
    assump_rows = [
        ("label", t["primary_scenario"], primary["label"], "-", "", False, None),
        ("curr", t["currency"], curr, "-", "", False, None),
        ("dc_kw", t["dc_kw"], float(primary.get("installed_dc_kw") or 0.0), "kWp", "", True, "#,##0.00"),
        ("life", t["life"], life, "yr", f"Max live horizon {life} yr", True, "0"),
        ("disc", t["disc"], disc_pct / 100.0, "%", "", True, "0.00%"),
        ("deg1", t["deg1"], deg1_pct / 100.0, "%", "", True, "0.00%"),
        ("deg_ann", t["deg_ann"], deg_ann_pct / 100.0, "%", "", True, "0.00%"),
        ("t_esc", t["t_esc"], t_esc_pct / 100.0, "%", "", True, "0.00%"),
        ("o_esc", t["o_esc"], o_esc_pct / 100.0, "%", "", True, "0.00%"),
        ("e1", t["e1_raw"], round(y1_e_raw, 4), "kWh", "", True, "#,##0.0"),
        ("eben", t["eben_raw"], round(y1_eben_raw, 4), curr, "", True, "#,##0.00"),
        ("dsav", t["dsav"], round(y1_dsav, 4), curr, "", True, "#,##0.00"),
        ("capex", t["capex"], round(capex_total, 2), curr, "", True, "#,##0.00"),
        ("upfront", t["upfront"], round(upfront_opex, 2), curr, "", True, "#,##0.00"),
        ("bopex", t["bopex"], round(base_opex, 4), f"{curr}/yr", "", True, "#,##0.00"),
        ("salv", t["salv"], salv_pct / 100.0, "%", "", True, "0.00%"),
        ("eq_ratio", t["eq_ratio"], eq_ratio_pct / 100.0, "%", "", True, "0.00%"),
        ("debt_p", t["debt_p"], None, curr, "=capex*(1-eq)", False, "#,##0.00"),
        ("eq_inv", t["eq_inv"], None, curr, "=capex*eq+upfront", False, "#,##0.00"),
        ("tenor", t["tenor"], loan_tenor, "yr", f"Max live tenor {life} yr", True, "0"),
        ("grace", t["grace"], loan_grace, "yr", "", True, "0"),
        ("loan_r", t["loan_r"], loan_r_pct / 100.0, "%", "", True, "0.00%"),
        ("eq_disc", t["eq_disc"], eq_disc_pct / 100.0, "%", "", True, "0.00%"),
        ("vat_flag", t["vat_flag"], 1 if has_vat else 0, "-", "", True, "0"),
        ("vat_r", t["vat_r"], vat_r, "%", "", True, "0.00%"),
        ("vat_inc", t["vat_inc"], vat_inc, "-", "", True, "0"),
        ("vat_surtax_r", t["vat_surtax_r"], vat_surtax_r, "%", "", True, "0.00%"),
        ("vat_opex_r", t["vat_opex_r"], vat_opex_r, "%", "", True, "0.00%"),
        ("vat_capex_share", t["vat_capex_share"], deduct_share, "-", "", fixed_vat_credit is None, "0.00%"),
        ("vat_init", t["vat_init"], round(fixed_vat_credit, 2) if fixed_vat_credit is not None else None, curr, "=Formula" if fixed_vat_credit is None else "Fixed", fixed_vat_credit is not None, "#,##0.00"),
        ("cit_flag", t["cit_flag"], 1 if has_cit else 0, "-", "", True, "0"),
        ("cit_r", t["cit_r"], cit_r, "%", "", True, "0.00%"),
        ("cit_exempt", t["cit_exempt"], cit_exempt, "yr", "", True, "0"),
        ("cit_half", t["cit_half"], cit_half, "yr", "", True, "0"),
        ("dep_years", t["dep_years"], dep_years, "yr", "", True, "0"),
        ("dep_res", t["dep_res"], dep_res, "%", "", True, "0.00%"),
        ("loss_carry", t["loss_carry"], loss_carry, "yr", "", True, "0"),
        ("dep_base", t["dep_base"], None, curr, "=Formula", False, "#,##0.00"),
        ("ann_dep", t["ann_dep"], None, curr, "=Formula", False, "#,##0.00"),
    ]
    for idx_r, (key, pname, val, unit, fml, editable, nfmt) in enumerate(assump_rows, start=4):
        cells[key] = f"Assumptions!$B${idx_r}"
    for idx_r, (key, pname, val, unit, fml, editable, nfmt) in enumerate(assump_rows, start=4):
        ws_assump.cell(row=idx_r, column=1, value=pname).font = _FONT_BODY
        c_val = ws_assump.cell(row=idx_r, column=2)
        loc = lambda k: cells[k].split("!")[-1]
        if key == "debt_p":
            c_val.value = f"={loc('capex')}*(1-{loc('eq_ratio')})"
            c_val.font = _FONT_BOLD
        elif key == "eq_inv":
            c_val.value = f"={loc('capex')}*{loc('eq_ratio')}+{loc('upfront')}"
            c_val.font = _FONT_BOLD
        elif key == "vat_init" and fixed_vat_credit is None:
            c_val.value = f"=IF(AND({loc('vat_flag')}=1,{loc('vat_r')}>0),{loc('capex')}*{loc('vat_capex_share')}*({loc('vat_r')}/(1+{loc('vat_r')})),0)"
            c_val.font = _FONT_BOLD
        elif key == "dep_base":
            c_val.value = f"=MAX(0,{loc('capex')}-{loc('vat_init')})"
            c_val.font = _FONT_BOLD
        elif key == "ann_dep":
            c_val.value = f"=IF(AND({loc('cit_flag')}=1,{loc('dep_years')}>0),{loc('dep_base')}*(1-{loc('dep_res')})/{loc('dep_years')},0)"
            c_val.font = _FONT_BOLD
        elif isinstance(val, str):
            _set_text(c_val, val).font = _FONT_INPUT if editable else _FONT_BODY
        else:
            c_val.value = val
            c_val.font = _FONT_INPUT if editable else _FONT_BODY
        if nfmt:
            c_val.number_format = nfmt
        _set_text(ws_assump.cell(row=idx_r, column=3), unit).font = _FONT_BODY
        _set_text(ws_assump.cell(row=idx_r, column=4), fml if not fml.startswith("=") else "Formula").font = _FONT_BODY
        for cc in range(1, 5):
            ws_assump.cell(row=idx_r, column=cc).border = _CELL_BORDER
    ws_assump.freeze_panes = "A4"

    next_extra_r = len(assump_rows) + 5
    if isinstance(verification_gate, dict):
        gate_r = next_extra_r
        tier = str(verification_gate.get("confidence_tier") or "")
        verdict = str(verification_gate.get("verdict_zh" if language == "zh" else "verdict_en") or "")
        _set_text(ws_assump.cell(row=gate_r, column=1), "Conclusion Confidence Gate").font = _FONT_SECTION
        _set_text(ws_assump.cell(row=gate_r, column=2), tier).font = Font(
            name="Calibri", size=10, bold=True,
            color="991B1B" if tier == "blocked_diagnostic_only" else ("92400E" if tier == "preliminary_with_assumptions" else "166534"),
        )
        _set_text(ws_assump.cell(row=gate_r + 1, column=1), "Verdict").font = _FONT_BOLD
        _set_text(ws_assump.cell(row=gate_r + 1, column=2), verdict).font = _FONT_BODY
        disclosures = list(verification_gate.get("assumptions_disclosure") or ())
        for a_i, assump_txt in enumerate(disclosures, start=2):
            _set_text(ws_assump.cell(row=gate_r + a_i, column=1), f"Assumption #{a_i - 1}").font = _FONT_BODY
            _set_text(ws_assump.cell(row=gate_r + a_i, column=2), str(assump_txt)).font = _FONT_BODY
        next_extra_r = gate_r + 2 + len(disclosures) + 1
    prim_esum = ((prim_econ or {}).get("settlement") or {}).get("energy_summary") or {}
    if prim_esum.get("net_grid_energy_kwh") is not None:
        esum_rows = [
            (t["net_grid_e"], round(float(prim_esum["net_grid_energy_kwh"]), 2), "kWh", "Signed grid energy balance (PVsyst CSV/PDF net)"),
            (t["gross_exp_e"], round(float(prim_esum["gross_export_kwh"]), 2), "kWh", "Positive E_Grid/EToGrid export only"),
            (t["night_aux_e"], round(float(prim_esum["night_auxiliary_import_kwh"]), 2), "kWh", "Night transformer iron / auxiliary draw (E_Grid < 0)"),
        ]
        for off, (ename, eval_n, eunit, enote) in enumerate(esum_rows):
            rr = next_extra_r + off
            ws_assump.cell(row=rr, column=1, value=ename).font = _FONT_BODY
            cv = ws_assump.cell(row=rr, column=2, value=eval_n)
            cv.font = _FONT_BODY
            cv.number_format = "#,##0.0"
            _set_text(ws_assump.cell(row=rr, column=3), eunit).font = _FONT_BODY
            _set_text(ws_assump.cell(row=rr, column=4), enote).font = _FONT_BODY
            for cc in range(1, 5):
                ws_assump.cell(row=rr, column=cc).border = _CELL_BORDER

    # --- Sheet 2: Cashflow ---
    gate_blocked = bool(verification_gate and verification_gate.get("suppress_headline_economics"))
    ws_cf["A1"] = f"{t['kpi_block']} [DIAGNOSTIC ONLY - INVESTMENT CONCLUSION BLOCKED]" if gate_blocked else t["kpi_block"]
    ws_cf["A1"].font = Font(name="Calibri", size=11, bold=True, color="991B1B") if gate_blocked else _FONT_SECTION
    header_row = 12
    r0 = 13
    r1 = r0 + 1
    rN = r0 + life
    n_cf_cols = len(t["cf_cols"])
    for col_i, title_c in enumerate(t["cf_cols"], start=1):
        ws_cf.cell(row=header_row, column=col_i, value=title_c)
    _style_header_row(ws_cf, header_row, n_cf_cols)

    proj_withheld = bool(prim_fin.get("annual_projection_withheld"))
    if proj_withheld:
        c_wh = _set_text(ws_cf.cell(row=r0, column=1), f"Annual multi-year cashflow projection withheld ({prim_fin.get('annual_projection_withheld_reason') or 'partial/incomplete CSV'}).")
        c_wh.font = Font(name="Calibri", size=10, italic=True, color="92400E")
    else:
        # Year 0
        ws_cf.cell(row=r0, column=1, value=0).font = _FONT_BODY
        for c_z in range(2, n_cf_cols + 1):
            ws_cf.cell(row=r0, column=c_z, value=0.0).number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=9, value=f"=-({cells['capex']}+{cells['upfront']})").number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=10, value=f"=I{r0}").number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=11, value=f"=I{r0}").number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=12, value=f"=J{r0}").number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=17, value=f"=-{cells['eq_inv']}").number_format = "#,##0.00"
        ws_cf.cell(row=r0, column=18, value="").number_format = "0.00"
        for cc in range(1, n_cf_cols + 1):
            ws_cf.cell(row=r0, column=cc).border = _CELL_BORDER

        # Years 1..life (Columns A..AJ: live horizon guards, live VAT/CIT/depreciation/loss-carryforward/shield)
        for yr in range(1, life + 1):
            rr = r0 + yr
            prev = rr - 1
            sc_row = sched[yr - 1] if yr - 1 < len(sched) else {}
            life_c = cells["life"]
            ws_cf.cell(row=rr, column=1, value=yr)
            if custom_deg and sc_row.get("degradation_factor") is not None:
                ws_cf.cell(row=rr, column=2, value=float(sc_row["degradation_factor"])).font = _FONT_INPUT
            elif yr == 1:
                ws_cf.cell(row=rr, column=2, value=f"=1-{cells['deg1']}")
            else:
                ws_cf.cell(row=rr, column=2, value=f"=B{prev}*(1-{cells['deg_ann']})")
            ws_cf.cell(row=rr, column=2).number_format = "0.00000"
            ws_cf.cell(row=rr, column=3, value=f"=IF(A{rr}<={life_c},{cells['e1']}*B{rr},0)").number_format = "#,##0.0"
            ws_cf.cell(row=rr, column=4, value=f"=IF(A{rr}<={life_c},({cells['eben']}*B{rr}+{cells['dsav']})*POWER(1+{cells['t_esc']},A{rr}-1),0)").number_format = "#,##0.00"
            if has_opex_tiers:
                ws_cf.cell(
                    row=rr, column=5,
                    value=_tiered_opex_formula(
                        yr, rr, tiers=list(fin_cfg.get("opex_tiers") or ()),
                        bopex_ref=cells["bopex"], o_esc_ref=cells["o_esc"],
                        dc_kw_ref=cells["dc_kw"], capex_ref=cells["capex"], life_ref=life_c,
                    ),
                )
            else:
                ws_cf.cell(row=rr, column=5, value=f"=IF(A{rr}<={life_c},{cells['bopex']}*POWER(1+{cells['o_esc']},A{rr}-1),0)")
            ws_cf.cell(row=rr, column=5).number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=6, value=float(sc_row.get("replacement_cost") or 0.0)).font = _FONT_INPUT
            ws_cf.cell(row=rr, column=6).number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=36, value=f"=IF(A{rr}<={life_c},F{rr},0)").number_format = "#,##0.00"  # AJ: Active Repl.
            ws_cf.cell(row=rr, column=7, value=f"=IF(A{rr}={life_c},{cells['capex']}*{cells['salv']},0)").number_format = "#,##0.00"

            # VAT & Depreciation live formulas (S=19 .. AA=27)
            ws_cf.cell(row=rr, column=19, value=f"=IF(A{rr}<={life_c},IF({cells['vat_flag']}=1,IF({cells['vat_inc']}=1,D{rr}/(1+{cells['vat_r']}),D{rr}),D{rr}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=20, value=f"=IF(A{rr}<={life_c},IF({cells['vat_flag']}=1,IF({cells['vat_inc']}=1,D{rr}-S{rr},S{rr}*{cells['vat_r']}),0),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=21, value=f"=IF(A{rr}<={life_c},IF(AND({cells['vat_flag']}=1,{cells['vat_opex_r']}>0),E{rr}*({cells['vat_opex_r']}/(1+{cells['vat_opex_r']})),0),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=22, value=f"=IF(A{rr}<={life_c},E{rr}-U{rr},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=23, value=f"={cells['vat_init']}" if yr == 1 else f"=X{prev}").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=24, value=f"=IF(A{rr}<={life_c},IF({cells['vat_flag']}=1,MAX(0,W{rr}-(T{rr}-U{rr})),0),W{rr})").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=25, value=f"=IF(A{rr}<={life_c},IF({cells['vat_flag']}=1,MAX(0,(T{rr}-U{rr})-W{rr}),0),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=26, value=f"=IF(A{rr}<={life_c},Y{rr}*{cells['vat_surtax_r']},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=27, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1,A{rr}<={cells['dep_years']}),{cells['ann_dep']},0)").number_format = "#,##0.00"

            # Project CIT & FIFO Loss Carryforward (AB=28, AC=29, AD=30)
            eff_cit = f"IF(A{rr}<={cells['cit_exempt']},0,IF(A{rr}<={cells['cit_exempt']}+{cells['cit_half']},0.5*{cells['cit_r']},{cells['cit_r']}))"
            proj_ebit = f"(S{rr}-V{rr}-Z{rr}-AA{rr})"
            proj_avail = "0" if yr == 1 else f"MIN(AC{prev},SUMIF($A${r1}:A{prev},\">=\"&(A{rr}-{cells['loss_carry']}),$AB${r1}:AB{prev}))"
            ws_cf.cell(row=rr, column=28, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,-{proj_ebit}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=29, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,{proj_avail}-{proj_ebit}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=30, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,{proj_ebit}-{proj_avail})*{eff_cit},0)").number_format = "#,##0.00"

            # Total Taxes (H=8), Net Project CF (I=9..L=12)
            ws_cf.cell(row=rr, column=8, value=f"=Y{rr}+Z{rr}+AD{rr}").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=9, value=f"=IF(A{rr}<={life_c},(S{rr}+T{rr})-E{rr}-AJ{rr}+G{rr}-H{rr},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=10, value=f"=I{rr}/POWER(1+{cells['disc']},A{rr})").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=11, value=f"=K{prev}+I{rr}").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=12, value=f"=L{prev}+J{rr}").number_format = "#,##0.00"

            # Debt schedule formulas (maturity checked BEFORE grace; horizon clamped by life_c)
            ws_cf.cell(row=rr, column=13, value=f"=IF(A{rr}<={life_c},{cells['debt_p']},0)" if yr == 1 else f"=IF(A{rr}<={life_c},MAX(0,M{prev}-O{prev}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=14, value=f"=IF(AND(A{rr}>=1,A{rr}<={life_c},A{rr}<={cells['tenor']},M{rr}>0.000001),M{rr}*{cells['loan_r']},0)").number_format = "#,##0.00"
            if repay_method == "equal_payment":
                ann_fml = (
                    f"IF({cells['loan_r']}>0,{cells['debt_p']}*{cells['loan_r']}/(1-POWER(1+{cells['loan_r']},-MAX(1,{cells['tenor']}-{cells['grace']}))),"
                    f"{cells['debt_p']}/MAX(1,{cells['tenor']}-{cells['grace']}))"
                )
                ws_cf.cell(row=rr, column=15, value=f"=IF(OR(A{rr}>{life_c},A{rr}>{cells['tenor']},M{rr}<=0.000001),0,IF(A{rr}={life_c},M{rr},IF(A{rr}<={cells['grace']},0,MIN(M{rr},MAX(0,{ann_fml}-N{rr})))))")
            else:
                ws_cf.cell(row=rr, column=15, value=f"=IF(OR(A{rr}>{life_c},A{rr}>{cells['tenor']},M{rr}<=0.000001),0,IF(A{rr}={life_c},M{rr},IF(A{rr}<={cells['grace']},0,MIN(M{rr},{cells['debt_p']}/MAX(1,{cells['tenor']}-{cells['grace']})))))")
            ws_cf.cell(row=rr, column=15).number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=16, value=f"=N{rr}+O{rr}").number_format = "#,##0.00"

            # Equity CIT + live interest tax shield + CFADS (AE=31..AI=35)
            eq_ebt = f"(S{rr}-V{rr}-Z{rr}-AA{rr}-N{rr})"
            eq_avail = "0" if yr == 1 else f"MIN(AF{prev},SUMIF($A${r1}:A{prev},\">=\"&(A{rr}-{cells['loss_carry']}),$AE${r1}:AE{prev}))"
            ws_cf.cell(row=rr, column=31, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,-{eq_ebt}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=32, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,{eq_avail}-{eq_ebt}),0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=33, value=f"=IF(AND(A{rr}<={life_c},{cells['cit_flag']}=1),MAX(0,{eq_ebt}-{eq_avail})*{eff_cit},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=34, value=f"=IF(A{rr}<={life_c},(S{rr}+T{rr})-E{rr}-AJ{rr}+G{rr}-Y{rr}-Z{rr}-AG{rr},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=35, value=f"=IF(AND(A{rr}>=1,A{rr}<=MIN({life_c},{cells['tenor']})),AH{rr},0)").number_format = "#,##0.00"

            ws_cf.cell(row=rr, column=17, value=f"=IF(A{rr}<={life_c},AH{rr}-P{rr},0)").number_format = "#,##0.00"
            ws_cf.cell(row=rr, column=18, value=f"=IF(AND(A{rr}<={life_c},P{rr}>0.000001),AH{rr}/P{rr},\"\")").number_format = "0.000"

            for cc in range(1, n_cf_cols + 1):
                ws_cf.cell(row=rr, column=cc).border = _CELL_BORDER

    # Summary KPI live formulas on Cashflow rows 3..10 (respond dynamically to horizon/rate/CAPEX/tax edits)
    llcr_fml = f"=IF({cells['debt_p']}>0,IFERROR(NPV({cells['loan_r']},AI{r1}:AI{rN})/{cells['debt_p']},\"\"),\"\")"
    kpi_rows = [
        (t["kpi_npv"], f"=NPV({cells['disc']},I{r1}:I{rN})+I{r0}", "#,##0.00"),
        (t["kpi_irr"], f"=IFERROR(IRR(I{r0}:I{rN}),\"\")", "0.00%"),
        (t["kpi_lcoe"], f"=IFERROR(({cells['capex']}+{cells['upfront']}+NPV({cells['disc']},E{r1}:E{rN})+NPV({cells['disc']},AJ{r1}:AJ{rN})-NPV({cells['disc']},G{r1}:G{rN}))/NPV({cells['disc']},C{r1}:C{rN}),\"\")", "0.0000"),
        (t["kpi_life_e"], f"=SUM(C{r1}:C{rN})", "#,##0.0"),
        (t["kpi_eq_npv"], f"=NPV({cells['eq_disc']},Q{r1}:Q{rN})+Q{r0}", "#,##0.00"),
        (t["kpi_eq_irr"], f"=IFERROR(IRR(Q{r0}:Q{rN}),\"\")", "0.00%"),
        (t["kpi_dscr"], f"=IF(COUNT(R{r1}:R{rN})>0,MIN(R{r1}:R{rN}),\"\")", "0.000"),
        (t["kpi_llcr"], llcr_fml, "0.000"),
    ]
    for kr, (klbl, kfml, kfmt) in enumerate(kpi_rows, start=3):
        c1 = ws_cf.cell(row=kr, column=1, value=klbl)
        c1.font = _FONT_BOLD
        c1.fill = _ACCENT_FILL
        c1.border = _CELL_BORDER
        if gate_blocked and klbl != t["kpi_life_e"]:
            c2 = _set_text(ws_cf.cell(row=kr, column=2), "BLOCKED (Diagnostic Only)")
            c2.font = Font(name="Calibri", size=10, bold=True, color="991B1B")
        elif proj_withheld:
            c2 = _set_text(ws_cf.cell(row=kr, column=2), "WITHHELD (Partial/Incomplete CSV)")
            c2.font = Font(name="Calibri", size=10, bold=True, color="92400E")
        elif (klbl == t["kpi_irr"] and prim_fin.get("irr_multiple_roots")) or (
            klbl == t["kpi_eq_irr"] and prim_fin.get("equity_irr_multiple_roots")
        ):
            c2 = _set_text(ws_cf.cell(row=kr, column=2), "MULTIPLE ROOTS (Use NPV)")
            c2.font = Font(name="Calibri", size=10, bold=True, color="92400E")
        else:
            c2 = ws_cf.cell(row=kr, column=2, value=kfml)
            c2.font = _FONT_BOLD
            c2.number_format = kfmt
        c2.border = _CELL_BORDER
    ws_cf.freeze_panes = f"A{r0}"

    # --- Sheet 3: Monthly_Energy ---
    ws_month.append(t["m_cols"])
    _style_header_row(ws_month, 1, len(t["m_cols"]))
    stats = primary["stats"]
    m_kwh = stats["monthly_kwh"]
    m_pr = stats["monthly_pr_pct"]
    m_sc_csv = stats.get("monthly_self_consumed_kwh")
    if m_sc_csv is None:
        m_sc_csv = [0.0] * 12
    m_exp_csv = stats.get("monthly_export_kwh")
    if m_exp_csv is None:
        m_exp_csv = m_kwh
    m_imp_csv = stats.get("monthly_grid_import_kwh")
    if m_imp_csv is None:
        m_imp_csv = [0.0] * 12
    m_bpk_csv = stats.get("monthly_baseline_peak_kw")
    if m_bpk_csv is None:
        m_bpk_csv = [0.0] * 12
    m_apk_csv = stats.get("monthly_actual_peak_kw")
    if m_apk_csv is None:
        m_apk_csv = [0.0] * 12
    settle_m = ((prim_econ or {}).get("settlement") or {}).get("monthly_summary") or []
    peaks_m = (((prim_econ or {}).get("settlement") or {}).get("demand_charge_summary") or {}).get("monthly_peaks") or []
    blank_cols: set[int] = set()
    for m_idx in range(12):
        rr = m_idx + 2
        s_row = settle_m[m_idx] if m_idx < len(settle_m) else {}
        p_row = peaks_m[m_idx] if m_idx < len(peaks_m) else {}
        _set_text(ws_month.cell(row=rr, column=1), t["months"][m_idx])
        _set_num(ws_month.cell(row=rr, column=2), round(float(m_kwh[m_idx]), 2), label="monthly_kwh", number_format="#,##0.0")
        _set_num(ws_month.cell(row=rr, column=3), round(float(m_pr[m_idx]), 2) if m_pr[m_idx] is not None else None, label="monthly_pr", number_format="0.00")
        sc_kwh = None if (stats.get("has_load") and m_sc_csv[m_idx] is None) else (
            float(s_row["self_consumed_kwh"]) if s_row.get("self_consumed_kwh") is not None else (float(m_sc_csv[m_idx]) if m_sc_csv[m_idx] is not None else None)
        )
        pv_exp = s_row.get("pv_export_kwh")
        if pv_exp is None:
            if s_row and sc_kwh is not None:
                pv_exp = max(0.0, float(m_kwh[m_idx]) - sc_kwh)
            else:
                pv_exp = m_exp_csv[m_idx]
        grid_imp = None if (stats.get("has_load") and m_imp_csv[m_idx] is None) else (
            s_row["grid_import_kwh"] if s_row.get("grid_import_kwh") is not None else m_imp_csv[m_idx]
        )
        b_pk = (
            p_row["baseline_peak_kw"] if p_row.get("baseline_peak_kw") is not None
            else (s_row["baseline_peak_kw"] if s_row.get("baseline_peak_kw") is not None else m_bpk_csv[m_idx])
        )
        a_pk = None if (stats.get("has_load") and m_apk_csv[m_idx] is None) else (
            p_row["actual_peak_kw"] if p_row.get("actual_peak_kw") is not None
            else (s_row["actual_peak_kw"] if s_row.get("actual_peak_kw") is not None else m_apk_csv[m_idx])
        )
        if sc_kwh is None:
            blank_cols.add(4)
        if grid_imp is None:
            blank_cols.add(6)
        if a_pk is None:
            blank_cols.update((8, 9))
        _set_num(ws_month.cell(row=rr, column=4), round(float(sc_kwh), 2) if sc_kwh is not None else None, label="self_consumed_kwh", number_format="#,##0.0")
        _set_num(ws_month.cell(row=rr, column=5), round(float(pv_exp), 2) if pv_exp is not None else None, label="pv_export_kwh", number_format="#,##0.0")
        _set_num(ws_month.cell(row=rr, column=6), round(float(grid_imp), 2) if grid_imp is not None else None, label="grid_import_kwh", number_format="#,##0.0")
        _set_num(ws_month.cell(row=rr, column=7), round(float(b_pk), 2) if b_pk is not None else None, label="baseline_peak_kw", number_format="#,##0.00")
        _set_num(ws_month.cell(row=rr, column=8), round(float(a_pk), 2) if a_pk is not None else None, label="actual_peak_kw", number_format="#,##0.00")
        ws_month.cell(row=rr, column=9, value=f"=IF(AND(ISNUMBER(G{rr}),ISNUMBER(H{rr})),G{rr}-H{rr},\"\")").number_format = "#,##0.00"
        for cc in range(1, 10):
            ws_month.cell(row=rr, column=cc).border = _CELL_BORDER
    tot_r = 14
    ws_month.cell(row=tot_r, column=1, value=t["m_total"]).font = _FONT_BOLD
    for col_s in (2, 4, 5, 6):
        col_l = get_column_letter(col_s)
        cond = "=12" if col_s in blank_cols else ">0"
        ws_month.cell(row=tot_r, column=col_s, value=f"=IF(COUNT({col_l}2:{col_l}13){cond},SUM({col_l}2:{col_l}13),\"\")").font = _FONT_BOLD
        ws_month.cell(row=tot_r, column=col_s).number_format = "#,##0.0"
    ws_month.cell(row=tot_r, column=3, value="=IFERROR(AVERAGE(C2:C13),\"\")").font = _FONT_BOLD
    ws_month.cell(row=tot_r, column=3).number_format = "0.00"
    for col_m in (7, 8, 9):
        col_l = get_column_letter(col_m)
        cond = "=12" if col_m in blank_cols else ">0"
        ws_month.cell(row=tot_r, column=col_m, value=f"=IF(COUNT({col_l}2:{col_l}13){cond},MAX({col_l}2:{col_l}13),\"\")").font = _FONT_BOLD
        ws_month.cell(row=tot_r, column=col_m).number_format = "#,##0.00"
    for cc in range(1, 10):
        ws_month.cell(row=tot_r, column=cc).fill = _SUBHEADER_FILL
        ws_month.cell(row=tot_r, column=cc).border = _CELL_BORDER
    warn_list = list(dict.fromkeys([*(report_warnings or ()), *(stats.get("warnings") or ())]))
    if warn_list:
        _set_text(ws_month.cell(row=16, column=1), "Warnings: " + " | ".join(warn_list)).font = Font(
            name="Calibri", size=9, italic=True, color="92400E"
        )
    ws_month.freeze_panes = "A2"

    # --- Sheet 4: Scenario_Compare ---
    ws_comp.append(t["sc_cols"])
    _style_header_row(ws_comp, 1, len(t["sc_cols"]))
    ranking_rows = display_ranking if display_ranking is not None else (
        (econ_result or {}).get("ranking") or [
            {"rank": i, "label": s["label"], "year1_energy_kwh": s["stats"]["annual_e_grid_kwh"], "capex_total": s.get("capex_total") or 0.0}
            for i, s in enumerate(parsed_scenarios, start=1)
        ]
    )
    for idx_c, row in enumerate(ranking_rows, start=2):
        rank_val = row["rank"] if "rank" in row else (idx_c - 1)
        if gate_blocked:
            _set_text(ws_comp.cell(row=idx_c, column=1), "BLOCKED").font = Font(name="Calibri", size=10, bold=True, color="991B1B")
            _set_text(ws_comp.cell(row=idx_c, column=2), row["label"]).font = _FONT_BOLD
            _set_num(ws_comp.cell(row=idx_c, column=3), round(float(row["year1_energy_kwh"]), 2) if row.get("year1_energy_kwh") is not None else 0.0, label="year1_energy_kwh", number_format="#,##0.0")
            for bcol in range(4, 10):
                _set_text(ws_comp.cell(row=idx_c, column=bcol), "BLOCKED (Diagnostic Only)").font = Font(name="Calibri", size=9, italic=True, color="991B1B")
        else:
            _set_num(ws_comp.cell(row=idx_c, column=1), rank_val, label=f"ranking[{idx_c - 2}].rank")
            _set_text(ws_comp.cell(row=idx_c, column=2), row["label"]).font = _FONT_BOLD
            _set_num(ws_comp.cell(row=idx_c, column=3), round(float(row["year1_energy_kwh"]), 2) if row.get("year1_energy_kwh") is not None else 0.0, label="year1_energy_kwh", number_format="#,##0.0")
            _set_num(ws_comp.cell(row=idx_c, column=4), round(float(row["capex_total"]), 2) if row.get("capex_total") is not None else 0.0, label="capex_total", number_format="#,##0.00")
            _set_num(ws_comp.cell(row=idx_c, column=5), row.get("lcoe"), label="lcoe", number_format="0.0000")
            _set_num(ws_comp.cell(row=idx_c, column=6), row.get("npv"), label="npv", number_format="#,##0.00")
            _set_num(ws_comp.cell(row=idx_c, column=7), row.get("irr_pct"), label="irr_pct", number_format="0.00")
            _set_num(ws_comp.cell(row=idx_c, column=8), row.get("simple_payback_years"), label="simple_payback_years", number_format="0.00")
            ws_comp.cell(row=idx_c, column=9, value=f"=IF(AND(ISNUMBER(F{idx_c}),ISNUMBER($F$2)),F{idx_c}-$F$2,\"\")").number_format = "#,##0.00"
        for cc in range(1, 10):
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
            if gate_blocked:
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

    # --- Sheet 5: Sensitivity (internally consistent export-time snapshot) ---
    ws_sens.append(t["sens_cols"])
    _style_header_row(ws_sens, 1, len(t["sens_cols"]))
    sens_obj = (prim_econ or {}).get("sensitivity") or {}
    sens_factors = sens_obj.get("factors") or []
    var_pct = float(sens_obj.get("variation_pct") or 15.0)
    sens_base_npv = float((sens_obj.get("base") or {}).get("npv") if isinstance(sens_obj.get("base"), dict) and (sens_obj.get("base") or {}).get("npv") is not None else (prim_fin.get("npv") or 0.0))
    for idx_s, f_row in enumerate(sens_factors, start=2):
        _set_text(ws_sens.cell(row=idx_s, column=1), t["factors"].get(f_row["factor"], f_row["factor"])).font = _FONT_BOLD
        ws_sens.cell(row=idx_s, column=2, value=f"+/- {var_pct:g}%")
        ws_sens.cell(row=idx_s, column=3, value=float(f_row["low"]["npv"])).number_format = "#,##0.00"
        ws_sens.cell(row=idx_s, column=4, value=sens_base_npv).number_format = "#,##0.00"
        ws_sens.cell(row=idx_s, column=5, value=float(f_row["high"]["npv"])).number_format = "#,##0.00"
        ws_sens.cell(row=idx_s, column=6, value=f"=C{idx_s}-D{idx_s}").number_format = "#,##0.00"
        ws_sens.cell(row=idx_s, column=7, value=f"=E{idx_s}-D{idx_s}").number_format = "#,##0.00"
        ws_sens.cell(row=idx_s, column=8, value=f"=ABS(E{idx_s}-C{idx_s})").number_format = "#,##0.00"
        for cc in range(1, 9):
            ws_sens.cell(row=idx_s, column=cc).border = _CELL_BORDER
    if sens_factors:
        _set_text(ws_sens.cell(row=len(sens_factors) + 3, column=1), t["sens_snapshot_note"]).font = Font(
            name="Calibri", size=9, italic=True, color="64748B"
        )
    ws_sens.freeze_panes = "A2"

    for ws in (ws_assump, ws_cf, ws_month, ws_comp, ws_sens):
        _auto_fit(ws)
    from pvsyst_auto.workflows._excel_bankable import append_bankable_sheets
    from pvsyst_auto.workflows._excel_fast import save_workbook_with_fast_sheets
    fast_sheets: dict[str, dict[str, Any]] = {}
    extra_sheets = append_bankable_sheets(
        wb, prim_econ=prim_econ, prim_fin=prim_fin, language=language, gate_blocked=gate_blocked, auto_fit_fn=_auto_fit, electrical_bom=electrical_bom, fast_sheets_out=fast_sheets, bess_optimization=bess_optimization,
    )
    save_workbook_with_fast_sheets(wb, output_path, fast_sheets)
    return {
        "excel_report_path": str(output_path),
        "excel_report_name": output_path.name,
        "excel_bytes": output_path.stat().st_size,
        "excel_sheets": list(t["sheets"]) + extra_sheets,
    }


@contextlib.contextmanager
def _file_publish_lock(lock_dir: Path):
    """Cross-process exclusive lock serializing paired HTML/XLSX commits on the same directory."""
    lock_path = lock_dir / ".pvsyst_report_publish.lock"
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        st = None
    if st is not None and (stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))):
        raise ValueError(f"Refusing to open symlink or reparse point publish lock: {lock_path.name}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o666)
    with os.fdopen(fd, "r+b") as lf:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        else:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        # Closing the descriptor releases either lock, including on exceptional exits.
        yield


def _safe_unlink(path: Path | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _publish_no_clobber(src: Path, dst: Path) -> None:
    """Atomically commit `src` to `dst` without overwriting any concurrent destination."""
    try:
        os.link(src, dst)
        _safe_unlink(src)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        if dst.exists():
            raise FileExistsError(f"Output already exists: {dst.name}") from exc
        if os.name == "nt":
            try:
                os.rename(src, dst)
                return
            except FileExistsError:
                raise
            except OSError:
                if dst.exists():
                    raise FileExistsError(f"Output already exists: {dst.name}") from exc
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(dst, flags, 0o666)
        try:
            with os.fdopen(fd, "wb") as out_f:
                out_f.write(src.read_bytes())
        except BaseException:
            _safe_unlink(dst)
            raise
        _safe_unlink(src)


def publish_staged_report_files(
    *,
    html_doc: str,
    html_path: Path,
    excel_path: Path | None,
    overwrite: bool,
    excel_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stage HTML (+ optional Excel) into temp files and publish atomically with backup/rollback."""
    html_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_html: Path | None = None
    tmp_xlsx: Path | None = None
    backups: list[tuple[Path, Path]] = []
    committed: list[Path] = []
    publish_succeeded = False
    excel_meta: dict[str, Any] = {}
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=html_path.parent,
            prefix=f".{html_path.stem}.", suffix=".html.tmp", delete=False,
        ) as fh:
            fh.write(html_doc)
            tmp_html = Path(fh.name)
        if excel_path is not None:
            excel_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=excel_path.parent, prefix=f".{excel_path.stem}.", suffix=".xlsx.tmp", delete=False,
            ) as fx:
                tmp_xlsx = Path(fx.name)
            excel_meta = generate_excel_workbook(output_path=tmp_xlsx, **(excel_kwargs or {}))
        pairs = [(tmp_html, html_path)]
        if tmp_xlsx is not None and excel_path is not None:
            pairs.append((tmp_xlsx, excel_path))
        with contextlib.ExitStack() as locks:
            for directory in sorted({dst.parent.resolve() for _, dst in pairs}):
                locks.enter_context(_dir_lock(directory))
                locks.enter_context(_file_publish_lock(directory))
            try:
                if overwrite:
                    for _, dst in pairs:
                        if dst.exists():
                            with tempfile.NamedTemporaryFile(
                                dir=dst.parent, prefix=f".{dst.stem}.", suffix=f"{dst.suffix}.bak", delete=False,
                            ) as fb:
                                bak = Path(fb.name)
                            _safe_unlink(bak)
                            os.replace(dst, bak)
                            backups.append((dst, bak))
                    for src, dst in pairs:
                        os.replace(src, dst)
                        committed.append(dst)
                else:
                    for src, dst in pairs:
                        _publish_no_clobber(src, dst)
                        committed.append(dst)
                publish_succeeded = True
            except BaseException:
                backed = {dst for dst, _ in backups}
                for dst in committed:
                    if dst not in backed:
                        _safe_unlink(dst)
                for dst, bak in backups:
                    if bak.exists():
                        with contextlib.suppress(OSError):
                            os.replace(bak, dst)
                raise
    finally:
        _safe_unlink(tmp_html)
        _safe_unlink(tmp_xlsx)
        if publish_succeeded:
            for _, bak in backups:
                _safe_unlink(bak)
    if excel_path is not None and excel_meta:
        excel_meta["excel_report_path"] = str(excel_path)
        excel_meta["excel_report_name"] = excel_path.name
        excel_meta["excel_bytes"] = excel_path.stat().st_size
    return excel_meta

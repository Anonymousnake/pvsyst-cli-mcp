"""Bankable Excel companion worksheets (P50/P75/P90 DSCR, BESS Augmentation/LCOS, Monte-Carlo Risk)."""
from __future__ import annotations

from typing import Any

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

_FONT_HEADER = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
_FONT_SECTION = Font(name="Calibri", size=11, bold=True, color="0F4C5C")
_FONT_BODY = Font(name="Calibri", size=10, color="111827")
_FONT_BOLD = Font(name="Calibri", size=10, bold=True, color="111827")
_FILL_HEADER = PatternFill(start_color="0F4C5C", end_color="0F4C5C", fill_type="solid")
_FILL_TOTAL = PatternFill(start_color="E6F4F1", end_color="E6F4F1", fill_type="solid")
_THIN = Side(style="thin", color="CBD5E1")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _safe_text(val: Any) -> str:
    txt = "" if val is None else str(val)
    return "'" + txt if (txt and txt[0] in "=+-@") else txt


def _style_header(ws, row_idx: int, col_count: int) -> None:
    for col in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col)
        cell.font = _FONT_HEADER
        cell.fill = _FILL_HEADER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER
    ws.row_dimensions[row_idx].height = 24


def append_bankable_sheets(
    wb: Any,
    *,
    prim_econ: dict[str, Any] | None,
    prim_fin: dict[str, Any],
    language: str = "zh",
    gate_blocked: bool = False,
    auto_fit_fn: Any = None,
    electrical_bom: dict[str, Any] | None = None,
    grading_piles: dict[str, Any] | None = None,
    fast_sheets_out: dict[str, dict[str, Any]] | None = None,
    bess_optimization: dict[str, Any] | None = None,
) -> list[str]:
    """Append Bankable DSCR, BESS Augmentation/LCOS, and Monte-Carlo Risk sheets when data is present."""
    added_sheets: list[str] = []
    is_zh = language == "zh"
    currency = str(prim_fin.get("currency") or "CNY")

    # --- Sheet 6: Bankable P50/P75/P90 Debt & DSCR (only appended when P50/P90 probabilistic data is present) ---
    p50_obj = (prim_econ or {}).get("p50_p90") or {}
    fin_sum = prim_fin.get("financing_summary") or {}
    if p50_obj and (p50_obj.get("financials") or fin_sum):
        title_s6 = "可融资DSCR_P50_P90" if is_zh else "Bankable_DSCR"
        ws = wb.create_sheet(title_s6)
        ws["A1"] = (
            ("可融资性 P50 / P75 / P90 债务偿付 (DSCR) 汇总" if is_zh else "Bankable P50 / P75 / P90 Debt & DSCR Summary")
            + (" [DIAGNOSTIC ONLY]" if gate_blocked else "")
        )
        ws["A1"].font = _FONT_SECTION
        headers = (
            ["置信场景", "首年发电量 (kWh)", f"NPV ({currency})", "项目 IRR (%)", "股权 IRR (%)", "最低 DSCR", "平均 DSCR", "LLCR", "DSCR>=1.2 判定"]
            if is_zh
            else ["Exceedance Case", "Year-1 Yield (kWh)", f"NPV ({currency})", "Project IRR (%)", "Equity IRR (%)", "Min DSCR", "Avg DSCR", "LLCR", "DSCR >= 1.20 Gate"]
        )
        for col, h_txt in enumerate(headers, 1):
            ws.cell(row=3, column=col, value=h_txt)
        _style_header(ws, 3, len(headers))

        fin_by_p = p50_obj.get("financials") or {}
        yields_by_p = p50_obj.get("yields_kwh") or {}
        rows_data: list[tuple[str, float | None, dict[str, Any]]] = []
        if fin_by_p:
            for p_key in ("P50", "P75", "P90", "P95", "P99"):
                if p_key in fin_by_p:
                    rows_data.append((p_key, fin_by_p[p_key].get("annual_yield_kwh", yields_by_p.get(p_key)), fin_by_p[p_key]))
        if not rows_data:
            rows_data.append(("P50 (Base)", (prim_econ or {}).get("year1_energy_kwh"), {
                "npv": prim_fin.get("npv"),
                "irr_pct": prim_fin.get("irr_pct"),
                "equity_irr_pct": prim_fin.get("equity_irr_pct"),
                "min_dscr": fin_sum.get("min_dscr"),
                "avg_dscr": fin_sum.get("avg_dscr"),
                "llcr": fin_sum.get("llcr"),
            }))

        for idx, (label, yld, f_rec) in enumerate(rows_data, start=4):
            ws.cell(row=idx, column=1, value=_safe_text(label)).font = _FONT_BOLD
            c_y = ws.cell(row=idx, column=2, value=float(yld) if yld is not None else None)
            c_y.number_format = "#,##0.0"
            if gate_blocked:
                for cc in range(3, 10):
                    ws.cell(row=idx, column=cc, value="BLOCKED").font = _FONT_BODY
            else:
                for cc, key, fmt in (
                    (3, "npv", "#,##0.00"),
                    (4, "irr_pct", "0.00"),
                    (5, "equity_irr_pct", "0.00"),
                    (6, "min_dscr", "0.000"),
                    (7, "avg_dscr", "0.000"),
                    (8, "llcr", "0.000"),
                ):
                    val = f_rec.get(key)
                    cell = ws.cell(row=idx, column=cc, value=float(val) if val is not None else None)
                    cell.number_format = fmt
                    cell.font = _FONT_BODY
                ws.cell(row=idx, column=9, value=f'=IF(F{idx}="","",IF(F{idx}>=1.2,"PASS","WATCH"))').font = _FONT_BOLD
            for cc in range(1, 10):
                ws.cell(row=idx, column=cc).border = _BORDER
        ws.freeze_panes = "A4"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s6)

    # --- Sheet 7: 25-Year BESS Augmentation & LCOS ---
    aug_obj = (prim_econ or {}).get("bess_augmentation") or {}
    aug_sched = aug_obj.get("schedule") or []
    if aug_obj.get("enabled") and aug_sched:
        title_s7 = "储能补容与LCOS" if is_zh else "BESS_Augmentation_LCOS"
        ws = wb.create_sheet(title_s7)
        ws["A1"] = (
            ("25 年储能 SOH 衰减、分批补容与度电储能成本 (LCOS)" if is_zh else "25-Year BESS SOH, Capacity Augmentation & LCOS Schedule")
            + (" [DIAGNOSTIC ONLY]" if gate_blocked else "")
        )
        ws["A1"].font = _FONT_SECTION
        ws["A2"] = "初始储能投资 (Initial BESS CAPEX):" if is_zh else "Initial BESS CAPEX:"
        ws["B2"] = "BLOCKED" if gate_blocked else float(aug_obj.get("initial_bess_capex") or 0.0)
        if not gate_blocked:
            ws["B2"].number_format = "#,##0.00"
        ws["D2"] = f"LCOS ({currency}/kWh):"
        ws["F2"] = f"充电电价 ({currency}/kWh):" if is_zh else f"Charging Cost ({currency}/kWh):"
        ws["G2"] = float(aug_obj.get("charging_cost_per_kwh") or 0.0)
        ws["G2"].number_format = "0.0000"
        ws["H2"] = "往返效率 (RTE):" if is_zh else "Assumed RTE:"
        ws["I2"] = float(aug_obj.get("assumed_rte") or 0.88)
        ws["I2"].number_format = "0.00"
        headers = (
            ["年份", "年初 SOH", "补容前 SOH", "年末 SOH", "年等效循环 (EFC)", "年放电量 (kWh)", "补容规模 (kWh)", f"补容/更换投资 ({currency})", f"储能运维 ({currency})", f"充电成本 ({currency})", "折现系数", f"折现成本 ({currency})", "折现放电量 (kWh)"]
            if is_zh
            else ["Year", "Start SOH", "Pre-Aug SOH", "End SOH", "Annual EFC", "Discharged (kWh)", "Augmented (kWh)", f"Repl/Aug CAPEX ({currency})", f"BESS OPEX ({currency})", f"Charging Cost ({currency})", "Discount Factor", f"PV Cost ({currency})", "PV Energy (kWh)"]
        )
        for col, h_txt in enumerate(headers, 1):
            ws.cell(row=4, column=col, value=h_txt)
        _style_header(ws, 4, len(headers))

        start_r = 5
        for idx, rec in enumerate(aug_sched, start=start_r):
            ws.cell(row=idx, column=1, value=int(rec["year"])).font = _FONT_BODY
            capex_ev = float(rec.get("augmentation_cost") or 0.0) + float(rec.get("replacement_cost") or 0.0)
            row_vals = (
                (2, float(rec["soh_start"]), "0.00%"),
                (3, float(rec["soh_pre_augmentation"]), "0.00%"),
                (4, float(rec["soh_end"]), "0.00%"),
                (5, float(rec["annual_efc"]), "#,##0.0"),
                (6, float(rec["discharged_kwh"]), "#,##0.0"),
                (7, float(rec["augmented_kwh"]), "#,##0.0"),
                (8, capex_ev, "#,##0.00"),
                (9, float(rec["bess_opex"]), "#,##0.00"),
            )
            for col, val, fmt in row_vals:
                c = ws.cell(row=idx, column=col, value="BLOCKED" if (gate_blocked and col >= 8) else val)
                if not (gate_blocked and col >= 8):
                    c.number_format = fmt
                c.font = _FONT_BODY
            c_chg = ws.cell(row=idx, column=10, value="BLOCKED" if gate_blocked else f"=IF(F{idx}>0,(F{idx}/$I$2)*$G$2,0)")
            if not gate_blocked:
                c_chg.number_format = "#,##0.00"
            c_chg.font = _FONT_BODY
            c_df = ws.cell(row=idx, column=11, value=float(rec["discount_factor"]))
            c_df.number_format = "0.0000"
            c_df.font = _FONT_BODY
            c_pvc = ws.cell(row=idx, column=12, value="BLOCKED" if gate_blocked else f"=(H{idx}+I{idx}+J{idx})*K{idx}")
            if not gate_blocked:
                c_pvc.number_format = "#,##0.00"
            c_pve = ws.cell(row=idx, column=13, value=f"=F{idx}*K{idx}")
            c_pve.number_format = "#,##0.0"
            for cc in range(1, 14):
                ws.cell(row=idx, column=cc).border = _BORDER

        end_r = start_r + len(aug_sched) - 1
        tot_r = end_r + 1
        ws.cell(row=tot_r, column=1, value="合计" if is_zh else "Total").font = _FONT_BOLD
        for col, col_let, fmt in (
            (6, "F", "#,##0.0"), (7, "G", "#,##0.0"), (8, "H", "#,##0.00"),
            (9, "I", "#,##0.00"), (10, "J", "#,##0.00"), (12, "L", "#,##0.00"), (13, "M", "#,##0.0"),
        ):
            c = ws.cell(row=tot_r, column=col, value="BLOCKED" if (gate_blocked and col in (8, 9, 10, 12)) else f"=SUM({col_let}{start_r}:{col_let}{end_r})")
            if not (gate_blocked and col in (8, 9, 10, 12)):
                c.number_format = fmt
            c.font = _FONT_BOLD
        for cc in range(1, 14):
            ws.cell(row=tot_r, column=cc).fill = _FILL_TOTAL
            ws.cell(row=tot_r, column=cc).border = _BORDER
        ws["E2"] = "BLOCKED" if gate_blocked else f'=IF(M{tot_r}>0,(B2+L{tot_r})/M{tot_r},"N/A")'
        if not gate_blocked:
            ws["E2"].number_format = "0.0000"
        ws["E2"].font = _FONT_BOLD
        ws.freeze_panes = "A5"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s7)

    # --- Sheet 8: Monte-Carlo Risk & Tornado ---
    mc_obj = (prim_econ or {}).get("monte_carlo") or {}
    if mc_obj.get("metrics"):
        title_s8 = "蒙特卡洛风险分析" if is_zh else "Monte_Carlo_Risk"
        ws = wb.create_sheet(title_s8)
        ws["A1"] = (
            f"蒙特卡洛概率风险与龙卷风敏感性（{mc_obj.get('trials')} 次抽样 / {mc_obj.get('backend')}）"
            if is_zh
            else f"Monte-Carlo Probabilistic Risk & Tornado ({mc_obj.get('trials')} trials / {mc_obj.get('backend')})"
        )
        ws["A1"].font = _FONT_SECTION
        headers = (
            ["指标", "有效次数", "均值", "标准差", "P05", "P10", "P25", "P50 (中位数)", "P75", "P90", "P95", "P90-P10 区间"]
            if is_zh
            else ["Metric", "Valid Trials", "Mean", "Std Dev", "P05", "P10", "P25", "P50 (Median)", "P75", "P90", "P95", "P90-P10 Spread"]
        )
        for col, h_txt in enumerate(headers, 1):
            ws.cell(row=3, column=col, value=h_txt)
        _style_header(ws, 3, len(headers))

        r_cur = 4
        for m_key, m_stats in mc_obj["metrics"].items():
            ws.cell(row=r_cur, column=1, value=_safe_text(m_key)).font = _FONT_BOLD
            ws.cell(row=r_cur, column=2, value=int(m_stats.get("valid_trials") or 0)).font = _FONT_BODY
            fmt = "#,##0.00" if m_key == "npv" else ("0.0000" if m_key == "lcoe" else "0.00")
            if gate_blocked:
                for cc in range(3, 13):
                    ws.cell(row=r_cur, column=cc, value="BLOCKED").font = _FONT_BODY
            else:
                for cc, sk in enumerate(("mean", "std", "p05", "p10", "p25", "p50", "p75", "p90", "p95"), start=3):
                    val = m_stats.get(sk)
                    c = ws.cell(row=r_cur, column=cc, value=float(val) if val is not None else None)
                    c.number_format = fmt
                    c.font = _FONT_BODY
                c_sp = ws.cell(row=r_cur, column=12, value=f'=IF(OR(F{r_cur}="",J{r_cur}=""),"",J{r_cur}-F{r_cur})')
                c_sp.number_format = fmt
                c_sp.font = _FONT_BOLD
            for cc in range(1, 13):
                ws.cell(row=r_cur, column=cc).border = _BORDER
            r_cur += 1

        # Probabilities & Tornado table
        r_cur += 1
        ws.cell(row=r_cur, column=1, value="龙卷风敏感性排行 (NPV)" if is_zh else "Tornado Sensitivity Ranking (NPV)").font = _FONT_SECTION
        r_cur += 1
        t_headers = (
            ["风险因子", "Spearman 秩相关系数", "秩重要度占比 (%)", f"低分位均值 NPV ({currency})", f"高分位均值 NPV ({currency})", f"高-低分位波幅 ({currency})"]
            if is_zh
            else ["Risk Factor", "Spearman Rank Corr", "Rank Importance (%)", f"Low-Decile Mean NPV ({currency})", f"High-Decile Mean NPV ({currency})", f"Decile Swing ({currency})"]
        )
        for col, h_txt in enumerate(t_headers, 1):
            ws.cell(row=r_cur, column=col, value=h_txt)
        _style_header(ws, r_cur, len(t_headers))
        r_cur += 1
        for t_row in mc_obj.get("tornado_npv") or []:
            ws.cell(row=r_cur, column=1, value=_safe_text(t_row["factor"])).font = _FONT_BOLD
            ws.cell(row=r_cur, column=2, value=float(t_row["rank_correlation"])).number_format = "0.0000"
            ws.cell(row=r_cur, column=3, value=float(t_row["rank_importance_pct"])).number_format = "0.00"
            if gate_blocked:
                for cc in (4, 5, 6):
                    ws.cell(row=r_cur, column=cc, value="BLOCKED")
            else:
                ws.cell(row=r_cur, column=4, value=t_row.get("low_decile_mean_npv")).number_format = "#,##0.00"
                ws.cell(row=r_cur, column=5, value=t_row.get("high_decile_mean_npv")).number_format = "#,##0.00"
                ws.cell(row=r_cur, column=6, value=f'=IF(OR(D{r_cur}="",E{r_cur}=""),"",E{r_cur}-D{r_cur})').number_format = "#,##0.00"
            for cc in range(1, 7):
                ws.cell(row=r_cur, column=cc).border = _BORDER
            r_cur += 1
        ws.freeze_panes = "A4"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s8)

    # --- Sheet 9: Spot Price & Multi-Layer Revenue Stacking ---
    stack_obj = (prim_econ or {}).get("revenue_stacking") or {}
    spot_sum = ((prim_econ or {}).get("settlement") or {}).get("spot_price_summary") or {}
    eng_sum = ((prim_econ or {}).get("settlement") or {}).get("energy_summary") or {}
    if stack_obj.get("enabled") or spot_sum:
        title_s9 = "现货与收益叠加" if is_zh else "Spot_Revenue_Stacking"
        ws = wb.create_sheet(title_s9)
        ws["A1"] = (
            ("现货电价负价规避与多路收益叠加（容量 / 辅助服务 / PPA-CfD）" if is_zh else "Spot Market & Multi-Layer Revenue Stacking (Capacity / Ancillary / PPA-CfD)")
            + (" [DIAGNOSTIC ONLY]" if gate_blocked else "")
        )
        ws["A1"].font = _FONT_SECTION
        r_cur = 3
        if spot_sum:
            ws.cell(row=r_cur, column=1, value="现货电价数据源:" if is_zh else "Spot Price Source:").font = _FONT_BOLD
            ws.cell(row=r_cur, column=2, value=_safe_text(spot_sum.get("source"))).font = _FONT_BODY
            ws.cell(row=r_cur, column=3, value="负电价时段数:" if is_zh else "Negative Price Steps:").font = _FONT_BOLD
            ws.cell(row=r_cur, column=4, value=int(spot_sum.get("negative_export_steps") or 0)).font = _FONT_BODY
            ws.cell(row=r_cur, column=5, value="负价弃光电量 (kWh):" if is_zh else "Neg-Price Curtailed (kWh):").font = _FONT_BOLD
            c_curt = ws.cell(row=r_cur, column=6, value=float(eng_sum.get("negative_price_curtailed_kwh") or 0.0))
            c_curt.number_format = "#,##0.0"
            ws.cell(row=r_cur, column=7, value=f"负价规避损失 ({currency}):" if is_zh else f"Avoided Neg Loss ({currency}):").font = _FONT_BOLD
            c_av = ws.cell(row=r_cur, column=8, value="BLOCKED" if gate_blocked else float(eng_sum.get("negative_price_avoided_loss") or 0.0))
            if not gate_blocked:
                c_av.number_format = "#,##0.00"
            r_cur += 2
        sched = stack_obj.get("schedule") or []
        if sched:
            headers = (
                ["年份", f"容量租赁/电价 ({currency})", f"辅助服务预留 ({currency})", f"PPA/CfD 差价结算 ({currency})", f"年度叠加合计 ({currency})", "PPA/CfD 有效"]
                if is_zh
                else ["Year", f"Capacity Lease ({currency})", f"Ancillary Reserve ({currency})", f"PPA/CfD Settlement ({currency})", f"Annual Stacked Total ({currency})", "PPA/CfD Active"]
            )
            for col, h_txt in enumerate(headers, 1):
                ws.cell(row=r_cur, column=col, value=h_txt)
            _style_header(ws, r_cur, len(headers))
            start_r = r_cur + 1
            for idx, rec in enumerate(sched, start=start_r):
                ws.cell(row=idx, column=1, value=int(rec["year"])).font = _FONT_BODY
                for col, key in ((2, "capacity_revenue"), (3, "ancillary_revenue"), (4, "ppa_cfd_delta")):
                    c = ws.cell(row=idx, column=col, value="BLOCKED" if gate_blocked else float(rec.get(key) or 0.0))
                    if not gate_blocked:
                        c.number_format = "#,##0.00"
                    c.font = _FONT_BODY
                c_sum = ws.cell(row=idx, column=5, value="BLOCKED" if gate_blocked else f"=B{idx}+C{idx}+D{idx}")
                if not gate_blocked:
                    c_sum.number_format = "#,##0.00"
                c_sum.font = _FONT_BOLD
                ws.cell(row=idx, column=6, value="YES" if rec.get("ppa_active") else "MERCHANT").font = _FONT_BODY
                for cc in range(1, 7):
                    ws.cell(row=idx, column=cc).border = _BORDER
            end_r = start_r + len(sched) - 1
            tot_r = end_r + 1
            ws.cell(row=tot_r, column=1, value="全周期合计" if is_zh else "Lifetime Total").font = _FONT_BOLD
            for col, col_let in ((2, "B"), (3, "C"), (4, "D"), (5, "E")):
                c = ws.cell(row=tot_r, column=col, value="BLOCKED" if gate_blocked else f"=SUM({col_let}{start_r}:{col_let}{end_r})")
                if not gate_blocked:
                    c.number_format = "#,##0.00"
                c.font = _FONT_BOLD
            for cc in range(1, 7):
                ws.cell(row=tot_r, column=cc).fill = _FILL_TOTAL
                ws.cell(row=tot_r, column=cc).border = _BORDER
            # Link Sheet 2 (Cashflow) Column D revenue formula to Sheet 9 annual stacked total E{idx}
            if not gate_blocked and len(wb.worksheets) >= 2:
                ws_cf = wb.worksheets[1]
                sheet_ref = f"'{title_s9}'"
                for yr_i, s9_row in enumerate(range(start_r, end_r + 1), start=1):
                    cf_cell = ws_cf.cell(row=13 + yr_i, column=4)
                    if isinstance(cf_cell.value, str) and cf_cell.value.startswith("=IF("):
                        cf_cell.value = f"{cf_cell.value}+{sheet_ref}!E{s9_row}"
        ws.freeze_panes = "A4"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s9)

    # --- Sheet 10: Electrical BOM & Cable Schedule ---
    bom_items = (electrical_bom or {}).get("bom_items") or []
    bom_sum = (electrical_bom or {}).get("summary") or {}
    if bom_items or bom_sum:
        title_s10 = "电气BOM与电缆清册" if is_zh else "Electrical_BOM_Cables"
        ws = wb.create_sheet(title_s10)
        ws["A1"] = "电气设备清单（BOM）与 3D 电缆选型核算表" if is_zh else "Electrical Bill of Materials (BOM) & 3D Cable Schedule"
        ws["A1"].font = _FONT_SECTION
        r_cur = 3
        if bom_sum:
            kpi_pairs = [
                ("装机直流容量 (kWp):" if is_zh else "Installed DC (kWp):", float(bom_sum.get("installed_dc_kw") or 0.0), "#,##0.00"),
                ("等效直流电阻 (mOhm):" if is_zh else "Eq. DC Resistance (mOhm):", float(bom_sum.get("r_dc_array_mohm") or 0.0), "#,##0.000"),
                ("直流 STC 线损 (%):" if is_zh else "DC STC Loss (%):", float(bom_sum.get("dc_loss_stc_pct") or 0.0), "0.000"),
                ("交流集电线损 (%):" if is_zh else "AC Collection Loss (%):", float(bom_sum.get("ac_loss_pct") or 0.0), "0.000"),
            ]
            for idx_k, (lbl, val, fmt) in enumerate(kpi_pairs):
                c_col = 1 + idx_k * 2
                ws.cell(row=r_cur, column=c_col, value=lbl).font = _FONT_BOLD
                cv = ws.cell(row=r_cur, column=c_col + 1, value=val)
                cv.number_format = fmt
                cv.font = _FONT_BODY
            r_cur += 2
        headers = (
            ["序号", "专业分类", "设备 / 材料名称", "规格型号", "单位", "数量", "备注说明"]
            if is_zh
            else ["#", "Category", "Item", "Specification", "Unit", "Quantity", "Engineering Note"]
        )
        for col, h_txt in enumerate(headers, 1):
            ws.cell(row=r_cur, column=col, value=h_txt)
        _style_header(ws, r_cur, len(headers))
        start_r = r_cur + 1
        for idx_b, item in enumerate(bom_items, start=start_r):
            ws.cell(row=idx_b, column=1, value=idx_b - start_r + 1).font = _FONT_BODY
            ws.cell(row=idx_b, column=2, value=_safe_text(item.get("category"))).font = _FONT_BODY
            ws.cell(row=idx_b, column=3, value=_safe_text(item.get("item"))).font = _FONT_BOLD
            ws.cell(row=idx_b, column=4, value=_safe_text(item.get("spec"))).font = _FONT_BODY
            ws.cell(row=idx_b, column=5, value=_safe_text(item.get("unit"))).font = _FONT_BODY
            cq = ws.cell(row=idx_b, column=6, value=float(item.get("quantity") or 0.0))
            cq.number_format = "#,##0.0"
            cq.font = _FONT_BODY
            ws.cell(row=idx_b, column=7, value=_safe_text(item.get("note"))).font = _FONT_BODY
            for cc in range(1, 8):
                ws.cell(row=idx_b, column=cc).border = _BORDER
        end_r = start_r + len(bom_items) - 1
        if bom_items:
            tot_r = end_r + 1
            ws.cell(row=tot_r, column=1, value="合计" if is_zh else "Totals").font = _FONT_BOLD
            ws.cell(row=tot_r, column=3, value="电缆总米数（按单位='m'汇总）" if is_zh else "Total Cable Length (unit='m')").font = _FONT_BOLD
            ws.cell(row=tot_r, column=5, value="m").font = _FONT_BOLD
            c_tot_m = ws.cell(row=tot_r, column=6, value=f'=SUMIF(E{start_r}:E{end_r},"m",F{start_r}:F{end_r})')
            c_tot_m.number_format = "#,##0.0"
            c_tot_m.font = _FONT_BOLD
            ws.cell(row=tot_r, column=7, value=f'=COUNTA(C{start_r}:C{end_r})&" line items"').font = _FONT_BODY
            for cc in range(1, 8):
                ws.cell(row=tot_r, column=cc).fill = _FILL_TOTAL
                ws.cell(row=tot_r, column=cc).border = _BORDER
        ws.freeze_panes = "A6"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s10)

    # --- Sheet 11: 3D Terrain Grading (Cut/Fill) & Pile Length BOM (v0.29.0) ---
    gr_obj = grading_piles or (electrical_bom or {}).get("grading_piles") or {}
    if gr_obj.get("enabled"):
        title_s11 = "土方桩基工程量" if is_zh else "Grading_Pile_BOM"
        ws = wb.create_sheet(title_s11)
        ws["A1"] = (
            "3D 场平土方（零场平 vs 挖填平衡）与桩基用钢工程量对比"
            if is_zh
            else "3D Terrain Grading (Zero-Grading vs Balanced Cut-and-Fill) & Pile Steel BOM"
        )
        ws["A1"].font = _FONT_SECTION
        ws["A2"] = ("推荐方案:" if is_zh else "Recommended Strategy:")
        ws["A2"].font = _FONT_BOLD
        ws["B2"] = _safe_text(gr_obj.get("recommended_strategy"))
        ws["D2"] = ("支架排数 / 总桩数:" if is_zh else "Rows / Total Piles:")
        ws["D2"].font = _FONT_BOLD
        ws["E2"] = f"{int(gr_obj.get('row_count') or 0)} / {int(gr_obj.get('total_piles') or 0)}"
        headers = (
            ["方案模式", "最大外露高度 (m)", "超限桩数", "挖方 Cut (m³)", "填方 Fill (m³)", "总土方 (m³)", "净土方 (m³)", "桩基用钢 (t)", "预估 BOS 造价 (USD)"]
            if is_zh
            else ["Strategy Mode", "Max Reveal (m)", "Overlimit Piles", "Cut (m3)", "Fill (m3)", "Total Earthwork (m3)", "Net Earthwork (m3)", "Pile Steel (t)", "Est. BOS Cost (USD)"]
        )
        for col, h_txt in enumerate(headers, 1):
            ws.cell(row=4, column=col, value=h_txt)
        _style_header(ws, 4, len(headers))
        zg = gr_obj.get("zero_grading") or {}
        cf = gr_obj.get("balanced_cut_fill") or {}
        comp_rows = [
            ("零场平 (仅调整桩长)" if is_zh else "Zero-Grading (Pile-Only)",
             float(zg.get("max_reveal_m") or 0.0), int(zg.get("overlimit_piles") or 0),
             0.0, 0.0, 0.0, 0.0, float(zg.get("steel_ton") or 0.0), float(zg.get("estimated_bos_usd") or 0.0)),
            ("挖填平衡场平" if is_zh else "Balanced Cut-and-Fill",
             float(cf.get("max_reveal_m") or 0.0), 0,
             float(cf.get("cut_m3") or 0.0), float(cf.get("fill_m3") or 0.0),
             float(cf.get("total_earthwork_m3") or 0.0), float(cf.get("net_earthwork_m3") or 0.0),
             float(cf.get("steel_ton") or 0.0), float(cf.get("estimated_bos_usd") or 0.0)),
        ]
        for r_i, row_v in enumerate(comp_rows, start=5):
            ws.cell(row=r_i, column=1, value=row_v[0]).font = _FONT_BOLD
            for col_i, fmt in ((2, "0.000"), (3, "#,##0"), (4, "#,##0.00"), (5, "#,##0.00"), (6, "#,##0.00"), (7, "#,##0.00"), (8, "#,##0.000"), (9, "#,##0.00")):
                c = ws.cell(row=r_i, column=col_i, value=row_v[col_i - 1])
                c.number_format = fmt
                c.font = _FONT_BODY
            for cc in range(1, 10):
                ws.cell(row=r_i, column=cc).border = _BORDER
        # Pile reveal histogram
        ws.cell(row=8, column=1, value="桩基外露高度分布直方图 (Zero-Grading)" if is_zh else "Pile Reveal Histogram (Zero-Grading)").font = _FONT_SECTION
        for col, h_txt in enumerate((["外露高度区间", "桩基数量 (根)", "占比 (%)"] if is_zh else ["Reveal Bin", "Pile Count", "Share (%)"]), 1):
            ws.cell(row=9, column=col, value=h_txt)
        _style_header(ws, 9, 3)
        hist = gr_obj.get("pile_reveal_histogram") or {}
        h_start = 10
        h_end = h_start + max(1, len(hist)) - 1
        for hi, (bin_k, bin_v) in enumerate(hist.items(), start=h_start):
            ws.cell(row=hi, column=1, value=_safe_text(bin_k)).font = _FONT_BOLD
            c_cnt = ws.cell(row=hi, column=2, value=int(bin_v))
            c_cnt.number_format = "#,##0"
            c_sh = ws.cell(row=hi, column=3, value=f"=IF(SUM($B${h_start}:$B${h_end})>0,B{hi}/SUM($B${h_start}:$B${h_end}),0)")
            c_sh.number_format = "0.0%"
            for cc in range(1, 4):
                ws.cell(row=hi, column=cc).border = _BORDER
        ws.freeze_panes = "A5"
        if auto_fit_fn:
            auto_fit_fn(ws)
        added_sheets.append(title_s11)

    # --- Sheet 12 (Optional High-Row-Count Telemetry / Spot Dispatch Stream via Rust OpenXML, v0.31.0) ---
    telem_rows = (prim_econ or {}).get("hourly_telemetry_rows")
    if not (isinstance(telem_rows, list) and len(telem_rows) >= 2):
        spot_tel = (bess_optimization or {}).get("spot_dispatch_telemetry") if isinstance(bess_optimization, dict) else None
        if isinstance(spot_tel, dict) and isinstance(spot_tel.get("exp_rates"), list) and len(spot_tel["exp_rates"]) >= 24:
            exp_r = spot_tel["exp_rates"]
            n_st = len(exp_r)
            dt_h = float(spot_tel.get("dt_hours") or 1.0)
            b_pw = spot_tel.get("bess_power_kw") if isinstance(spot_tel.get("bess_power_kw"), list) and len(spot_tel["bess_power_kw"]) == n_st else [0.0] * n_st
            b_soc = spot_tel.get("soc_pct") if isinstance(spot_tel.get("soc_pct"), list) and len(spot_tel["soc_pct"]) == n_st else [0.0] * n_st
            hdr = (
                ["步长序号", "年累计小时 (h)", f"上网电价 ({currency}/kWh)", "储能功率 (kW)", "储能 SOC (%)"]
                if is_zh
                else ["Step", "Elapsed Hour (h)", f"Export Price ({currency}/kWh)", "BESS Power (kW)", "BESS SOC (%)"]
            )
            telem_rows = [hdr] + [
                [i + 1, round(i * dt_h, 3), float(exp_r[i]), float(b_pw[i]), float(b_soc[i])]
                for i in range(n_st)
            ]
    if isinstance(telem_rows, list) and len(telem_rows) >= 2 and fast_sheets_out is not None:
        title_s12 = "逐时运行数据" if is_zh else "Hourly_Telemetry"
        wb.create_sheet(title_s12)
        fast_sheets_out[title_s12] = {
            "rows": telem_rows,
            "col_widths": [16.0] * len(telem_rows[0]),
            "freeze_row": 1,
        }
        added_sheets.append(title_s12)

    return added_sheets

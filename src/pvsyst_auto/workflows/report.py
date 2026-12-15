"""Interactive Plotly HTML engineering report generator (single-scenario and multi-scenario).

Combines streaming SFI CSV monthly/hourly analytics, deterministic physics diagnostics
(pvsyst_auto.engineering.diagnostics), and financial/TOU cashflow evaluation
(pvsyst_auto.engineering.economics) into a modern bilingual (zh/en) HTML report with
interactive Plotly charts (hover, zoom, pan, legend toggle, PNG export) and print-PDF CSS.
"""
from __future__ import annotations

from pvsyst_auto.contracts.requests import ReportRequest

from datetime import datetime, timezone
import html
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.energy.p50_p90 import compute_p50_p90_yields, resolve_p50_p90_config
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.native.cli import parse_batch_results
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.results import IRRAD_UNIT_KIND, RegularResultCsv, iter_aligned_result_rows, resolve_load_step
from pvsyst_auto.validation import finite_number as _finite
from pvsyst_auto.workflows.bess_dispatch import format_bess_accounting_html
from pvsyst_auto.workflows.report_layout import build_layout_figures, resolve_report_layout

_PR_SCALE = {"ratio": 1.0, "%": 0.01}

_I18N = {
    "zh": {
        "subtitle": "光伏系统工程仿真与经济性交互报告", "generated_at": "生成时间",
        "scenarios_count": "方案数量", "primary_label": "主展示方案",
        "kpi_yield": "首年发电量", "kpi_specific": "等效利用小时", "kpi_pr": "加权 PR",
        "kpi_lcoe": "度电成本 LCOE", "kpi_npv": "净现值 NPV", "kpi_irr": "内部收益率 IRR",
        "kpi_equity_irr": "资本金 IRR", "kpi_min_dscr": "最低偿债备付率 DSCR",
        "kpi_payback": "静态回收期", "kpi_demand_savings": "年需量电费节省", "kpi_diag": "物理诊断",
        "status_ok": "诊断通过", "status_review": "需工程复核",
        "sec_monthly": "月度发电量与性能比 (PR)", "sec_losses": "光伏系统能量损失瀑布图",
        "sec_typical_day": "典型 24 小时功率与分时电价曲线", "sec_demand": "两部制月度最大需量削峰对比",
        "sec_cashflow": "全生命周期累计现金流与财务对比", "sec_sensitivity": "财务敏感性分析龙卷风图 (NPV)",
        "sec_bess_opt": "光储容量寻优收益热力图与 Pareto 前沿", "sec_batch_sweep": "参数扫描寻优曲线 (批处理结果)",
        "sec_p50": "发电量超越概率分布 (P50 / P75 / P90 / P99)",
        "kpi_p90_yield": "P90 年发电量", "kpi_uncertainty": "综合不确定度",
        "kpi_p90_dscr": "P90 最低 DSCR", "kpi_p90_llcr": "P90 LLCR",
        "p50_prob_axis": "超越概率 P (%)", "p50_yield_axis": "年发电量 (kWh)",
        "sec_layout_2d": "场址总平面布置与阵列分布图 (2D)", "sec_layout_3d": "三维地形与光伏阵列预览图 (3D)",
        "batch_opt_label": "最优点", "sec_ranking": "多方案综合排名对比表", "sec_diag": "物理与时序诊断明细",
        "demand_base": "基准最大需量 (kW)", "demand_actual": "加装光储后最大需量 (kW)",
        "sens_factor_labels": {"tariff": "电价水平", "capex": "初始投资 CAPEX", "yield": "年发电量 / 辐照", "degradation": "衰减率"},
        "sens_low": "下调", "sens_high": "上调",
        "bess_cap_axis": "储能容量 (kWh)", "bess_pcs_axis": "PCS 功率 (kW)",
        "bess_pareto_capex": "总投资 CAPEX", "bess_pareto_metric": "净现值 NPV",
        "no_findings": "未检出异常告警，所有物理与时序指标均处于正常阈值内。",
        "col_rank": "排名", "col_scenario": "方案", "col_yield": "首年发电 (kWh)",
        "col_pr": "加权 PR (%)", "col_capex": "总投资 CAPEX", "col_lcoe": "LCOE",
        "col_npv": "NPV", "col_irr": "IRR (%)", "col_payback": "回收期 (年)",
        "col_sev": "严重级", "col_code": "诊断码", "col_metric": "指标", "col_obs": "实测 / 阈值", "col_msg": "说明与建议",
        "months": ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"],
        "wf_array": "阵列直流输出 (EArray)", "wf_clip": "逆变器超功率限发 (-IL_Pmax)",
        "wf_vlim": "电压/电流限制损失 (-IL_V/I)", "wf_shd": "电学阴影失配 (-ShdElec)",
        "wf_curt": "电网限发 (-EGrdLim)", "wf_other": "逆变转换及其他损益", "wf_grid": "上网/可用交流电量 (E_Grid)",
        "yr_unit": "年", "hour_axis": "小时 (0..23)", "power_axis": "平均功率 (kW)",
        "tariff_axis": "电价", "cum_nom": "累计名义现金流", "cum_disc": "累计折现现金流",
    },
    "en": {
        "subtitle": "PV Engineering Simulation & Financial Interactive Report", "generated_at": "Generated",
        "scenarios_count": "Scenarios", "primary_label": "Primary scenario",
        "kpi_yield": "Year-1 Yield", "kpi_specific": "Specific Yield", "kpi_pr": "Weighted PR",
        "kpi_lcoe": "LCOE", "kpi_npv": "NPV", "kpi_irr": "IRR",
        "kpi_equity_irr": "Equity IRR", "kpi_min_dscr": "Min DSCR",
        "kpi_payback": "Simple Payback", "kpi_demand_savings": "Annual Demand Savings", "kpi_diag": "Diagnostics",
        "status_ok": "Healthy", "status_review": "Needs Review",
        "sec_monthly": "Monthly Generation & Performance Ratio (PR)", "sec_losses": "PV Energy Loss Waterfall",
        "sec_typical_day": "Typical 24-Hour Power & TOU Tariff Profile", "sec_demand": "Monthly Peak Demand Shaving Comparison",
        "sec_cashflow": "Lifetime Cumulative Cashflow & Financial Comparison", "sec_sensitivity": "Financial Sensitivity Tornado Chart (NPV)",
        "sec_bess_opt": "PV+BESS Sizing Heatmap & Pareto Frontier", "sec_batch_sweep": "Parametric Batch Sweep Curves",
        "sec_p50": "Annual Yield Exceedance Probability (P50 / P75 / P90 / P99)",
        "kpi_p90_yield": "P90 Yield", "kpi_uncertainty": "Combined Uncertainty",
        "kpi_p90_dscr": "P90 Min DSCR", "kpi_p90_llcr": "P90 LLCR",
        "p50_prob_axis": "Exceedance Probability P (%)", "p50_yield_axis": "Annual Yield (kWh)",
        "sec_layout_2d": "Site Plan-View & PV Array Layout (2D)", "sec_layout_3d": "3D Terrain & PV Array Preview (3D)",
        "batch_opt_label": "Optimum", "sec_ranking": "Multi-Scenario Ranking Summary", "sec_diag": "Physics & Time-Series Diagnostics",
        "demand_base": "Baseline Peak Demand (kW)", "demand_actual": "Post-PV/BESS Peak Demand (kW)",
        "sens_factor_labels": {"tariff": "Tariff Rate", "capex": "Initial CAPEX", "yield": "Annual Yield / Irradiance", "degradation": "Degradation Rate"},
        "sens_low": "Downside", "sens_high": "Upside",
        "bess_cap_axis": "BESS Energy (kWh)", "bess_pcs_axis": "PCS Power (kW)",
        "bess_pareto_capex": "Total CAPEX", "bess_pareto_metric": "NPV",
        "no_findings": "No anomalies detected; all physics and time-series checks are within thresholds.",
        "col_rank": "Rank", "col_scenario": "Scenario", "col_yield": "Year-1 Yield (kWh)",
        "col_pr": "Weighted PR (%)", "col_capex": "CAPEX", "col_lcoe": "LCOE",
        "col_npv": "NPV", "col_irr": "IRR (%)", "col_payback": "Payback (yr)",
        "col_sev": "Severity", "col_code": "Code", "col_metric": "Metric", "col_obs": "Observed / Threshold", "col_msg": "Details & Recommendations",
        "months": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
        "wf_array": "DC Array Energy (EArray)", "wf_clip": "Inverter Clipping (-IL_Pmax)",
        "wf_vlim": "Voltage/Current Limits (-IL_V/I)", "wf_shd": "Electrical Shading (-ShdElec)",
        "wf_curt": "Grid Curtailment (-EGrdLim)", "wf_other": "Inverter Conversion & Balance", "wf_grid": "Net AC Grid Energy (E_Grid)",
        "yr_unit": "yr", "hour_axis": "Hour of Day (0..23)", "power_axis": "Average Power (kW)",
        "tariff_axis": "Tariff", "cum_nom": "Cumulative Nominal Cashflow", "cum_disc": "Cumulative Discounted Cashflow",
    },
}


def _resolve_csv(workspace: Path | None, csv_name: str) -> Path:
    if workspace is not None:
        safe = safe_filename(csv_name, ".csv")
        for folder in ("Results", "UserHourly"):
            if (cand := workspace_file(workspace, folder, safe, ".csv")).is_file():
                return cand
        raise FileNotFoundError(f"Result CSV not found in Results/ or UserHourly/: {safe}")
    p = Path(csv_name)
    if p.suffix.lower() != ".csv":
        raise ValueError("Expected a .csv file")
    if not p.is_file():
        raise FileNotFoundError(f"Result CSV not found: {p}")
    return p


def _summarize_csv_for_report(csv_path: Path) -> dict[str, Any]:
    """Single streaming pass to extract monthly PV yield/PR and loss-chain totals for charts."""
    return _summarize_multi_csv_for_report([csv_path], [1.0])


def _summarize_multi_csv_for_report(csv_paths: list[Path], weights: list[float]) -> dict[str, Any]:
    """Single streaming pass over one or more aligned SFI CSVs for merged monthly yield/PR and losses."""
    if not csv_paths or len(csv_paths) != len(weights):
        raise ValueError("csv_paths and weights must be non-empty lists of identical length")
    readers = [
        RegularResultCsv(
            p, empty_message=f"Result CSV {p.name} has no data rows",
            irregular_message=f"Result CSV {p.name} timestamps do not have a regular cadence (missing, duplicate, or out-of-order rows); cannot compute monthly energy or losses reliably",
            required_any_of=("EToGrid", "E_Grid"),
            missing_required_message=f"Result CSV {p.name} must include E_Grid or EToGrid for report generation",
        )
        for p in csv_paths
    ]
    per_meta: list[dict[str, Any]] = []
    has_load = any_uninferable = False
    month_uninferable = dict.fromkeys(range(1, 13), False)
    month_verified_load = dict.fromkeys(range(1, 13), False)
    stats_warnings: list[str] = []
    monthly_pv_kwh = dict.fromkeys(range(1, 13), 0.0)
    monthly_sc_kwh = dict.fromkeys(range(1, 13), 0.0)
    monthly_exp_kwh = dict.fromkeys(range(1, 13), 0.0)
    monthly_imp_kwh = dict.fromkeys(range(1, 13), 0.0)
    monthly_bpk_kw = dict.fromkeys(range(1, 13), 0.0)
    monthly_apk_kw = dict.fromkeys(range(1, 13), 0.0)
    monthly_pr_num = dict.fromkeys(range(1, 13), 0.0)
    monthly_pr_den = dict.fromkeys(range(1, 13), 0.0)
    loss_cols = ("EArray", "E_Grid", "EToGrid", "IL_Pmax", "IL_Vmax", "IL_Vmin", "IL_Imax", "ShdElec", "EGrdLim", "EUnused")
    loss_kwh_sums: dict[str, float] = {}
    loss_seen: set[str] = set()

    for stamp, _, items in iter_aligned_result_rows(readers):
        if not per_meta:
            for r in readers:
                idx = r.idx
                per_meta.append({
                    "reader": r, "idx": idx, "export_col": "EToGrid" if "EToGrid" in idx else "E_Grid",
                    "has_load": "E_User" in idx, "has_import": "EFrGrid" in idx, "has_solar": "E_Solar" in idx,
                    "has_signed_net": "E_Grid" in idx, "pr_scale": _PR_SCALE.get(r.units.get("PR", ""), 1.0),
                })
                for lc in loss_cols:
                    if lc in idx:
                        loss_seen.add(lc)
                        loss_kwh_sums.setdefault(lc, 0.0)
            has_load = any(m["has_load"] for m in per_meta)
            if has_load and any(m["has_load"] and not m["has_import"] and not m["has_solar"] and not m["has_signed_net"] for m in per_meta):
                any_uninferable = True

        step_load_kw, step_imp_kw = 0.0, 0.0
        for meta, w, (_, row_data, dt_k) in zip(per_meta, weights, items):
            idx, reader_k = meta["idx"], meta["reader"]
            for lc in loss_cols:
                if lc in idx:
                    loss_kwh_sums[lc] += w * reader_k.cell_kwh(row_data, lc, dt_k)
            raw_eg = reader_k.cell_kwh(row_data, meta["export_col"], dt_k)
            e_exp = max(0.0, raw_eg)
            if meta["has_load"]:
                e_user = max(0.0, reader_k.cell_kwh(row_data, "E_User", dt_k))
                step_load_kw += w * (e_user / dt_k if dt_k > 0 else 0.0)
                e_imp, e_sc, step_ok = resolve_load_step(
                    reader_k, row_data, dt_k, has_import=meta["has_import"],
                    has_solar=meta["has_solar"], has_signed_net=meta["has_signed_net"], e_user_k=e_user,
                )
                if step_ok:
                    monthly_pv_kwh[stamp.month] += w * (e_exp + e_sc)
                    monthly_sc_kwh[stamp.month] += w * e_sc
                    monthly_imp_kwh[stamp.month] += w * e_imp
                    step_imp_kw += w * (e_imp / dt_k if dt_k > 0 else 0.0)
                    month_verified_load[stamp.month] = True
                else:
                    any_uninferable = True
                    month_uninferable[stamp.month] = True
                    monthly_pv_kwh[stamp.month] += w * e_exp
                monthly_exp_kwh[stamp.month] += w * e_exp
            else:
                monthly_pv_kwh[stamp.month] += w * e_exp
                monthly_exp_kwh[stamp.month] += w * e_exp

            if "PR" in idx and "GlobInc" in idx:
                gi, pr = row_data[idx["GlobInc"]], row_data[idx["PR"]]
                if isinstance(gi, (int, float)) and math.isfinite(gi) and gi > 0 and isinstance(pr, (int, float)) and math.isfinite(pr):
                    unit = reader_k.units.get("GlobInc", "")
                    if (info := IRRAD_UNIT_KIND.get(unit)) is None:
                        raise ValueError(f"GlobInc requires an irradiance or irradiation unit, got {unit!r}")
                    weight = w * gi * info[0] * (dt_k if info[1] else 1.0)
                    monthly_pr_num[stamp.month] += weight * float(pr) * meta["pr_scale"]
                    monthly_pr_den[stamp.month] += weight
        if has_load:
            monthly_bpk_kw[stamp.month] = max(monthly_bpk_kw[stamp.month], step_load_kw)
            monthly_apk_kw[stamp.month] = max(monthly_apk_kw[stamp.month], step_imp_kw)

    if has_load and any_uninferable:
        stats_warnings.append("One or more CSVs include E_User without valid EFrGrid, E_Solar, or E_Grid readings; uninferable self-consumption, grid import, and actual peak are left blank.")
    rows = readers[0].rows_count
    step_hours = (readers[0].step_minutes if readers[0].step_minutes else 60.0) / 60.0
    total_pr_den = sum(monthly_pr_den.values())
    overall_weighted_pr = (sum(monthly_pr_num.values()) / total_pr_den) if total_pr_den > 0 else None
    return {
        "rows": rows, "step_minutes": step_hours * 60.0, "has_load": has_load, "warnings": stats_warnings,
        "monthly_kwh": [round(monthly_pv_kwh[m], 2) for m in range(1, 13)],
        "monthly_self_consumed_kwh": [None if (month_uninferable[m] and not month_verified_load[m]) else round(monthly_sc_kwh[m], 2) for m in range(1, 13)],
        "monthly_export_kwh": [round(monthly_exp_kwh[m], 2) for m in range(1, 13)],
        "monthly_grid_import_kwh": [None if month_uninferable[m] else round(monthly_imp_kwh[m], 2) for m in range(1, 13)],
        "monthly_baseline_peak_kw": [round(monthly_bpk_kw[m], 2) for m in range(1, 13)],
        "monthly_actual_peak_kw": [None if month_uninferable[m] else round(monthly_apk_kw[m], 2) for m in range(1, 13)],
        "monthly_pr_pct": [round((monthly_pr_num[m] / monthly_pr_den[m]) * 100.0, 2) if monthly_pr_den[m] > 0 else None for m in range(1, 13)],
        "overall_weighted_pr": round(overall_weighted_pr, 4) if overall_weighted_pr is not None else None,
        "losses_kwh": {col: round(loss_kwh_sums[col], 2) for col in loss_cols if col in loss_seen},
        "annual_e_grid_kwh": round(sum(monthly_pv_kwh.values()), 2),
    }


def _plotly_div(fig, *, include_js: bool | str) -> str:
    return fig.to_html(full_html=False, include_plotlyjs=include_js, config={"responsive": True, "displaylogo": False})


def _fmt_num(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    return "—" if (val is None or not math.isfinite(val)) else f"{val:,.{decimals}f}{suffix}"


def _resolve_batch_csv(workspace: Path | None, batch_summary_csv: str) -> Path:
    if workspace is not None:
        safe = safe_filename(batch_summary_csv, ".csv")
        if (cand := workspace_file(workspace, "UserBatch", safe, ".csv")).is_file():
            return cand
        raise FileNotFoundError(f"Batch summary CSV not found in UserBatch/: {safe}")
    p = Path(batch_summary_csv)
    if p.suffix.lower() != ".csv":
        raise ValueError("Expected a .csv file for batch_summary_csv")
    if not p.is_file():
        raise FileNotFoundError(f"Batch summary CSV not found: {p}")
    return p


def _try_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and math.isfinite(val):
        return float(val)
    if isinstance(val, str):
        try:
            num = float(val.strip().replace(",", "."))
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _build_batch_sweep_figure(parsed_batch: dict[str, Any], *, palette: list[str], opt_label: str):
    """Build a Plotly dual-axis parametric curve figure from parse_batch_results()."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    rows = [r for r in (parsed_batch.get("scenarios") or ()) if not r.get("error") and isinstance(r.get("values"), dict)]
    if not rows:
        return None
    units = parsed_batch.get("units") or {}
    out_metric = "E_Grid" if any(_try_float(r["values"].get("E_Grid")) is not None for r in rows) else next(
        (k for k in rows[0]["values"] if any(_try_float(r["values"].get(k)) is not None for r in rows)), None
    )
    if out_metric is None:
        return None
    has_pr = out_metric != "PR" and any(_try_float(r["values"].get("PR")) is not None for r in rows)
    pr_unit = units.get("PR", "")

    def pr_pct(value):
        v = _try_float(value)
        return v * 100 if v is not None and (pr_unit == "ratio" or (not pr_unit and v <= 1.5)) else v

    param_keys = list(dict.fromkeys(k for r in rows for k in (r.get("parameters") or ())))
    varied = [k for k in param_keys if len({str((r.get("parameters") or {}).get(k, "")).strip() for r in rows}) > 1]
    fig = make_subplots(specs=[[{"secondary_y": has_pr}]])
    y_unit = units.get(out_metric, "")
    y_title = f"{out_metric} ({y_unit})" if y_unit else out_metric

    if not varied:
        xs = [str(r.get("id") or f"SIM_{i + 1}") for i, r in enumerate(rows)]
        fig.add_trace(go.Scatter(name=y_title, x=xs, y=[_try_float(r["values"].get(out_metric)) for r in rows],
                                 mode="lines+markers", line=dict(color=palette[0], width=2.5)), secondary_y=False)
        if has_pr:
            fig.add_trace(go.Scatter(name="PR (%)", x=xs, y=[pr_pct(r["values"].get("PR")) for r in rows],
                                     mode="lines+markers", line=dict(color="#059669", width=2, dash="dash")), secondary_y=True)
        x_title = "Scenario"
    elif len(varied) == 1:
        x_key = varied[0]
        points = []
        for idx_r, r in enumerate(rows):
            raw_x = (r.get("parameters") or {}).get(x_key)
            num_x, y_val = _try_float(raw_x), _try_float(r["values"].get(out_metric))
            if y_val is not None:
                points.append((num_x if num_x is not None else idx_r, raw_x if num_x is None else num_x, y_val, pr_pct(r["values"].get("PR"))))
        points.sort(key=lambda item: item[0])
        xs, ys = [p[1] for p in points], [p[2] for p in points]
        fig.add_trace(go.Scatter(name=y_title, x=xs, y=ys, mode="lines+markers", line=dict(color=palette[0], width=2.5), marker=dict(size=8)), secondary_y=False)
        if points:
            best = max(points, key=lambda p: p[2])
            fig.add_trace(go.Scatter(name=f"{opt_label} ({best[1]})", x=[best[1]], y=[best[2]], mode="markers", marker=dict(symbol="star", size=14, color="#dc2626")), secondary_y=False)
        if has_pr and any(p[3] is not None for p in points):
            fig.add_trace(go.Scatter(name="PR (%)", x=xs, y=[p[3] for p in points], mode="lines+markers", line=dict(color="#059669", width=2, dash="dash")), secondary_y=True)
        x_title = x_key
    else:
        x_key = varied[0]
        groups: dict[tuple[str, ...], list[tuple[float, Any, float, float | None]]] = {}
        for idx_r, r in enumerate(rows):
            params = r.get("parameters") or {}
            raw_x = params.get(x_key)
            num_x, y_val = _try_float(raw_x), _try_float(r["values"].get(out_metric))
            if y_val is not None:
                group = tuple(str(params.get(k, "")) for k in varied[1:])
                groups.setdefault(group, []).append((num_x if num_x is not None else idx_r, raw_x if num_x is None else num_x, y_val, pr_pct(r["values"].get("PR"))))
        for g_idx, (group, pts) in enumerate(sorted(groups.items())):
            g_lbl = ", ".join(f"{k}={v}" for k, v in zip(varied[1:], group))
            pts.sort(key=lambda item: item[0])
            color = palette[g_idx % len(palette)]
            fig.add_trace(go.Scatter(name=f"{g_lbl} ({out_metric})", x=[p[1] for p in pts], y=[p[2] for p in pts], mode="lines+markers", line=dict(color=color, width=2.5)), secondary_y=False)
            if has_pr and any(p[3] is not None for p in pts):
                fig.add_trace(go.Scatter(name=f"{g_lbl} PR (%)", x=[p[1] for p in pts], y=[p[3] for p in pts], mode="lines", line=dict(color=color, width=1.8, dash="dot")), secondary_y=True)
        x_title = x_key

    fig.update_layout(template="plotly_white", height=420, margin=dict(l=60, r=55, t=35, b=50), xaxis_title=x_title,
                      legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
    fig.update_yaxes(title_text=y_title, secondary_y=False)
    if has_pr:
        fig.update_yaxes(title_text="PR (%)", secondary_y=True)
    return fig


def _build_p50_exceedance_figure(p50_entries: list[tuple[str, dict[str, Any]]], *, palette: list[str], t: dict[str, Any]):
    """Build an interactive Plotly exceedance probability curve (P50/P75/P90/P99)."""
    import plotly.graph_objects as go

    if not p50_entries:
        return None
    fig = go.Figure()
    for i, (label, p50_data) in enumerate(p50_entries):
        curve = p50_data.get("exceedance_curve") or []
        if not curve:
            continue
        color = palette[i % len(palette)]
        xs = [pt["probability_pct"] for pt in curve]
        ys = [pt["annual_yield_kwh"] for pt in curve]
        fig.add_trace(go.Scatter(
            name=f"{label} (±{p50_data['combined_uncertainty_pct']:.2f}%)",
            x=xs, y=ys, mode="lines",
            fill="tozeroy" if (i == 0 and len(p50_entries) == 1) else None,
            line=dict(color=color, width=2.5),
        ))
        mx = [50, 75, 90, 99]
        my = [p50_data["yields_kwh"][f"P{p}"] for p in mx]
        fig.add_trace(go.Scatter(
            name=f"{label} P50/P75/P90/P99",
            x=mx, y=my,
            mode="markers+text" if i == 0 else "markers",
            text=[f"P{p}: {y:,.0f}" for p, y in zip(mx, my)] if i == 0 else None,
            textposition="top right",
            marker=dict(size=9, symbol="diamond", color=color),
        ))
    fig.add_vline(x=50, line_width=1, line_dash="dash", line_color="#64748b")
    fig.add_vline(x=90, line_width=1.5, line_dash="dash", line_color="#dc2626")
    fig.update_layout(
        template="plotly_white", height=400, margin=dict(l=65, r=30, t=30, b=50),
        xaxis_title=t["p50_prob_axis"], yaxis_title=t["p50_yield_axis"],
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
    )
    return fig


def generate_report(*, config: ReportRequest | None = None, **options) -> dict[str, Any]:
    """Generate an engineering report from typed options or legacy keyword arguments."""
    if config is not None and options:
        raise TypeError("Pass config or report keywords, not both")
    return render_report(config if config is not None else ReportRequest(**options))


def render_report(options: ReportRequest) -> dict[str, Any]:
    """Generate an interactive Plotly HTML engineering report under workspace/Results."""
    if options.language not in ("zh", "en"):
        raise ValueError("language must be 'zh' or 'en'")
    if options.plotlyjs not in ("cdn", "embed"):
        raise ValueError("plotlyjs must be 'cdn' or 'embed'")
    if not isinstance(options.title, str) or not options.title.strip() or len(options.title) > 200:
        raise ValueError("title must be 1..200 characters")
    if not isinstance(options.scenarios, list) or not 1 <= len(options.scenarios) <= 20:
        raise ValueError("scenarios must contain 1..20 scenario entries")
    if type(options.overwrite) is not bool or type(options.dry_run) is not bool or type(options.include_3d_layout) is not bool:
        raise ValueError("overwrite, dry_run, and include_3d_layout must be strict booleans")
    if options.layout_preview is not None and not isinstance(options.layout_preview, dict):
        raise ValueError("layout_preview must be an object")

    out_path = workspace_file(options.workspace, "Results", safe_filename(options.output_name, ".html"), ".html") if options.workspace is not None else Path(options.output_name)
    if out_path.exists() and not options.overwrite: raise FileExistsError(f"Report already exists: {out_path.name}; choose a new output_name or set overwrite=true")
    excel_path: Path | None = None
    if options.excel_output_name is not None:
        if not isinstance(options.excel_output_name, str) or not options.excel_output_name.strip(): raise ValueError("excel_output_name must be a non-empty string when provided")
        excel_path = workspace_file(options.workspace, "Results", safe_filename(options.excel_output_name, ".xlsx"), ".xlsx") if options.workspace is not None else Path(options.excel_output_name)
        if excel_path.exists() and not options.overwrite: raise FileExistsError(f"Excel report already exists: {excel_path.name}; choose a new excel_output_name or set overwrite=true")
    from pvsyst_auto.workflows.preview_html import resolve_report_preview_path
    preview_3d_path = resolve_report_preview_path(interactive_3d_name=options.interactive_3d_name, workspace=options.workspace, report_path=out_path, excel_path=excel_path, overwrite=options.overwrite)

    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    top_p50_explicit = options.p50_p90 is not None or options.uncertainty is not None
    top_p50 = resolve_p50_p90_config(options.p50_p90, options.uncertainty)
    fin_p50 = resolve_p50_p90_config(options.financial.get("p50_p90"), options.financial.get("uncertainty")) if isinstance(options.financial, dict) else None
    t = _I18N[options.language]
    parsed_scenarios: list[dict[str, Any]] = []
    econ_inputs: list[dict[str, Any]] = []
    raw_by_label: dict[str, dict[str, Any]] = {}
    seen_labels: set[str] = set()
    for idx_s, sc in enumerate(options.scenarios):
        if not isinstance(sc, dict):
            raise ValueError(f"scenarios[{idx_s}] must be an object")
        label = str(sc.get("label") or f"Scenario_{idx_s + 1}").strip()
        if label in seen_labels:
            raise ValueError(f"Duplicate scenario label {label!r}; scenario labels must be unique")
        seen_labels.add(label)
        raw_by_label[label] = sc
        csv_name, csv_names, proj, var = sc.get("csv_name"), sc.get("csv_names"), sc.get("project"), sc.get("variant")
        if csv_name and csv_names:
            raise ValueError(f"scenarios[{idx_s}] ({label}): specify either csv_name or csv_names, not both")
        if csv_names:
            if not isinstance(csv_names, list) or not 1 <= len(csv_names) <= 20:
                raise ValueError(f"scenarios[{idx_s}] ({label}): csv_names must contain 1..20 entries")
            csv_paths = [_resolve_csv(options.workspace, name) for name in csv_names]
            raw_weights = sc.get("csv_weights")
            if raw_weights is None:
                weights = [1.0] * len(csv_paths)
            else:
                if not isinstance(raw_weights, list) or len(raw_weights) != len(csv_paths):
                    raise ValueError(f"scenarios[{idx_s}] ({label}): csv_weights length must match csv_names")
                weights = [_finite(w, f"scenarios[{idx_s}].csv_weights[{wi}]", minimum=1e-9) for wi, w in enumerate(raw_weights)]
            csv_stats = _summarize_multi_csv_for_report(csv_paths, weights)
            member_diags = [diagnose_simulation_csv(p, store=None, project=None, variant=None, thresholds=options.thresholds) for p in csv_paths]
            merged_findings = [
                {**f, "message": f"[{p.name}] {f.get('message', '')}"} if len(csv_paths) > 1 else dict(f)
                for p, d in zip(csv_paths, member_diags) for f in (d.get("findings") or ())
            ]
            diag = {
                "status": "blocked" if any(d.get("status") == "blocked" for d in member_diags) else "ok",
                "needs_review": any(bool(d.get("needs_review")) for d in member_diags),
                "finding_count": len(merged_findings), "findings": merged_findings, "weighted_pr": csv_stats.get("overall_weighted_pr"),
            }
            csv_label = ", ".join(p.name for p in csv_paths)
            econ_entry: dict[str, Any] = {"label": label, "csv_paths": csv_paths, "csv_weights": weights}
        else:
            if not csv_name:
                raise ValueError(f"scenarios[{idx_s}] ({label}) requires csv_name or csv_names")
            if sc.get("csv_weights") is not None:
                raise ValueError(f"scenarios[{idx_s}] ({label}): csv_weights requires csv_names")
            csv_path = _resolve_csv(options.workspace, csv_name)
            diag = diagnose_simulation_csv(csv_path, store=options.store if (proj and var) else None, project=proj, variant=var, thresholds=options.thresholds)
            strict_diag = diagnose_simulation_csv(csv_path, store=options.store if (proj and var) else None, project=proj, variant=var) if options.thresholds else diag
            csv_stats, csv_label, econ_entry = _summarize_csv_for_report(csv_path), csv_path.name, {"label": label, "csv_path": csv_path}
        if sc.get("layout_preview") is not None and not isinstance(sc["layout_preview"], dict):
            raise ValueError(f"scenarios[{idx_s}] ({label}): layout_preview must be an object")
        if sc.get("include_3d_layout") is not None and type(sc["include_3d_layout"]) is not bool:
            raise ValueError(f"scenarios[{idx_s}] ({label}): include_3d_layout must be a strict boolean")
        parsed_scenarios.append({
            "label": label, "csv_name": csv_label, "csv_paths": csv_paths if csv_names else [csv_path], "csv_weights": weights if csv_names else None,
            "project": proj, "variant": var, "capex_total": sc.get("capex_total"), "installed_dc_kw": sc.get("installed_dc_kw"),
            "battery_kwh": sc.get("battery_kwh"), "layout_preview": sc.get("layout_preview"), "include_3d_layout": bool(sc.get("include_3d_layout", False)),
            "stats": csv_stats, "diagnostics": diag, "strict_diagnostics": strict_diag if not csv_names else diag,
        })
        for k in ("installed_dc_kw", "battery_kwh", "pcs_kw", "capex_total", "annual_opex", "replacement_events", "uncertainty"):
            if sc.get(k) is not None:
                econ_entry[k] = sc[k]
        if isinstance(sc.get("p50_p90"), dict) and not ("yields_kwh" in sc["p50_p90"] and "exceedance_curve" in sc["p50_p90"]):
            econ_entry["p50_p90"] = sc["p50_p90"]
        econ_inputs.append(econ_entry)

    econ_rank = options.rank_by if options.rank_by in (
        "npv", "irr", "equity_irr", "lcoe", "simple_payback_years", "discounted_payback_years", "year1_net_benefit",
    ) else "npv"
    econ_result = evaluate_economics(
        workspace=options.workspace, scenarios=econ_inputs, ageing_batch_csv=options.ageing_batch_csv, financial=options.financial, tariff=options.tariff,
        sensitivity=options.sensitivity, monte_carlo=options.monte_carlo, p50_p90=options.p50_p90, uncertainty=options.uncertainty, rank_by=econ_rank, include_cashflow_schedule=True,
    ) if (options.financial is not None or options.tariff is not None) else None
    econ_by_label = {s["label"]: s for s in (econ_result["scenarios"] if econ_result else ())}

    p50_entries: list[tuple[str, dict[str, Any]]] = []
    for sc in parsed_scenarios:
        lbl = sc["label"]
        raw_sc = raw_by_label[lbl]
        p50_data = (econ_by_label.get(lbl) or {}).get("p50_p90")
        if p50_data is None:
            cand = raw_sc.get("p50_p90") or (raw_sc.get("metrics") or {}).get("p50_p90")
            if isinstance(cand, dict) and "yields_kwh" in cand and "exceedance_curve" in cand:
                p50_data = cand
            else:
                sc_p50_explicit = raw_sc.get("p50_p90") is not None or raw_sc.get("uncertainty") is not None
                cfg = resolve_p50_p90_config(raw_sc.get("p50_p90"), raw_sc.get("uncertainty")) if (
                    sc_p50_explicit
                ) else (top_p50 if top_p50_explicit else fin_p50)
                if cfg is not None:
                    p50_data = compute_p50_p90_yields(
                        sc["stats"]["annual_e_grid_kwh"], cfg, installed_dc_kw=sc.get("installed_dc_kw"),
                    )
        if p50_data is not None:
            p50_entries.append((lbl, p50_data))

    palette = ["#2563eb", "#059669", "#d97706", "#7c3aed", "#dc2626", "#0891b2"]
    sweep_csv = options.batch_summary_csv or options.ageing_batch_csv
    fig_batch = _build_batch_sweep_figure(parse_batch_results(_resolve_batch_csv(options.workspace, sweep_csv), columns=None),
                                          palette=palette, opt_label=t["batch_opt_label"]) if sweep_csv else None
    def _sc_yield(sc: dict[str, Any]) -> float:
        e_row = econ_by_label.get(sc["label"])
        return float(e_row["year1_energy_kwh"]) if e_row is not None else round(float(sc["stats"]["annual_e_grid_kwh"]), 2)

    if options.rank_by == "annual_yield_kwh":
        best_label = max(parsed_scenarios, key=_sc_yield)["label"]
    elif options.rank_by == "specific_yield":
        best_label = max(
            parsed_scenarios,
            key=lambda sc: (_sc_yield(sc) / sc["installed_dc_kw"]) if sc.get("installed_dc_kw") else 0.0,
        )["label"]
    else:
        best_label = econ_result["best_scenario"] if econ_result is not None else max(parsed_scenarios, key=_sc_yield)["label"]
    primary = next((sc for sc in parsed_scenarios if sc["label"] == best_label), parsed_scenarios[0])
    from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate, merge_verification_gates
    from pvsyst_auto.workflows.closed_loop_verify import render_ab_retry_html, render_confidence_gate_html, render_dual_accounting_html, render_storage_scope
    sc_red_labels = {
        sc["label"] for sc in parsed_scenarios
        if evaluate_verification_gate(sc.get("strict_diagnostics") or sc["diagnostics"], provenance=options.provenance)["red_count"] > 0
    }
    from pvsyst_auto.workflows._run_evidence import evaluate_run_gate
    server_gate = evaluate_run_gate(primary.get("strict_diagnostics") or primary["diagnostics"], provenance=options.provenance, store=options.store,
                                    csv_path=primary["csv_paths"][0] if len(primary["csv_paths"]) == 1 else None,
                                    project=primary["project"], variant=primary["variant"])
    active_gate = merge_verification_gates(server_gate, options.verification_gate) if options.verification_gate is not None or options.provenance is not None or server_gate["red_count"] > 0 else None
    suppress_econ = bool(active_gate and active_gate.get("suppress_headline_economics"))
    primary_suffix = f" ({primary['label']})" if len(parsed_scenarios) > 1 else ""
    resolved_layout, eff_include_3d, layout_suffix = resolve_report_layout(
        primary_scenario=primary, all_scenarios=parsed_scenarios,
        top_layout_preview=options.layout_preview, top_include_3d=options.include_3d_layout,
        store=options.store, workspace=options.workspace, dry_run=options.dry_run,
    )
    fig_layout_2d, fig_layout_3d = build_layout_figures(
        resolved_layout, language=options.language, include_3d=eff_include_3d, palette=palette,
    )
    if options.dry_run:
        return {
            "status": "ready", "dry_run": True, "report_path": str(out_path), "verification_gate": active_gate,
            "excel_report_path": str(excel_path) if excel_path is not None else None,
            "scenario_count": len(parsed_scenarios), "language": options.language, "plotlyjs": options.plotlyjs,
            "has_economics": econ_result is not None, "has_batch_sweep": fig_batch is not None,
            "has_p50_p90": bool(p50_entries),
            "has_layout_2d": fig_layout_2d is not None, "has_layout_3d": fig_layout_3d is not None,
            "has_excel_report": excel_path is not None,
        }

    js_first, js_used = (True if options.plotlyjs == "embed" else "cdn"), False

    def next_js():
        nonlocal js_used
        if not js_used:
            js_used = True
            return js_first
        return False

    chart_sections: list[tuple[str, str]] = []
    fig_monthly = make_subplots(specs=[[{"secondary_y": True}]])
    months = t["months"]
    for i, sc in enumerate(parsed_scenarios):
        color = palette[i % len(palette)]
        fig_monthly.add_trace(go.Bar(name=f"{sc['label']} (kWh)", x=months, y=sc["stats"]["monthly_kwh"], marker_color=color, opacity=0.85), secondary_y=False)
        if any(v is not None for v in sc["stats"]["monthly_pr_pct"]):
            fig_monthly.add_trace(go.Scatter(name=f"{sc['label']} PR (%)", x=months, y=sc["stats"]["monthly_pr_pct"], mode="lines+markers", line=dict(color=color, width=2.5)), secondary_y=True)
    fig_monthly.update_layout(barmode="group", template="plotly_white", height=420, margin=dict(l=55, r=55, t=30, b=45),
                              legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
    fig_monthly.update_yaxes(title_text="kWh", secondary_y=False)
    fig_monthly.update_yaxes(title_text="PR (%)", range=[0, 115], secondary_y=True)
    chart_sections.append((t["sec_monthly"], _plotly_div(fig_monthly, include_js=next_js())))

    losses = primary["stats"]["losses_kwh"]
    if "EArray" in losses and ("E_Grid" in losses or "EToGrid" in losses):
        e_arr = losses["EArray"]
        e_grd = primary["stats"]["annual_e_grid_kwh"] if primary["stats"].get("has_load") else losses.get("EToGrid", losses.get("E_Grid", 0.0))
        il_pmax, shd_el, curt = abs(losses.get("IL_Pmax", 0.0)), abs(losses.get("ShdElec", 0.0)), abs(losses.get("EGrdLim", 0.0))
        il_vi = abs(losses.get("IL_Vmax", 0.0)) + abs(losses.get("IL_Vmin", 0.0)) + abs(losses.get("IL_Imax", 0.0))
        other = e_grd - (e_arr - il_pmax - il_vi - shd_el - curt)
        wf_x, wf_y, wf_m = [t["wf_array"]], [e_arr], ["absolute"]
        for lbl, val in ((t["wf_clip"], -il_pmax), (t["wf_vlim"], -il_vi), (t["wf_shd"], -shd_el), (t["wf_curt"], -curt)):
            if abs(val) > 1e-3:
                wf_x.append(lbl); wf_y.append(round(val, 2)); wf_m.append("relative")
        wf_x.extend([t["wf_other"], t["wf_grid"]])
        wf_y.extend([round(other, 2), round(e_grd, 2)])
        wf_m.extend(["relative", "total"])
        fig_wf = go.Figure(go.Waterfall(
            orientation="v", measure=wf_m, x=wf_x, y=wf_y, textposition="outside",
            text=[f"{v:+,.0f}" if m == "relative" else f"{v:,.0f}" for v, m in zip(wf_y, wf_m)],
            decreasing={"marker": {"color": "#ef4444"}}, increasing={"marker": {"color": "#10b981"}}, totals={"marker": {"color": "#2563eb"}},
        ))
        fig_wf.update_layout(template="plotly_white", height=400, margin=dict(l=55, r=30, t=30, b=70), yaxis_title="kWh")
        chart_sections.append((f"{t['sec_losses']}{primary_suffix}", _plotly_div(fig_wf, include_js=next_js())))

    primary_econ = econ_by_label.get(primary["label"])
    if primary_econ and (primary_econ.get("settlement") or {}).get("typical_day_profile"):
        prof = primary_econ["settlement"]["typical_day_profile"]
        hours_x = [p["hour"] for p in prof]
        fig_day = make_subplots(specs=[[{"secondary_y": True}]])
        fig_day.add_trace(go.Scatter(name="PV (kW)", x=hours_x, y=[p["avg_pv_kw"] for p in prof], fill="tozeroy", line=dict(color="#f59e0b")), secondary_y=False)
        if any(p["avg_load_kw"] > 0 for p in prof):
            fig_day.add_trace(go.Scatter(name="Load (kW)", x=hours_x, y=[p["avg_load_kw"] for p in prof], line=dict(color="#1f2937", width=2.5)), secondary_y=False)
        if any(p["avg_battery_discharge_kw"] > 0 or p["avg_battery_charge_kw"] > 0 for p in prof):
            fig_day.add_trace(go.Bar(name="Battery Charge (kW)", x=hours_x, y=[-p["avg_battery_charge_kw"] for p in prof], marker_color="#3b82f6", opacity=0.65), secondary_y=False)
            fig_day.add_trace(go.Bar(name="Battery Discharge (kW)", x=hours_x, y=[p["avg_battery_discharge_kw"] for p in prof], marker_color="#10b981", opacity=0.75), secondary_y=False)
        if any(p["avg_import_rate"] > 0 for p in prof):
            fig_day.add_trace(go.Scatter(name=f"{t['tariff_axis']} ({econ_result['currency']}/kWh)", x=hours_x, y=[p["avg_import_rate"] for p in prof], line=dict(color="#dc2626", dash="dot", width=2)), secondary_y=True)
        fig_day.update_layout(barmode="relative", template="plotly_white", height=400, margin=dict(l=55, r=55, t=30, b=45),
                              xaxis_title=t["hour_axis"], legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
        fig_day.update_yaxes(title_text=t["power_axis"], secondary_y=False)
        fig_day.update_yaxes(title_text=f"{t['tariff_axis']} ({econ_result['currency']}/kWh)", secondary_y=True)
        chart_sections.append((f"{t['sec_typical_day']}{primary_suffix}", _plotly_div(fig_day, include_js=next_js())))

    if econ_result and any(sc_e["financials"].get("cashflow_schedule") for sc_e in econ_result["scenarios"]):
        fig_cf = go.Figure()
        for i, sc_e in enumerate(econ_result["scenarios"]):
            if not (sched := sc_e["financials"].get("cashflow_schedule") or []):
                continue
            years, capex, color = [0] + [r["year"] for r in sched], sc_e["financials"]["capex_total"], palette[i % len(palette)]
            fig_cf.add_trace(go.Scatter(name=f"{sc_e['label']} ({t['cum_nom']})", x=years, y=[-capex] + [r["cumulative_cashflow"] for r in sched], mode="lines+markers", line=dict(color=color, width=2.5)))
            fig_cf.add_trace(go.Scatter(name=f"{sc_e['label']} ({t['cum_disc']})", x=years, y=[-capex] + [r["cumulative_discounted_cashflow"] for r in sched], mode="lines", line=dict(color=color, width=2, dash="dash")))
        fig_cf.add_hline(y=0, line_width=1, line_dash="dot", line_color="#6b7280")
        fig_cf.update_layout(template="plotly_white", height=400, margin=dict(l=65, r=30, t=30, b=45),
                             xaxis_title=t["yr_unit"], yaxis_title=econ_result["currency"], legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
        chart_sections.append((t["sec_cashflow"], _plotly_div(fig_cf, include_js=next_js())))

    primary_dc_summary = (primary_econ.get("settlement") or {}).get("demand_charge_summary") if primary_econ else None
    if primary_dc_summary and primary_dc_summary.get("monthly_peaks"):
        peaks = primary_dc_summary["monthly_peaks"]
        fig_dc = go.Figure()
        fig_dc.add_trace(go.Bar(name=t["demand_base"], x=months, y=[p["baseline_peak_kw"] for p in peaks], marker_color="#94a3b8", opacity=0.85))
        fig_dc.add_trace(go.Bar(name=t["demand_actual"], x=months, y=[p["actual_peak_kw"] for p in peaks], marker_color="#059669", opacity=0.9))
        fig_dc.update_layout(barmode="group", template="plotly_white", height=380, margin=dict(l=55, r=30, t=30, b=45), yaxis_title="kW",
                             legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
        chart_sections.append((t["sec_demand"], _plotly_div(fig_dc, include_js=next_js())))

    primary_sens = primary_econ.get("sensitivity") if primary_econ else None
    if not suppress_econ and primary_sens and primary_sens.get("factors"):
        base_npv, s_rows, lbl_map = float(primary_sens["base"]["npv"]), list(reversed(primary_sens["factors"])), t["sens_factor_labels"]
        y_labels = [lbl_map.get(r["factor"], r["factor"]) for r in s_rows]
        low_npvs, high_npvs = [round(float(r["low"]["npv"]), 2) for r in s_rows], [round(float(r["high"]["npv"]), 2) for r in s_rows]
        var_pct = primary_sens.get("variation_pct", 15)
        fig_tor = go.Figure()
        fig_tor.add_trace(go.Bar(name=f"{t['sens_low']} (-{var_pct:g}%)", y=y_labels, x=[round(v - base_npv, 2) for v in low_npvs], base=base_npv, customdata=low_npvs,
                                 orientation="h", marker_color="#ef4444", opacity=0.85, hovertemplate="%{y} (-" + f"{var_pct:g}%): NPV=%{{customdata:,.0f}} ({econ_result['currency']})<extra></extra>"))
        fig_tor.add_trace(go.Bar(name=f"{t['sens_high']} (+{var_pct:g}%)", y=y_labels, x=[round(v - base_npv, 2) for v in high_npvs], base=base_npv, customdata=high_npvs,
                                 orientation="h", marker_color="#2563eb", opacity=0.85, hovertemplate="%{y} (+" + f"{var_pct:g}%): NPV=%{{customdata:,.0f}} ({econ_result['currency']})<extra></extra>"))
        fig_tor.add_vline(x=base_npv, line_width=2, line_dash="dash", line_color="#0f172a")
        fig_tor.update_layout(barmode="overlay", template="plotly_white", height=360, margin=dict(l=140, r=30, t=30, b=45),
                              xaxis_title=f"NPV ({econ_result['currency']})", legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0))
        chart_sections.append((t["sec_sensitivity"], _plotly_div(fig_tor, include_js=next_js())))

    if not suppress_econ and isinstance(options.bess_optimization, dict):
        hm, pareto = options.bess_optimization.get("heatmap"), options.bess_optimization.get("pareto_frontier") or []
        if hm and hm.get("bess_kwh") and hm.get("pcs_kw") and hm.get("z"):
            fig_bess = make_subplots(rows=1, cols=2 if pareto else 1,
                                     subplot_titles=[f"{hm.get('metric', 'npv').upper()} Heatmap", "Pareto Frontier"] if pareto else [f"{hm.get('metric', 'npv').upper()} Heatmap"])
            fig_bess.add_trace(go.Heatmap(x=[str(v) for v in hm["bess_kwh"]], y=[str(v) for v in hm["pcs_kw"]], z=hm["z"], colorscale="Viridis",
                                          colorbar=dict(title=str(hm.get("metric", "npv")).upper(), x=0.45 if pareto else 1.02)), row=1, col=1)
            fig_bess.update_xaxes(title_text=t["bess_cap_axis"], row=1, col=1)
            fig_bess.update_yaxes(title_text=t["bess_pcs_axis"], row=1, col=1)
            if pareto:
                fig_bess.add_trace(go.Scatter(name="Pareto", x=[p["capex_total"] for p in pareto], y=[p["npv"] for p in pareto],
                                              text=[f"{p.get('bess_kwh')} kWh / {p.get('pcs_kw')} kW (IRR {p.get('irr_pct')}%)" for p in pareto],
                                              mode="lines+markers", line=dict(color="#2563eb", width=2.5), marker=dict(size=9, color="#10b981")), row=1, col=2)
                fig_bess.update_xaxes(title_text=t["bess_pareto_capex"], row=1, col=2)
                fig_bess.update_yaxes(title_text=t["bess_pareto_metric"], row=1, col=2)
            fig_bess.update_layout(template="plotly_white", height=420, margin=dict(l=60, r=40, t=45, b=50), showlegend=False)
            acct_html = format_bess_accounting_html(options.bess_optimization, language=options.language, currency=econ_result["currency"] if econ_result else "CNY")
            chart_sections.append((t["sec_bess_opt"], _plotly_div(fig_bess, include_js=next_js()) + acct_html))

    if fig_batch is not None:
        chart_sections.append((t["sec_batch_sweep"], _plotly_div(fig_batch, include_js=next_js())))
    fig_p50 = _build_p50_exceedance_figure(p50_entries, palette=palette, t=t) if p50_entries else None
    if fig_p50 is not None:
        chart_sections.append((t["sec_p50"], _plotly_div(fig_p50, include_js=next_js())))
    if fig_layout_2d is not None:
        chart_sections.append((f"{t['sec_layout_2d']}{layout_suffix}", _plotly_div(fig_layout_2d, include_js=next_js())))
    if fig_layout_3d is not None:
        chart_sections.append((f"{t['sec_layout_3d']}{layout_suffix}", _plotly_div(fig_layout_3d, include_js=next_js())))

    primary_diag, primary_yield, primary_dc = primary["diagnostics"], primary["stats"]["annual_e_grid_kwh"], primary.get("installed_dc_kw")
    primary_pr = (primary_diag["weighted_pr"] * 100.0) if primary_diag.get("weighted_pr") is not None else None
    specific_yield = (primary_yield / primary_dc) if (primary_dc and primary_dc > 0) else None
    curr = econ_result["currency"] if econ_result else ""
    primary_needs_review = bool(primary_diag["needs_review"] or primary_diag.get("status") == "blocked" or suppress_econ)
    kpis = [
        (t["kpi_yield"], _fmt_num(primary_yield, 1, " kWh")),
        (t["kpi_specific"], _fmt_num(specific_yield, 1, " kWh/kWp")),
        (t["kpi_pr"], _fmt_num(primary_pr, 2, " %")),
        (t["kpi_diag"], f"{t['status_review']} ({primary_diag['finding_count']})" if primary_needs_review else f"{t['status_ok']} ({primary_diag['finding_count']})"),
    ]
    if primary_econ and primary_econ.get("night_auxiliary_import_kwh") is not None and float(primary_econ["night_auxiliary_import_kwh"]) > 0.5:
        lbls = ("正向上网电量", "净上网电量", "夜间空载/厂用耗电") if options.language == "zh" else ("Gross Export", "Net Grid Energy", "Night Aux / No-Load Draw")
        kpis.extend([
            (lbls[0], _fmt_num(float(primary_econ.get("gross_export_kwh") or 0.0), 1, " kWh")),
            (lbls[1], _fmt_num(float(primary_econ.get("net_grid_energy_kwh") or 0.0), 1, " kWh")),
            (lbls[2], _fmt_num(float(primary_econ["night_auxiliary_import_kwh"]), 1, " kWh")),
        ])
    if primary_econ and not suppress_econ:
        pf = primary_econ["financials"]
        kpis.extend([
            (t["kpi_lcoe"], _fmt_num(pf.get("lcoe"), 4, f" {curr}/kWh")),
            (t["kpi_npv"], _fmt_num(pf.get("npv"), 0, f" {curr}")),
            (t["kpi_irr"], _fmt_num(pf.get("irr_pct"), 2, " %")),
            (t["kpi_payback"], _fmt_num(pf.get("simple_payback_years"), 2, f" {t['yr_unit']}")),
        ])
        if primary_dc_summary is not None:
            kpis.append((t["kpi_demand_savings"], _fmt_num(primary_dc_summary.get("annual_demand_savings"), 0, f" {curr}")))
        if isinstance(fin_sum := pf.get("financing_summary"), dict):
            kpis.append((t["kpi_equity_irr"], _fmt_num(fin_sum.get("equity_irr_pct"), 2, " %")))
            if fin_sum.get("min_dscr") is not None:
                kpis.append((t["kpi_min_dscr"], _fmt_num(fin_sum.get("min_dscr"), 2, "x")))
    if not suppress_econ and (primary_p50 := next((d for lbl, d in p50_entries if lbl == primary["label"]), None)) is not None:
        kpis.append((t["kpi_p90_yield"], _fmt_num(primary_p50["yields_kwh"].get("P90"), 1, " kWh")))
        kpis.append((t["kpi_uncertainty"], _fmt_num(primary_p50.get("combined_uncertainty_pct"), 2, " %")))
        if isinstance(bank := primary_p50.get("financing_bankability"), dict):
            if bank.get("p90_min_dscr") is not None:
                kpis.append((t["kpi_p90_dscr"], _fmt_num(bank.get("p90_min_dscr"), 2, "x")))
            if bank.get("p90_llcr") is not None:
                kpis.append((t["kpi_p90_llcr"], _fmt_num(bank.get("p90_llcr"), 2, "x")))
    kpi_html = "".join(f'<div class="kpi"><div class="kpi-label">{html.escape(lbl)}</div><div class="kpi-val">{html.escape(val)}</div></div>' for lbl, val in kpis)

    ranking_rows_html = []
    display_ranking: list[dict[str, Any]] | None = None
    if econ_result:
        label_order = {sc["label"]: idx for idx, sc in enumerate(parsed_scenarios)}
        if options.rank_by == "annual_yield_kwh":
            ordered_ranking = sorted(
                econ_result["ranking"],
                key=lambda r: (-float(r["year1_energy_kwh"]), label_order.get(r["label"], 0)),
            )
            rank_labels = [str(i) for i in range(1, len(ordered_ranking) + 1)]
        elif options.rank_by == "specific_yield":
            def _sy_val(r: dict[str, Any]) -> float:
                sc_m = next((s for s in parsed_scenarios if s["label"] == r["label"]), None)
                dc = sc_m.get("installed_dc_kw") if sc_m else None
                return float(r["year1_energy_kwh"]) / float(dc) if (dc and dc > 0) else 0.0
            ordered_ranking = sorted(
                econ_result["ranking"],
                key=lambda r: (-_sy_val(r), label_order.get(r["label"], 0)),
            )
            rank_labels = [str(i) for i in range(1, len(ordered_ranking) + 1)]
        else:
            ordered_ranking = econ_result["ranking"]
            metric_key = {"irr": "irr_pct", "equity_irr": "equity_irr_pct"}.get(options.rank_by, options.rank_by)
            def _row_ranked(r: dict[str, Any]) -> bool:
                v = (econ_by_label.get(r["label"], {}).get("financials") or {}).get(metric_key) if metric_key == "equity_irr_pct" else r.get(metric_key)
                return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            rank_labels = [(str(r["rank"]) if (r.get("rank") is not None and _row_ranked(r)) else "—") for r in ordered_ranking]
        display_ranking = [
            {**row, "rank": (int(dl) if dl.isdigit() else None)}
            for dl, row in zip(rank_labels, ordered_ranking)
        ]
        for disp_rank, row in zip(rank_labels, ordered_ranking):
            sc_match = next((s for s in parsed_scenarios if s["label"] == row["label"]), None)
            pr_val = (sc_match["diagnostics"]["weighted_pr"] * 100.0) if (sc_match and sc_match["diagnostics"].get("weighted_pr") is not None) else None
            if row["label"] in sc_red_labels:
                ranking_rows_html.append(
                    f"<tr><td><span class='badge badge-high'>BLOCKED</span></td><td><strong>{html.escape(row['label'])}</strong></td>"
                    f"<td>{_fmt_num(row['year1_energy_kwh'], 1)}</td><td>{_fmt_num(pr_val, 2)}</td>"
                    f"<td colspan='5'><em>Diagnostic Only — Red gate blocker; investment KPIs suppressed.</em></td></tr>"
                )
            else:
                rank_cell = f"#{disp_rank}" if disp_rank != "—" else "—"
                ranking_rows_html.append(
                    f"<tr><td>{rank_cell}</td><td><strong>{html.escape(row['label'])}</strong></td>"
                    f"<td>{_fmt_num(row['year1_energy_kwh'], 1)}</td><td>{_fmt_num(pr_val, 2)}</td>"
                    f"<td>{_fmt_num(row['capex_total'], 0)}</td><td>{_fmt_num(row['lcoe'], 4)}</td>"
                    f"<td>{_fmt_num(row['npv'], 0)}</td><td>{_fmt_num(row['irr_pct'], 2)}</td>"
                    f"<td>{_fmt_num(row['simple_payback_years'], 2)}</td></tr>"
                )
        ranking_table = (
            f"<table><thead><tr><th>{t['col_rank']}</th><th>{t['col_scenario']}</th><th>{t['col_yield']}</th>"
            f"<th>{t['col_pr']}</th><th>{t['col_capex']} ({html.escape(curr)})</th><th>{t['col_lcoe']} ({html.escape(curr)}/kWh)</th>"
            f"<th>{t['col_npv']} ({html.escape(curr)})</th><th>{t['col_irr']}</th><th>{t['col_payback']}</th></tr></thead>"
            f"<tbody>{''.join(ranking_rows_html)}</tbody></table>"
        )
    else:
        ordered_no_econ = sorted(
            parsed_scenarios,
            key=(
                (lambda s: -(float(s["stats"]["annual_e_grid_kwh"]) / float(s["installed_dc_kw"])) if (s.get("installed_dc_kw") and s["installed_dc_kw"] > 0) else 0.0)
                if options.rank_by == "specific_yield"
                else (lambda s: -s["stats"]["annual_e_grid_kwh"])
            ),
        )
        display_ranking = [
            {"rank": i, "label": sc["label"], "year1_energy_kwh": sc["stats"]["annual_e_grid_kwh"], "capex_total": float(sc["capex_total"]) if sc.get("capex_total") is not None else 0.0}
            for i, sc in enumerate(ordered_no_econ, start=1)
        ]
        for i, sc in enumerate(ordered_no_econ, start=1):
            pr_val = (sc["diagnostics"]["weighted_pr"] * 100.0) if sc["diagnostics"].get("weighted_pr") is not None else None
            ranking_rows_html.append(f"<tr><td>#{i}</td><td><strong>{html.escape(sc['label'])}</strong></td><td>{_fmt_num(sc['stats']['annual_e_grid_kwh'], 1)}</td><td>{_fmt_num(pr_val, 2)}</td></tr>")
        ranking_table = f"<table><thead><tr><th>{t['col_rank']}</th><th>{t['col_scenario']}</th><th>{t['col_yield']}</th><th>{t['col_pr']}</th></tr></thead><tbody>{''.join(ranking_rows_html)}</tbody></table>"

    diag_rows = []
    for sc in parsed_scenarios:
        for f in sc["diagnostics"].get("findings") or ():
            sev = str(f.get("severity", "info"))
            diag_rows.append(
                f"<tr><td>{html.escape(sc['label'])}</td><td><span class='badge badge-{html.escape(sev)}'>{html.escape(sev.upper())}</span></td>"
                f"<td><code>{html.escape(str(f.get('code')))}</code></td><td>{html.escape(str(f.get('metric')))}</td>"
                f"<td>{html.escape(str(f.get('observed')))} / {html.escape(str(f.get('threshold')))} {html.escape(str(f.get('unit')))}</td>"
                f"<td>{html.escape(str(f.get('message')))}<br/><small>{html.escape(' | '.join(f.get('recommended_actions') or ()))}</small></td></tr>"
            )
    diag_html = f"<p class='ok-note'>{html.escape(t['no_findings'])}</p>" if not diag_rows else (
        f"<table><thead><tr><th>{t['col_scenario']}</th><th>{t['col_sev']}</th><th>{t['col_code']}</th>"
        f"<th>{t['col_metric']}</th><th>{t['col_obs']}</th><th>{t['col_msg']}</th></tr></thead><tbody>{''.join(diag_rows)}</tbody></table>"
    )

    charts_html = "".join(f"<section class='card'><h2>{html.escape(sec_title)}</h2>{div_html}</section>" for sec_title, div_html in chart_sections)
    badge_cls, badge_txt = ("badge-high", t["status_review"]) if primary_needs_review else ("badge-ok", t["status_ok"])
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    primary_meta = f" · {html.escape(t['primary_label'])}: {html.escape(primary['label'])}" if len(parsed_scenarios) > 1 else ""

    all_w = list(dict.fromkeys([*(w for sc in parsed_scenarios for w in (sc["stats"].get("warnings") or ())), *(w for sc in parsed_scenarios for w in ((econ_by_label.get(sc["label"]) or {}).get("warnings") or ())), *(__import__("pvsyst_auto._response_compact", fromlist=["bess_report_compaction_warnings"]).bess_report_compaction_warnings(options.bess_optimization))]))
    warn_html = (f"<div class='card' style='border-left:4px solid #d97706;background:#fffbeb;'><strong>Warnings:</strong> {html.escape(' | '.join(all_w))}</div>") if all_w else ""
    gate_html = render_confidence_gate_html(active_gate, language=options.language) + render_storage_scope(options.bess_optimization, options.language, suppress_econ)
    ab_html = render_ab_retry_html(options.closed_loop_verification, language=options.language)
    dual_acct_html = "" if suppress_econ else render_dual_accounting_html(((options.bess_optimization or {}).get("best") or {}).get("accounting_breakdown"), language=options.language)
    ranking_section = (
        f"<section class='card'><h2>{html.escape(t['sec_ranking'])}</h2><p class='badge badge-high'>Diagnostic Only — Headline investment ranking suppressed due to red gate blockers.</p></section>"
        if suppress_econ else f"<section class='card'><h2>{html.escape(t['sec_ranking'])}</h2>{ranking_table}</section>"
    )
    doc = f"""<!DOCTYPE html><html lang="{html.escape(options.language)}"><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/><title>{html.escape(options.title)}</title>
<style>
  :root {{ --bg:#f8fafc; --card:#ffffff; --text:#0f172a; --muted:#64748b; --border:#e2e8f0; --accent:#2563eb; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.5; }}
  .wrap {{ max-width:1200px; margin:0 auto; padding:24px; }}
  header {{ background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; padding:28px 32px; border-radius:14px; margin-bottom:20px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }}
  header h1 {{ margin:0 0 4px 0; font-size:24px; }} header .sub {{ color:#cbd5e1; font-size:13px; }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:14px; margin-bottom:20px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px 18px; box-shadow:0 1px 2px rgba(15,23,42,.04); }}
  .kpi-label {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.03em; }} .kpi-val {{ font-size:20px; font-weight:700; margin-top:4px; color:var(--text); }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px 24px; margin-bottom:20px; box-shadow:0 1px 3px rgba(15,23,42,.04); }}
  .card h2 {{ margin:0 0 14px 0; font-size:17px; border-left:4px solid var(--accent); padding-left:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }} th, td {{ border-bottom:1px solid var(--border); padding:9px 10px; text-align:left; vertical-align:top; }} th {{ background:#f1f5f9; font-weight:600; color:#334155; }}
  .badge {{ display:inline-block; padding:3px 9px; border-radius:999px; font-size:11px; font-weight:700; }} .badge-ok {{ background:#dcfce7; color:#166534; }} .badge-info {{ background:#dbeafe; color:#1e40af; }} .badge-medium {{ background:#fef3c7; color:#92400e; }} .badge-high, .badge-critical {{ background:#fee2e2; color:#991b1b; }}
  .ok-note {{ color:#166534; background:#f0fdf4; border:1px solid #bbf7d0; padding:10px 14px; border-radius:8px; margin:0; }}
  @media print {{ body {{ background:#fff; }} .card {{ break-inside:avoid; box-shadow:none; }} }}
</style></head><body><div class="wrap">
  <header><div><h1>{html.escape(options.title)}</h1><div class="sub">{html.escape(t["subtitle"])} · {html.escape(t["generated_at"])}: {generated} · {html.escape(t["scenarios_count"])}: {len(parsed_scenarios)}{primary_meta}</div></div><span class="badge {badge_cls}">{html.escape(badge_txt)}</span></header>
  {gate_html}{ab_html}<div class="kpi-grid">{kpi_html}</div>{warn_html}{dual_acct_html}{charts_html}{ranking_section}<section class="card"><h2>{html.escape(t["sec_diag"])}</h2>{diag_html}</section>
</div></body></html>"""
    from pvsyst_auto.workflows.excel_report import publish_staged_report_files
    from pvsyst_auto.workflows.preview_html import render_report_preview_html_staged
    prev_doc, prev_meta = render_report_preview_html_staged(preview_path=preview_3d_path, workspace=options.workspace, title=options.title, layout_preview=(resolved_layout or options.layout_preview), primary_csv_paths=primary.get("csv_paths"), primary_csv_weights=primary.get("csv_weights"), spot_dispatch=(options.bess_optimization.get("spot_dispatch_telemetry") if isinstance(options.bess_optimization, dict) else None), language=options.language, gate_blocked=suppress_econ)
    excel_meta = publish_staged_report_files(
        html_doc=doc, html_path=out_path, excel_path=excel_path, overwrite=options.overwrite,
        excel_kwargs=({"title": options.title, "language": options.language, "parsed_scenarios": parsed_scenarios, "primary": primary, "econ_result": econ_result, "financial": options.financial, "bess_optimization": options.bess_optimization, "display_ranking": display_ranking, "report_warnings": all_w, "verification_gate": active_gate, "electrical_bom": options.electrical_bom} if excel_path is not None else None),
    )
    if prev_doc is not None and preview_3d_path is not None:
        preview_3d_path.parent.mkdir(parents=True, exist_ok=True); preview_3d_path.write_text(prev_doc, encoding="utf-8")
    out_res = {
        "status": "generated", "dry_run": False, "report_path": str(out_path),
        "report_name": out_path.name, "bytes": out_path.stat().st_size, "language": options.language,
        "plotlyjs": options.plotlyjs, "scenario_count": len(parsed_scenarios), "chart_count": len(chart_sections),
        "has_economics": econ_result is not None, "has_batch_sweep": fig_batch is not None,
        "has_p50_p90": fig_p50 is not None,
        "has_layout_2d": fig_layout_2d is not None, "has_layout_3d": fig_layout_3d is not None,
        "has_excel_report": excel_path is not None,
        "best_scenario": None if suppress_econ else best_label,
        **({"verification_gate": active_gate, "confidence_tier": active_gate["confidence_tier"], "allow_investment_conclusion": active_gate["allow_investment_conclusion"]} if active_gate else {}),
        **({"warnings": all_w} if all_w else {}),
    }
    from pvsyst_auto.workflows.sld_export import maybe_export_report_sld
    out_res.update(excel_meta); out_res.update(prev_meta); out_res.update(maybe_export_report_sld(workspace=options.workspace, sld_output_name=options.sld_output_name, title=options.title, electrical_bom=options.electrical_bom, overwrite=options.overwrite))
    return out_res

"""Pure report data and chart/card helpers shared by HTML report rendering."""
from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.results import IRRAD_UNIT_KIND, RegularResultCsv, iter_aligned_result_rows, resolve_load_step
from pvsyst_auto.validation import finite_number as _finite

_PR_SCALE = {"ratio": 1.0, "%": 0.01}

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
    glob_inc_weighted_sum = 0.0
    glob_inc_weight_total = 0.0
    annual_net_grid_kwh = 0.0
    night_auxiliary_import_kwh = 0.0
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
            glob_inc_weight_total = sum(w for m, w in zip(per_meta, weights) if "GlobInc" in m["idx"])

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
                signed_eg = reader_k.cell_kwh(row_data, "E_Grid", dt_k) if meta["has_signed_net"] else raw_eg
                annual_net_grid_kwh += w * signed_eg
                if meta["has_signed_net"] and signed_eg < 0.0:
                    night_auxiliary_import_kwh += w * (-signed_eg)

            if "GlobInc" in idx:
                gi = row_data[idx["GlobInc"]]
                if isinstance(gi, (int, float)) and math.isfinite(gi) and gi > 0:
                    unit = reader_k.units.get("GlobInc", "")
                    if (info := IRRAD_UNIT_KIND.get(unit)) is None:
                        raise ValueError(f"GlobInc requires an irradiance or irradiation unit, got {unit!r}")
                    weight = w * gi * info[0] * (dt_k if info[1] else 1.0)
                    glob_inc_weighted_sum += weight
                    if "PR" in idx:
                        pr = row_data[idx["PR"]]
                        if isinstance(pr, (int, float)) and math.isfinite(pr):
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
        "annual_glob_inc_kwh_m2": round(glob_inc_weighted_sum / glob_inc_weight_total, 2) if glob_inc_weight_total > 0 else None,
        "losses_kwh": {col: round(loss_kwh_sums[col], 2) for col in loss_cols if col in loss_seen},
        "annual_e_grid_kwh": round(sum(monthly_pv_kwh.values()), 2),
        "annual_net_grid_kwh": round(sum(monthly_pv_kwh.values()), 2) if has_load else round(annual_net_grid_kwh, 2),
        "night_auxiliary_import_kwh": round(night_auxiliary_import_kwh, 2),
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


def _diagnose_members(paths: list[Path], stats: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Preserve all diagnostic evidence for a single CSV; never average away a member finding."""
    members = [diagnose_simulation_csv(path, **kwargs) for path in paths]
    if len(members) == 1:
        return members[0]
    findings = [
        {**finding, "message": f"[{path.name}] {finding.get('message', '')}"}
        for path, member in zip(paths, members) for finding in member.get("findings") or ()
    ]
    return {
        "status": "blocked" if any(m.get("status") == "blocked" for m in members) else "ok",
        "issues": [f"[{p.name}] {s}" for p, m in zip(paths, members) for s in m.get("issues") or ()],
        "needs_review": any(m.get("needs_review") for m in members),
        "finding_count": len(findings), "findings": findings, "weighted_pr": stats.get("overall_weighted_pr"),
    }

"""Bounded 1-round automatic A/B verification orchestrator & report disclosure renderers.

Executes at most ONE bounded, reversible engineering retry when post-simulation
diagnostics trigger IL_Vmax (>0.5%), IL_Imax (>1.0%), or IL_Pmax (>3.0%), then
emits a side-by-side A/B comparison without ever mutating user constraints or
looping unboundedly. Also renders bilingual HTML disclosure banners for
Conclusion Confidence Gate, assumptions lists, A/B retry diffs, and strict
dual-accounting BESS tables.
"""
from __future__ import annotations

import html
from typing import Any, Callable

from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate

_MAX_ALLOWED_RETRIES = 1


def _extract_loss_pct(diagnostics: dict[str, Any] | None, code: str) -> float | None:
    for f in (diagnostics or {}).get("findings") or ():
        if str(f.get("code") or "") == code:
            try:
                return round(float(f.get("observed")), 3)
            except (TypeError, ValueError):
                return None
    return 0.0


def _fmt_opt(val: Any, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "—"
    try:
        return html.escape(f"{float(val):,.{decimals}f}{suffix}")
    except (TypeError, ValueError):
        return html.escape(str(val))


def _variant_selection(variant, gate):
    withheld = gate.get("traffic_light") == "red" or gate.get("allow_investment_conclusion") is False
    return {"recommended_variant": variant, "active_variant": variant, "recommendation_withheld": withheld,
            "investment_recommended_variant": None if withheld else variant}


def run_closed_loop_verification(
    *,
    baseline_diagnostics: dict[str, Any],
    baseline_metrics: dict[str, Any] | None = None,
    bess_metrics: dict[str, Any] | None = None,
    expected_bess_rte_pct: float | None = None,
    usable_bess_kwh: float | None = None,
    provenance: dict[str, Any] | None = None,
    selection_meta: dict[str, Any] | None = None,
    current_sizing: dict[str, Any] | None = None,
    selection_top_candidates: list[dict[str, Any]] | None = None,
    min_series_allowed: int | None = None,
    allow_auto_retry: bool = True,
    max_retries: int = 1,
    retry_executor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the baseline gate and at most one reversible A/B retry.

    In both the result and ab_comparison, recommended_variant is a deprecated
    alias of active_variant for diagnostics. Use investment_recommended_variant
    for investment decisions. It is None whenever recommendation_withheld is true.
    """
    if type(allow_auto_retry) is not bool:
        raise ValueError("allow_auto_retry must be a strict boolean")
    if type(max_retries) is not int or not 0 <= max_retries <= _MAX_ALLOWED_RETRIES:
        raise ValueError(f"max_retries must be an integer in 0..{_MAX_ALLOWED_RETRIES} (bounded 1-round A/B policy)")

    gate_a = evaluate_verification_gate(
        baseline_diagnostics,
        bess_metrics=bess_metrics,
        expected_bess_rte_pct=expected_bess_rte_pct,
        usable_bess_kwh=usable_bess_kwh,
        provenance=provenance,
        selection_meta=selection_meta,
        current_sizing=current_sizing,
        selection_top_candidates=selection_top_candidates,
        min_series_allowed=min_series_allowed,
    )
    proposal = gate_a["bounded_retry_proposal"]

    if not allow_auto_retry or max_retries == 0 or not proposal.get("should_retry") or retry_executor is None:
        return {
            "status": gate_a["confidence_tier"],
            "retry_performed": False,
            "retries_executed": 0,
            **_variant_selection("A", gate_a),
            "baseline_gate": gate_a,
            "retry_gate": None,
            "active_gate": gate_a,
            "ab_comparison": None,
        }

    # Execute exactly ONE bounded retry (Round B)
    retry_payload = retry_executor(proposal)
    if not isinstance(retry_payload, dict) or "diagnostics" not in retry_payload:
        raise ValueError("retry_executor must return a dict containing 'diagnostics'")

    retry_diag = retry_payload["diagnostics"]
    retry_metrics = retry_payload.get("metrics") or {}
    retry_prov = retry_payload.get("provenance") if retry_payload.get("provenance") is not None else provenance
    retry_sel = retry_payload.get("selection_meta") if retry_payload.get("selection_meta") is not None else selection_meta
    retry_bess = retry_payload.get("bess_metrics") if retry_payload.get("bess_metrics") is not None else bess_metrics

    gate_b = evaluate_verification_gate(
        retry_diag,
        bess_metrics=retry_bess,
        expected_bess_rte_pct=expected_bess_rte_pct,
        usable_bess_kwh=usable_bess_kwh,
        provenance=retry_prov,
        selection_meta=retry_sel,
        current_sizing=retry_payload.get("sizing") or current_sizing,
        selection_top_candidates=selection_top_candidates,
        min_series_allowed=min_series_allowed,
    )

    # Decide A vs B strictly without adding new red blockers
    base_e = (baseline_metrics or {}).get("annual_e_grid_kwh")
    retry_e = retry_metrics.get("annual_e_grid_kwh")
    delta_e = round(float(retry_e) - float(base_e), 2) if (base_e is not None and retry_e is not None) else None

    pr_a = baseline_diagnostics.get("weighted_pr")
    pr_b = retry_diag.get("weighted_pr")
    delta_pr = round(float(pr_b) - float(pr_a), 4) if (pr_a is not None and pr_b is not None) else None

    trigger = str(proposal.get("trigger_code") or "")
    trig_a = _extract_loss_pct(baseline_diagnostics, trigger) if trigger else None
    trig_b = _extract_loss_pct(retry_diag, trigger) if trigger else None

    base_red_codes = {str(r.get("code") or "") for r in gate_a.get("red_flags") or ()}
    retry_red_codes = {str(r.get("code") or "") for r in gate_b.get("red_flags") or ()}
    introduced_new_red = bool(retry_red_codes - base_red_codes)

    gate_improved = (not introduced_new_red) and (
        (gate_b["red_count"] < gate_a["red_count"])
        or (gate_b["red_count"] == gate_a["red_count"] and gate_b["yellow_count"] < gate_a["yellow_count"])
        or (
            gate_b["red_count"] == gate_a["red_count"]
            and gate_b["yellow_count"] <= gate_a["yellow_count"]
            and trig_a is not None
            and trig_b is not None
            and trig_b < trig_a
        )
    )
    recommended = "B" if gate_improved else "A"
    active_gate = gate_b if recommended == "B" else gate_a
    selection = _variant_selection(recommended, active_gate)
    if selection["recommendation_withheld"]:
        note = f"Variant {recommended} is active for diagnostics only. Investment recommendation withheld."
    elif gate_improved:
        note = "Bounded 1-round A/B retry improved diagnostics; adopting Variant B."
    else:
        note = "Bounded 1-round A/B retry did not improve gate status; retaining Baseline A."

    ab_comparison = {
        "trigger_code": trigger,
        "action_applied": proposal.get("action"),
        "parameters": proposal.get("parameters"),
        "variant_a": {
            "label": (baseline_metrics or {}).get("label", "Baseline_A"),
            "traffic_light": gate_a["traffic_light"],
            "confidence_tier": gate_a["confidence_tier"],
            "red_count": gate_a["red_count"],
            "yellow_count": gate_a["yellow_count"],
            "weighted_pr": pr_a,
            "annual_e_grid_kwh": base_e,
            "trigger_loss_observed": trig_a,
        },
        "variant_b": {
            "label": retry_metrics.get("label", "Retry_B"),
            "traffic_light": gate_b["traffic_light"],
            "confidence_tier": gate_b["confidence_tier"],
            "red_count": gate_b["red_count"],
            "yellow_count": gate_b["yellow_count"],
            "weighted_pr": pr_b,
            "annual_e_grid_kwh": retry_e,
            "trigger_loss_observed": trig_b,
        },
        "deltas": {
            "delta_e_grid_kwh": delta_e,
            "delta_pr": delta_pr,
            "delta_red_count": gate_b["red_count"] - gate_a["red_count"],
            "delta_yellow_count": gate_b["yellow_count"] - gate_a["yellow_count"],
        },
        "gate_improved": gate_improved,
        **selection,
        "note": note,
    }

    return {
        "status": active_gate["confidence_tier"],
        "retry_performed": True,
        "retries_executed": 1,
        **selection,
        "baseline_gate": gate_a,
        "retry_gate": gate_b,
        "active_gate": active_gate,
        "ab_comparison": ab_comparison,
    }


def render_confidence_gate_html(gate: dict[str, Any] | None, *, language: str = "zh") -> str:
    """Render top-of-report bilingual Confidence Gate banner & assumptions disclosure."""
    if gate is None:
        return ""
    tier = str(gate.get("confidence_tier") or "needs_review")
    if gate.get("traffic_light") == "red" or gate.get("allow_investment_conclusion") is False:
        tier = "blocked_diagnostic_only"
    is_zh = language == "zh"

    styles = {
        "engineering_grade": ("#16a34a", "#f0fdf4", "#166534", "绿灯 · 工程级可立项结论" if is_zh else "GREEN · Engineering Grade"),
        "preliminary_with_assumptions": ("#d97706", "#fffbeb", "#92400e", "黄灯 · 初筛结论（含假设披露）" if is_zh else "YELLOW · Preliminary (With Assumptions)"),
        "blocked_diagnostic_only": ("#dc2626", "#fef2f2", "#991b1b", "红灯 · 仅限诊断（已屏蔽投资推荐与 IRR 主结论）" if is_zh else "RED · Diagnostic Only (Investment Conclusion Blocked)"),
    }
    border, bg, fg, title_lbl = styles.get(tier, styles["preliminary_with_assumptions"])
    verdict = gate.get("verdict_zh") if is_zh else gate.get("verdict_en")
    verdict = str(verdict or "")

    blocks: list[str] = [
        f"<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;'>"
        f"<strong style='color:{fg};font-size:15px;'>{html.escape(title_lbl)}</strong>"
        f"<span style='font-size:12px;color:{fg};'><code>{html.escape(tier)}</code></span>"
        f"</div>",
        f"<p style='margin:6px 0 0 0;font-size:13px;color:{fg};'>{html.escape(verdict)}</p>",
    ]

    red_flags = gate.get("red_flags") or []
    if red_flags:
        hdr = "红灯阻断项：" if is_zh else "Red Blockers:"
        items = "".join(
            f"<li><code>{html.escape(str(r.get('code')))}</code> — {html.escape(str(r.get('message')))}</li>"
            for r in red_flags
        )
        blocks.append(f"<div style='margin-top:8px;font-size:13px;color:#991b1b;'><strong>{hdr}</strong><ul style='margin:4px 0 0 18px;'>{items}</ul></div>")

    assumptions = gate.get("assumptions_disclosure") or []
    if assumptions:
        hdr = "强制披露假设清单：" if is_zh else "Mandatory Assumptions Disclosure:"
        items = "".join(f"<li>{html.escape(str(a))}</li>" for a in assumptions)
        blocks.append(f"<div style='margin-top:8px;font-size:13px;color:#78350f;'><strong>{hdr}</strong><ul style='margin:4px 0 0 18px;'>{items}</ul></div>")

    yellow_flags = [
        y for y in (gate.get("yellow_flags") or [])
        if str(y.get("code") or "") not in ("ASSUMED_COMPONENT_SPECS", "SYNTHETIC_WEATHER_SOURCE", "SYNTHETIC_LOAD_PROFILE")
    ]
    if yellow_flags:
        hdr = "黄灯提示项：" if is_zh else "Yellow Warnings:"
        items = "".join(
            f"<li><code>{html.escape(str(y.get('code')))}</code> — {html.escape(str(y.get('message')))}</li>"
            for y in yellow_flags
        )
        blocks.append(f"<div style='margin-top:8px;font-size:13px;color:#92400e;'><strong>{hdr}</strong><ul style='margin:4px 0 0 18px;'>{items}</ul></div>")

    return (
        f"<section class='card' data-confidence-tier='{html.escape(tier)}' "
        f"style='border-left:5px solid {border};background:{bg};'>"
        f"{''.join(blocks)}</section>"
    )


def render_dual_accounting_html(accounting: dict[str, Any] | None, *, language: str = "zh",
                                stage2_verified_count: int | None = None, recommendation_scope: str | None = None) -> str:
    """Render bilingual dual-accounting isolation table (PVsyst native PV-only vs extended grid-charge)."""
    if not isinstance(accounting, dict) or "pvsyst_native_pv_only" not in accounting:
        return ""
    nat = accounting.get("pvsyst_native_pv_only") or {}
    ext = accounting.get("extended_grid_charge_delta") or {}
    is_zh = language == "zh"
    title = "储能双轨财务台账隔离（PVsyst 原生光伏储能 vs 扩展谷电套利增量）" if is_zh else "BESS Dual-Accounting Isolation (PVsyst Native PV-Only vs Extended Grid-Charge Delta)"
    scope = recommendation_scope or accounting.get("recommendation_scope") or accounting.get("scope")
    count = accounting.get("stage2_verified_count") if stage2_verified_count is None else stage2_verified_count
    native = (scope not in ("screening", "withheld") and
              (scope in ("full", "verified_subset") or (type(count) is int and count > 0)))
    if not native:
        title = "储能双轨财务台账（建模初筛）" if is_zh else "BESS Dual-Accounting Isolation (Screening Model)"
    col_track = "核算轨道" if is_zh else "Accounting Track"
    col_e = "首年基准/增量发电或谷电充电 (kWh)" if is_zh else "Year-1 Baseline / Grid-to-Bat (kWh)"
    col_ben = "首年收益/增量收益" if is_zh else "Year-1 Benefit / Delta"
    col_npv = "NPV / 增量 NPV" if is_zh else "NPV / Delta NPV"
    col_cyc = "等效循环次数" if is_zh else "Equiv. Cycles"
    lbl_nat = "PVsyst 原生光伏自充基线 (pvsyst_native_pv_only)" if is_zh else "PVsyst Native PV-Only (pvsyst_native_pv_only)"
    if not native:
        lbl_nat = ("建模光伏自充调度（基线 CSV，非第二阶段原生储能仿真）" if is_zh else
                   "Modelled PV-Only Dispatch (Baseline CSV — Not Stage-2 Native BESS)")
    lbl_ext = "扩展电网谷电套利增量 (extended_grid_charge_delta)" if is_zh else "Extended Grid-Charge Delta (extended_grid_charge_delta)"
    note = str(accounting.get("native_boundary_note") or "")
    if not native:
        note = ("两条轨道均为模型估算，非原生储能复核结果。" if is_zh else
                "Both tracks are model estimates, not native storage verification.")
    aux_note = ""
    if nat.get("aux_annual_kwh") is not None:
        aux_lbl = "已统一扣除 PCS 效率与年辅助电耗" if is_zh else "PCS efficiency & annual auxiliary load deducted consistently"
        aux_note = f" ({aux_lbl}: {_fmt_opt(nat.get('aux_annual_kwh'), 1, ' kWh')})"

    return (
        f"<section class='card'><h2>{html.escape(title)}</h2>"
        f"<table><thead><tr><th>{col_track}</th><th>{col_e}</th><th>{col_ben}</th><th>{col_npv}</th><th>{col_cyc}</th></tr></thead>"
        f"<tbody>"
        f"<tr><td><strong>{html.escape(lbl_nat)}</strong></td>"
        f"<td>{_fmt_opt(nat.get('year1_energy_kwh'), 1)}</td>"
        f"<td>{_fmt_opt(nat.get('year1_net_benefit_after_aux', nat.get('year1_gross_benefit')), 0)}</td>"
        f"<td>{_fmt_opt(nat.get('npv'), 0)}</td>"
        f"<td>{_fmt_opt(nat.get('equivalent_full_cycles'), 1)}</td></tr>"
        f"<tr><td><strong>{html.escape(lbl_ext)}</strong></td>"
        f"<td>{_fmt_opt(ext.get('grid_to_bat_kwh'), 1)}</td>"
        f"<td>{_fmt_opt(ext.get('incremental_year1_benefit'), 0)}</td>"
        f"<td>{_fmt_opt(ext.get('incremental_npv'), 0)}</td>"
        f"<td>{_fmt_opt(ext.get('incremental_cycles'), 1)}</td></tr>"
        f"</tbody></table>"
        f"<p style='margin:8px 0 0 0;font-size:12px;color:#475569;'>{html.escape(note + aux_note)}</p>"
        f"</section>"
    )


def render_ab_retry_html(closed_loop: dict[str, Any] | None, *, language: str = "zh") -> str:
    """Render bilingual A/B comparison table when a bounded 1-round retry was executed."""
    ab = (closed_loop or {}).get("ab_comparison")
    active = (closed_loop or {}).get("active_gate") or {}
    withheld = bool((closed_loop or {}).get("recommendation_withheld") or active.get("traffic_light") == "red"
                    or active.get("allow_investment_conclusion") is False or (isinstance(ab, dict) and ab.get("recommendation_withheld")))
    none_label = "无合格方案（仅供诊断）" if language == "zh" else "No Eligible Variant (Diagnostic Only)"
    if not isinstance(ab, dict):
        return f"<section class='card'><strong>{none_label}</strong></section>" if withheld else ""
    is_zh = language == "zh"
    va = ab.get("variant_a") or {}
    vb = ab.get("variant_b") or {}
    choice = none_label if withheld else "Variant " + html.escape(str(ab.get("recommended_variant")))
    title = "仿真后有界 1 轮自动 A/B 纠偏对比" if is_zh else "Bounded 1-Round Automatic A/B Verification Comparison"
    return (
        f"<section class='card'><h2>{html.escape(title)}</h2>"
        f"<p style='margin:0 0 10px 0;font-size:13px;'>Trigger: <code>{html.escape(str(ab.get('trigger_code')))}</code> | "
        f"Action: <code>{html.escape(str(ab.get('action_applied')))}</code> | "
        f"Recommended: <strong>{choice}</strong></p>"
        f"<table><thead><tr><th>Variant</th><th>Light</th><th>Red / Yellow</th><th>PR</th><th>Annual E_Grid (kWh)</th><th>Trigger Loss</th></tr></thead>"
        f"<tbody>"
        f"<tr><td><strong>A ({html.escape(str(va.get('label')))})</strong></td><td>{html.escape(str(va.get('traffic_light')))}</td>"
        f"<td>{va.get('red_count', 0)} / {va.get('yellow_count', 0)}</td><td>{_fmt_opt(va.get('weighted_pr'), 4)}</td>"
        f"<td>{_fmt_opt(va.get('annual_e_grid_kwh'), 1)}</td><td>{_fmt_opt(va.get('trigger_loss_observed'), 2, '%')}</td></tr>"
        f"<tr><td><strong>B ({html.escape(str(vb.get('label')))})</strong></td><td>{html.escape(str(vb.get('traffic_light')))}</td>"
        f"<td>{vb.get('red_count', 0)} / {vb.get('yellow_count', 0)}</td><td>{_fmt_opt(vb.get('weighted_pr'), 4)}</td>"
        f"<td>{_fmt_opt(vb.get('annual_e_grid_kwh'), 1)}</td><td>{_fmt_opt(vb.get('trigger_loss_observed'), 2, '%')}</td></tr>"
        f"</tbody></table></section>"
    )


def render_storage_scope(optimization, language, blocked):
    """Distinguish screening economics from the native comparison scope in the report."""
    if not isinstance(optimization, dict) or not optimization.get("recommendation"):
        return ""
    decision = optimization["recommendation"]
    stage = optimization.get("stage2_verification") or {}
    selected = (decision.get("selected") or {}).get("label") if not blocked else None
    count = int(stage.get("comparable_count") or 0)
    total = int(optimization.get("evaluated_count") or 0)
    name = html.escape(str(selected or "—"))
    scope = html.escape(str(decision.get("scope", "screening") if not blocked else "withheld"))
    if language == "zh":
        body = (f"储能方案共 {total} 项，具备可比原生结果的储能方案有 {count} 项。推荐范围为 {scope}，选中方案为 {name}。"
                "热力图和帕累托前沿列示初筛结果。财务指标按输入成本及电价计算，用户侧需量节省须另核电表和合同。")
    else:
        body = (f"Screened {total} options with {count} comparable native storage runs. Scope is {scope}. Selection is {name}. "
                "The heatmap and Pareto frontier show screening estimates. Financials use supplied costs and tariffs. "
                "Demand savings require meter and contract checks.")
    return f'<section class="card"><p>{body}</p></section>'

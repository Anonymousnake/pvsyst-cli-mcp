"""Post-simulation red/yellow verification gate and conclusion confidence gate.

Classifies PVsyst 8760h simulation diagnostics, BESS energy/RTE conservation
checks, component trust tiers, and weather/load provenance into:
  - ``engineering_grade``: zero red/yellow flags, verified datasheet components,
    non-synthetic weather/load.
  - ``preliminary_with_assumptions``: zero red flags, but contains yellow
    warnings, Tier-3 assumed datasheet fields, or synthetic/template weather/load
    (requires top-of-report assumptions disclosure).
  - ``blocked_diagnostic_only``: one or more red flags (unresolved electrical
    faults, BESS conservation/RTE failure, or unconfirmed workspace Generic
    fallback) — strictly blocks investment recommendation & headline IRR/NPV.

Also proposes deterministic, reversible bounded A/B retry actions for the 3
explicit engineering triggers (IL_Vmax > 0.5%, IL_Imax > 1.0%, IL_Pmax > 3.0%).
"""
from __future__ import annotations

import math
from typing import Any

# Traffic-light thresholds aligned with engineering verification policy
RED_IL_IMAX_PCT = 1.0
RED_IL_VMAX_PCT = 0.5
RED_IL_VMIN_PCT = 1.5
YELLOW_IL_PMAX_PCT = 3.0
RED_BESS_RTE_DIVERGENCE_PP = 8.0
RED_BESS_IMBALANCE_RATIO = 1.02

_ALWAYS_RED_CODES = frozenset({
    "INVERTER_OVERVOLTAGE",
    "INVERTER_CURRENT_LIMIT",
    "INVERTER_UNDERVOLTAGE",
    "LOAD_NOT_ENABLED",
    "IRRADIANCE_OUTPUT_PHASE_MISMATCH",
    "E_GRID_EXCEEDS_EARRAY",
    "TRANSFORMER_THERMAL_NONCOMPLIANT",
})
_HIGH_SEVERITY_RED_CODES = frozenset({
    "PR_TOO_LOW",
    "PR_TOO_HIGH",
    "PR_ANOMALY",
    "HIGH_IRRADIANCE_ZERO_OUTPUT",
    "UNMET_LOAD_HIGH",
    "NIGHTTIME_EXPORT",
    "NIGHT_EXPORT_ANOMALY",
    "STANDALONE_LOL_HIGH",
})
_SYNTHETIC_WEATHER_SOURCES = frozenset({"synthetic_template", "monthly_synthetic", "synthetic", "unknown"})
_VERIFIED_TRUST_TIERS = frozenset({"datasheet_verified", "manufacturer_verified", "verified"})
MIN_ENGINEERING_GRADE_RULES = 3


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def audit_bess_energy_balance(
    bess_metrics: dict[str, Any],
    *,
    expected_rte_pct: float | None = None,
    usable_energy_kwh: float | None = None,
) -> dict[str, Any]:
    """Check BESS energy conservation and simulated RTE vs catalog/declared RTE."""
    ch = _opt_float(bess_metrics.get("battery_charge_kwh"))
    dis = _opt_float(bess_metrics.get("battery_discharge_kwh"))
    findings: list[dict[str, Any]] = []

    if ch is None or dis is None:
        return {"evaluated": False, "observed_rte_pct": None, "findings": findings}

    soc_margin = max(1.0, float(usable_energy_kwh or 0.0))
    if ch <= 1e-6 and dis > soc_margin:
        findings.append({
            "code": "BESS_ENERGY_IMBALANCE",
            "light": "red",
            "metric": "battery_discharge_vs_charge",
            "observed": round(dis, 2),
            "threshold": round(soc_margin, 2),
            "unit": "kWh",
            "message": f"BESS discharged {dis:.1f} kWh with near-zero charge ({ch:.1f} kWh).",
        })
        return {"evaluated": True, "observed_rte_pct": None, "findings": findings}

    if ch <= 1e-6:
        return {"evaluated": True, "observed_rte_pct": None, "findings": findings}

    if dis > ch * RED_BESS_IMBALANCE_RATIO + soc_margin:
        findings.append({
            "code": "BESS_ENERGY_IMBALANCE",
            "light": "red",
            "metric": "battery_discharge_vs_charge",
            "observed": round(dis, 2),
            "threshold": round(ch * RED_BESS_IMBALANCE_RATIO + soc_margin, 2),
            "unit": "kWh",
            "message": (
                f"BESS energy conservation violated: discharged {dis:.1f} kWh exceeds charged "
                f"{ch:.1f} kWh (+ SOC reserve {soc_margin:.1f} kWh)."
            ),
        })

    observed_rte_pct = round((dis / ch) * 100.0, 2)
    soc_delta = _opt_float(bess_metrics.get("soc_delta_kwh"))
    enough_cycling = ch >= max(10.0 * soc_margin, 500.0)
    if soc_delta is not None:
        eff_dis = max(0.0, dis - soc_delta)
        eval_rte_pct = round((eff_dis / ch) * 100.0, 2)
        check_rte = True
    else:
        eval_rte_pct = observed_rte_pct
        check_rte = enough_cycling

    if check_rte and eval_rte_pct > 100.5:
        findings.append({
            "code": "BESS_ENERGY_IMBALANCE",
            "light": "red",
            "metric": "observed_rte_pct",
            "observed": eval_rte_pct,
            "threshold": 100.0,
            "unit": "%",
            "message": f"Simulated BESS RTE ({eval_rte_pct:.1f}%) exceeds physical 100% bound.",
        })
    elif check_rte and expected_rte_pct is not None and math.isfinite(expected_rte_pct):
        diff_pp = abs(eval_rte_pct - float(expected_rte_pct))
        if diff_pp > RED_BESS_RTE_DIVERGENCE_PP:
            findings.append({
                "code": "BESS_RTE_DIVERGENCE",
                "light": "red",
                "metric": "rte_divergence_pp",
                "observed": round(diff_pp, 2),
                "threshold": RED_BESS_RTE_DIVERGENCE_PP,
                "unit": "pp",
                "message": (
                    f"Simulated BESS RTE ({eval_rte_pct:.1f}%) diverges by {diff_pp:.1f} pp "
                    f"from catalog/declared RTE ({expected_rte_pct:.1f}%)."
                ),
            })

    return {"evaluated": True, "observed_rte_pct": observed_rte_pct, "findings": findings}


def propose_bounded_ab_retry(
    diagnostics: dict[str, Any] | None,
    *,
    current_sizing: dict[str, Any] | None = None,
    selection_top_candidates: list[dict[str, Any]] | None = None,
    min_series_allowed: int | None = None,
) -> dict[str, Any]:
    """Propose at most ONE bounded, reversible engineering A/B retry action.

    Only triggers on the 3 explicit reversible electrical signals:
      1. IL_Vmax > 0.5% (or INVERTER_OVERVOLTAGE) -> decrement n_series by 1
      2. IL_Imax > 1.0% (INVERTER_CURRENT_LIMIT)  -> switch to Top-2 higher-Idc OND
      3. IL_Pmax > 3.0% (INVERTER_CLIPPING_HIGH)  -> adjust inverter/string count
    """
    findings = (diagnostics or {}).get("findings") or []
    by_code = {str(f.get("code") or ""): f for f in findings}

    # Priority 1: Overvoltage (IL_Vmax) -> decrement string series length by 1
    ov = by_code.get("INVERTER_OVERVOLTAGE")
    if ov is not None:
        obs = _opt_float(ov.get("observed"))
        unit = str(ov.get("unit") or "")
        triggers = (unit == "%" and obs is not None and obs > RED_IL_VMAX_PCT) or (unit != "%" and (obs is None or obs > 0.0))
        if triggers:
            cur_ser = int(current_sizing["n_series"]) if (current_sizing and current_sizing.get("n_series")) else None
            proposed_ser = (cur_ser - 1) if cur_ser is not None else None
            feasible = True
            note = "Decrement series modules per string by 1 to eliminate inverter overvoltage clipping."
            if proposed_ser is not None and min_series_allowed is not None and proposed_ser < min_series_allowed:
                feasible = False
                note = (
                    f"Cannot safely decrement n_series to {proposed_ser} (below hot-Vmp minimum {min_series_allowed}); "
                    "select an inverter with higher VAbsMax/VMppMax."
                )
            return {
                "should_retry": feasible,
                "trigger_code": "INVERTER_OVERVOLTAGE",
                "action": "decrement_series_module",
                "reversible": True,
                "max_retries": 1,
                "parameters": {
                    "delta_n_series": -1,
                    **({"from_n_series": cur_ser, "to_n_series": proposed_ser} if cur_ser is not None else {}),
                },
                "reason": note,
            }

    # Priority 2: Current clipping (IL_Imax > 1.0%) -> swap to Top-2 higher-current inverter
    imax = by_code.get("INVERTER_CURRENT_LIMIT")
    if imax is not None:
        obs = _opt_float(imax.get("observed"))
        if obs is None or obs > RED_IL_IMAX_PCT:
            cur_ond_id = (current_sizing or {}).get("ond_component_id")
            cur_idc = _opt_float((current_sizing or {}).get("idc_max_per_mppt_a"))
            alt_cand = None
            for cand in selection_top_candidates or ():
                cid = cand.get("component_id")
                cand_idc = _opt_float((cand.get("electrical_limits") or {}).get("idc_max_per_mppt_a"))
                if cid == cur_ond_id:
                    continue
                if cur_idc is None or (cand_idc is not None and cand_idc > cur_idc):
                    alt_cand = cand
                    break
            if alt_cand is not None:
                return {
                    "should_retry": True,
                    "trigger_code": "INVERTER_CURRENT_LIMIT",
                    "action": "swap_inverter_higher_current",
                    "reversible": True,
                    "max_retries": 1,
                    "parameters": {
                        "from_ond_component_id": cur_ond_id,
                        "to_ond_component_id": alt_cand.get("component_id"),
                        "to_native_filename": alt_cand.get("native_filename"),
                        "to_idc_max_per_mppt_a": (alt_cand.get("electrical_limits") or {}).get("idc_max_per_mppt_a"),
                        "to_sizing": alt_cand.get("sizing"),
                    },
                    "reason": (
                        f"IL_Imax={obs}% exceeded {RED_IL_IMAX_PCT}%; retrying with higher-current catalog "
                        f"candidate {alt_cand.get('component_id')} for A/B verification."
                    ),
                }
            return {
                "should_retry": True,
                "trigger_code": "INVERTER_CURRENT_LIMIT",
                "action": "reduce_strings_per_mppt",
                "reversible": True,
                "max_retries": 1,
                "parameters": {"delta_strings_per_mppt": -1},
                "reason": (
                    f"IL_Imax={obs}% exceeded {RED_IL_IMAX_PCT}% and no higher-current Top-3 catalog OND was supplied; "
                    "retry with 1 fewer parallel string per MPPT or add a higher-Idc inverter."
                ),
            }

    # Priority 3: Power clipping (IL_Pmax > 3.0%) -> adjust inverter count / string count
    pmax = by_code.get("INVERTER_CLIPPING_HIGH")
    if pmax is not None:
        obs = _opt_float(pmax.get("observed"))
        if obs is None or obs > YELLOW_IL_PMAX_PCT:
            cur_inv = int(current_sizing["n_inverters"]) if (current_sizing and current_sizing.get("n_inverters")) else None
            return {
                "should_retry": True,
                "trigger_code": "INVERTER_CLIPPING_HIGH",
                "action": "adjust_inverter_or_string_count",
                "reversible": True,
                "max_retries": 1,
                "parameters": {
                    "delta_n_inverters": 1,
                    **({"from_n_inverters": cur_inv, "to_n_inverters": cur_inv + 1} if cur_inv is not None else {}),
                },
                "reason": (
                    f"IL_Pmax={obs}% exceeded {YELLOW_IL_PMAX_PCT}%; retrying +1 inverter (lower DC/AC ratio) "
                    "for A/B energy-vs-CAPEX comparison without altering site constraints."
                ),
            }

    return {
        "should_retry": False,
        "trigger_code": None,
        "action": None,
        "reversible": False,
        "max_retries": 1,
        "parameters": {},
        "reason": "No bounded automatic A/B retry trigger fired.",
    }


def evaluate_verification_gate(
    diagnostics: dict[str, Any] | None = None,
    *,
    bess_metrics: dict[str, Any] | None = None,
    expected_bess_rte_pct: float | None = None,
    usable_bess_kwh: float | None = None,
    provenance: dict[str, Any] | None = None,
    _bound_inputs: dict[str, Any] | None = None,
    selection_meta: dict[str, Any] | None = None,
    current_sizing: dict[str, Any] | None = None,
    selection_top_candidates: list[dict[str, Any]] | None = None,
    min_series_allowed: int | None = None,
) -> dict[str, Any]:
    """Evaluate post-simulation traffic lights and Conclusion Confidence Gate."""
    red_flags: list[dict[str, Any]] = []
    yellow_flags: list[dict[str, Any]] = []
    assumptions_disclosure: list[str] = []

    def add_flag(target: list[dict[str, Any]], code: str, source: str, message: str, **extra: Any) -> None:
        entry = {"code": code, "source": source, "message": message}
        entry.update({k: v for k, v in extra.items() if v is not None})
        target.append(entry)

    # 1. Simulation CSV diagnostics classification
    if diagnostics is not None:
        if diagnostics.get("status") == "blocked":
            issues = diagnostics.get("issues") or ["Simulation diagnostics status is blocked."]
            add_flag(red_flags, "DIAGNOSTICS_BLOCKED", "simulation", "; ".join(str(x) for x in issues))

        for f in diagnostics.get("findings") or ():
            code = str(f.get("code") or "UNKNOWN")
            sev = str(f.get("severity") or "info")
            msg = str(f.get("message") or code)
            obs = f.get("observed")
            thr = f.get("threshold")
            unit = f.get("unit")

            if code in _ALWAYS_RED_CODES:
                if code == "INVERTER_CURRENT_LIMIT":
                    v = _opt_float(obs)
                    if v is None or v > RED_IL_IMAX_PCT:
                        add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=RED_IL_IMAX_PCT, unit=unit)
                    else:
                        add_flag(yellow_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
                elif code == "INVERTER_UNDERVOLTAGE":
                    v = _opt_float(obs)
                    if v is None or v > RED_IL_VMIN_PCT:
                        add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=RED_IL_VMIN_PCT, unit=unit)
                    else:
                        add_flag(yellow_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
                elif code == "INVERTER_OVERVOLTAGE":
                    v = _opt_float(obs)
                    if str(unit or "") == "%" and v is not None and v <= RED_IL_VMAX_PCT:
                        add_flag(yellow_flags, code, "simulation", msg, observed=obs, threshold=RED_IL_VMAX_PCT, unit=unit)
                    else:
                        add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
                else:
                    add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
            elif code in _HIGH_SEVERITY_RED_CODES and sev in ("high", "critical"):
                add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
            elif sev == "critical":
                add_flag(red_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)
            elif sev in ("medium", "high"):
                add_flag(yellow_flags, code, "simulation", msg, observed=obs, threshold=thr, unit=unit)

    # 2. BESS energy balance & RTE conservation audit
    bess_audit = None
    if bess_metrics is not None:
        bess_audit = audit_bess_energy_balance(
            bess_metrics,
            expected_rte_pct=expected_bess_rte_pct,
            usable_energy_kwh=usable_bess_kwh,
        )
        for bf in bess_audit.get("findings") or ():
            target = red_flags if bf.get("light") == "red" else yellow_flags
            add_flag(
                target,
                str(bf["code"]),
                "bess_audit",
                str(bf["message"]),
                observed=bf.get("observed"),
                threshold=bf.get("threshold"),
                unit=bf.get("unit"),
            )

    # 3. Component trust_tier, Generic fallback, and weather/load provenance
    prov = provenance or {}
    sel = selection_meta or {}
    used_generic = bool(sel.get("used_generic_fallback"))

    comp_entries = [c for c in (prov.get("components") or ()) if isinstance(c, dict)]
    if _bound_inputs:
        comp_entries.extend(_bound_inputs["components"])
    else:
        assumptions_disclosure.append("Component, weather and applicable load sources are not bound to this simulation run.")
    for comp in comp_entries:
        role = str(comp.get("role") or "component")
        cid = str(comp.get("component_id") or comp.get("name") or role)
        tier = str(comp.get("trust_tier") or "").strip().lower()
        is_gen = bool(comp.get("is_generic")) or tier == "unverified_workspace_fallback" or cid.lower().startswith("generic")
        if is_gen:
            used_generic = True
            add_flag(
                red_flags,
                "UNVERIFIED_GENERIC_COMPONENT",
                "provenance",
                f"{role} ({cid}) uses unverified Generic/workspace fallback hardware; investment conclusion blocked.",
            )
        elif tier == "datasheet_verified_with_assumptions":
            fields = list(comp.get("assumption_fields") or ())
            detail = f" (fields: {', '.join(fields)})" if fields else ""
            msg = f"{role} ({cid}) is datasheet_verified_with_assumptions{detail}."
            add_flag(yellow_flags, "ASSUMED_COMPONENT_SPECS", "provenance", msg)
            assumptions_disclosure.append(msg)
        elif tier not in _VERIFIED_TRUST_TIERS:
            msg = f"{role} ({cid}) lacks a verified trust_tier (got {tier or 'missing'!r}); downgraded from engineering_grade to preliminary_with_assumptions."
            assumptions_disclosure.append(msg)

    if used_generic and not any(r["code"] == "UNVERIFIED_GENERIC_COMPONENT" for r in red_flags):
        add_flag(
            red_flags,
            "UNVERIFIED_GENERIC_COMPONENT",
            "selection",
            "Selection used unverified workspace Generic fallback; final investment conclusion blocked.",
        )

    weather_src = str(prov.get("weather_source") or (_bound_inputs or {}).get("weather_source") or "").strip().lower()
    if weather_src in _SYNTHETIC_WEATHER_SOURCES:
        msg = f"Weather input uses non-measured source '{weather_src}'; treat yield as preliminary."
        add_flag(yellow_flags, "SYNTHETIC_WEATHER_SOURCE", "provenance", msg)
        assumptions_disclosure.append(msg)
    elif weather_src not in ("measured", "measured_8760"):
        assumptions_disclosure.append(
            "Measured weather source was not confirmed; downgraded from engineering_grade to preliminary_with_assumptions."
        )

    load_src = str(prov.get("load_source") or "").strip().lower()
    if load_src and load_src not in ("measured", "measured_8760"):
        msg = f"Load profile uses template/simplified source '{load_src}' rather than measured 8760 hourly data."
        add_flag(yellow_flags, "SYNTHETIC_LOAD_PROFILE", "provenance", msg)
        assumptions_disclosure.append(msg)

    for raw_a in (*(sel.get("assumptions") or ()), *(prov.get("assumptions") or ())):
        if isinstance(raw_a, str) and raw_a.strip():
            assumptions_disclosure.append(raw_a.strip())

    # 3b. Positive-evidence checks: engineering_grade requires verified components,
    # non-synthetic weather provenance, adequate diagnostic rule coverage, and full-year proof.
    if not comp_entries:
        assumptions_disclosure.append(
            "Component provenance was not supplied; downgraded from engineering_grade to preliminary_with_assumptions."
        )
    if diagnostics is None:
        assumptions_disclosure.append(
            "Post-simulation diagnostics were not supplied; downgraded from engineering_grade to preliminary_with_assumptions."
        )
    else:
        eval_cnt = diagnostics.get("evaluated_rule_count")
        if not isinstance(eval_cnt, int) or isinstance(eval_cnt, bool) or eval_cnt < MIN_ENGINEERING_GRADE_RULES:
            got_cnt = eval_cnt if (isinstance(eval_cnt, int) and not isinstance(eval_cnt, bool)) else "missing"
            assumptions_disclosure.append(
                f"Insufficient physics diagnostic rule coverage ({got_cnt} evaluated < {MIN_ENGINEERING_GRADE_RULES} required); downgraded to preliminary_with_assumptions."
            )
        rows = diagnostics.get("rows")
        step_min = diagnostics.get("step_minutes")
        if not (isinstance(rows, int) and not isinstance(rows, bool) and rows > 0 and isinstance(step_min, (int, float)) and not isinstance(step_min, bool) and step_min > 0):
            assumptions_disclosure.append(
                "Diagnostic summary lacks row/step_minutes coverage metadata proving full-year (>= 8736h) simulation; downgraded to preliminary_with_assumptions."
            )
        else:
            sim_hours = rows * (float(step_min) / 60.0)
            if sim_hours < 8736.0:
                assumptions_disclosure.append(
                    f"Simulation CSV covers {sim_hours:.1f} hours (< 8736h full-year threshold); yield is preliminary."
                )

    assumptions_disclosure = list(dict.fromkeys(assumptions_disclosure))

    # 4. Roll up traffic light & conclusion confidence tier
    if red_flags:
        traffic_light = "red"
        confidence_tier = "blocked_diagnostic_only"
        allow_investment = False
        suppress_headline_econ = True
        verdict_zh = "红灯阻断（仅限诊断）：存在未消除的电气/储能异常或未认证 Generic 器件，已屏蔽推荐投资与 IRR 主结论。"
        verdict_en = "BLOCKED (Diagnostic Only): Unresolved red electrical/BESS anomalies or unverified Generic fallback; headline investment recommendation and IRR suppressed."
    elif yellow_flags or assumptions_disclosure:
        traffic_light = "yellow"
        confidence_tier = "preliminary_with_assumptions"
        allow_investment = True
        suppress_headline_econ = False
        verdict_zh = "黄灯初筛（含假设披露）：无硬性电气红灯，但包含假设器件、模板数据或黄灯告警，报告顶部已集中披露全部假设。"
        verdict_en = "PRELIMINARY (With Assumptions): No red blockers, but contains assumed component fields, template inputs, or yellow warnings; all assumptions disclosed upfront."
    else:
        traffic_light = "green"
        confidence_tier = "engineering_grade"
        allow_investment = True
        suppress_headline_econ = False
        verdict_zh = "绿灯通过（工程级）：器件全部经手册校验、无模板假设且 8760h 仿真体检无红黄灯。"
        verdict_en = "ENGINEERING GRADE: All datasheet-verified components, non-synthetic inputs, and clean 8760h simulation diagnostics."

    retry_proposal = propose_bounded_ab_retry(
        diagnostics,
        current_sizing=current_sizing,
        selection_top_candidates=selection_top_candidates,
        min_series_allowed=min_series_allowed,
    )

    return {
        "traffic_light": traffic_light,
        "confidence_tier": confidence_tier,
        "allow_investment_conclusion": allow_investment,
        "suppress_headline_economics": suppress_headline_econ,
        "verdict_zh": verdict_zh,
        "verdict_en": verdict_en,
        "red_count": len(red_flags),
        "yellow_count": len(yellow_flags),
        "red_flags": red_flags,
        "yellow_flags": yellow_flags,
        "assumptions_disclosure": assumptions_disclosure,
        "bound_inputs": _bound_inputs,
        "bess_audit": bess_audit,
        "bounded_retry_proposal": retry_proposal,
    }


def merge_verification_gates(
    server_gate: dict[str, Any],
    supplied_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Monotonically merge a caller-supplied gate onto server_gate (can only tighten, never relax)."""
    if not isinstance(supplied_gate, dict):
        return server_gate
    red_flags = list(server_gate.get("red_flags") or ())
    yellow_flags = list(server_gate.get("yellow_flags") or ())
    assumptions = list(server_gate.get("assumptions_disclosure") or ())

    seen_r = {(str(r.get("code")), str(r.get("message"))) for r in red_flags}
    for r in supplied_gate.get("red_flags") or ():
        if isinstance(r, dict):
            key = (str(r.get("code") or "SUPPLIED_RED"), str(r.get("message") or ""))
            if key not in seen_r:
                seen_r.add(key)
                red_flags.append({"code": key[0], "source": str(r.get("source") or "supplied"), "message": key[1]})

    seen_y = {(str(y.get("code")), str(y.get("message"))) for y in yellow_flags}
    for y in supplied_gate.get("yellow_flags") or ():
        if isinstance(y, dict):
            key = (str(y.get("code") or "SUPPLIED_YELLOW"), str(y.get("message") or ""))
            if key not in seen_y:
                seen_y.add(key)
                yellow_flags.append({"code": key[0], "source": str(y.get("source") or "supplied"), "message": key[1]})

    for a in supplied_gate.get("assumptions_disclosure") or ():
        if isinstance(a, str) and a.strip():
            assumptions.append(a.strip())
    assumptions = list(dict.fromkeys(assumptions))

    # Caller requesting blocked_diagnostic_only is respected; caller can NEVER downgrade a server red gate
    if (supplied_gate.get("confidence_tier") == "blocked_diagnostic_only" or supplied_gate.get("traffic_light") == "red"
            or supplied_gate.get("allow_investment_conclusion") is False
            or supplied_gate.get("suppress_headline_economics") is True) and not red_flags:
        red_flags.append({
            "code": "SUPPLIED_BLOCKED_GATE",
            "source": "supplied",
            "message": str(supplied_gate.get("verdict_en") or "Caller marked verification gate as blocked_diagnostic_only."),
        })

    if red_flags:
        traffic_light, tier, allow_inv, suppress = "red", "blocked_diagnostic_only", False, True
        v_zh = "红灯阻断（仅限诊断）：存在未消除的电气/储能异常或未认证 Generic 器件，已屏蔽推荐投资与 IRR 主结论。"
        v_en = "BLOCKED (Diagnostic Only): Unresolved red electrical/BESS anomalies or unverified Generic fallback; headline investment recommendation and IRR suppressed."
    elif yellow_flags or assumptions or supplied_gate.get("confidence_tier") == "preliminary_with_assumptions":
        traffic_light, tier, allow_inv, suppress = "yellow", "preliminary_with_assumptions", True, False
        v_zh = "黄灯初筛（含假设披露）：无硬性电气红灯，但包含假设器件、模板数据或黄灯告警，报告顶部已集中披露全部假设。"
        v_en = "PRELIMINARY (With Assumptions): No red blockers, but contains assumed component fields, template inputs, or yellow warnings; all assumptions disclosed upfront."
    else:
        traffic_light, tier, allow_inv, suppress = "green", "engineering_grade", True, False
        v_zh = server_gate["verdict_zh"]
        v_en = server_gate["verdict_en"]

    if any(flag["code"] == "BESS_VERIFICATION_INCOMPLETE" for flag in red_flags):
        v_zh = "储能复核未得到可比的合格方案。投资结论已暂停，请检查复核范围、数据完整性和诊断结果。"
        v_en = "No comparable storage candidate passed verification. Investment conclusions are withheld pending review."
    return {
        **server_gate,
        "traffic_light": traffic_light,
        "confidence_tier": tier,
        "allow_investment_conclusion": allow_inv,
        "suppress_headline_economics": suppress,
        "verdict_zh": v_zh,
        "verdict_en": v_en,
        "red_count": len(red_flags),
        "yellow_count": len(yellow_flags),
        "red_flags": red_flags,
        "yellow_flags": yellow_flags,
        "assumptions_disclosure": assumptions,
    }

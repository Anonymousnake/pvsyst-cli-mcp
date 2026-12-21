"""Pure remediation and feasibility preflight helpers."""
from __future__ import annotations

import math
from typing import Any


def validate_calendar_storage(spec: dict) -> None:
    if spec.get("calendar") is None:
        return
    bess = spec.get("bess_sizing")
    if bess is not None:
        values = bess.get("bess_kwh_values")
        if not isinstance(values, (list, tuple)) or not values or any(
                type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
            raise ValueError("Calendar mode requires explicit nonnegative bess_kwh_values")
        if bess.get("catalog_bess") is not None:
            raise ValueError("Feasibility calendar mode does not support catalog_bess")
        verify_k = int(bess.get("verify_top_k") or 0)
        phases = (spec.get("calendar") or {}).get("phases") or ()
        if verify_k > 0 and len(phases) > 1:
            raise ValueError(
                "calendar phased BESS sizing does not support verify_top_k > 0 when calendar has multiple phases"
            )
    if spec.get("auto_tou_schedule") is True:
        raise ValueError("Feasibility calendar mode does not support auto_tou_schedule")


def _parse_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    try:
        num = float(str(value).strip())
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _sizing_max_series(sizing_hint: dict | None) -> int | None:
    if not isinstance(sizing_hint, dict) or sizing_hint.get("status") != "ready":
        return None
    rec = sizing_hint.get("recommended") or {}
    feasible = rec.get("feasible_series_range")
    if isinstance(feasible, (list, tuple)) and len(feasible) == 2 and type(feasible[1]) is int:
        return feasible[1]
    legacy = (sizing_hint.get("string_bounds") or {}).get("max_modules_in_series")
    if type(legacy) is int:
        return legacy
    val = rec.get("series_modules")
    return val if type(val) is int else None


def _record_nmod_serie_action(
    sub0: dict,
    sub_updates: dict[str, Any],
    actions: list[dict[str, Any]],
    *,
    code: str,
    cur: int,
    new_val: int,
    reason: str,
) -> bool:
    sub_updates["NModSerie"] = new_val
    actions.append({
        "finding_code": code,
        "target": f"subarray[{sub0['id']}].NModSerie",
        "before": cur,
        "after": new_val,
        "reason": reason,
    })
    return True


def remediation_updates(sub0, orient0, findings, sizing_hint, allow_resize):
    sub_updates: dict[str, Any] = {}
    orient_updates: dict[str, Any] = {}
    actions: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []

    series_changed = False
    for finding in findings:
        code = finding.get("code")
        if code == "INVERTER_OVERVOLTAGE" and sub0 is not None and not series_changed:
            cur = _parse_int((sub0.get("values") or {}).get("NModSerie"))
            if cur is not None and cur > 1:
                s_max = _sizing_max_series(sizing_hint)
                suggested_max = s_max if (s_max is not None and 1 <= s_max < cur) else None
                new_val = suggested_max if suggested_max is not None else max(1, cur - max(1, round(cur * 0.1)))
                if new_val < cur:
                    series_changed = _record_nmod_serie_action(
                        sub0, sub_updates, actions, code=code, cur=cur, new_val=new_val,
                        reason=(
                            f"Reduce string length from {cur} to {new_val} to clear IL_Vmax overvoltage"
                            + (" (from suggest_sizing cold Voc bound)" if suggested_max else " (-10% step)")
                        ),
                    )

        elif code == "INVERTER_UNDERVOLTAGE" and sub0 is not None and not series_changed:
            cur = _parse_int((sub0.get("values") or {}).get("NModSerie"))
            if cur is not None:
                step = max(1, round(cur * 0.1))
                new_val = cur + step
                s_max = _sizing_max_series(sizing_hint)
                if s_max is not None:
                    new_val = min(new_val, s_max)
                if new_val > cur:
                    series_changed = _record_nmod_serie_action(
                        sub0, sub_updates, actions, code=code, cur=cur, new_val=new_val,
                        reason=f"Increase string length from {cur} to {new_val} to keep hot Vmp above VMppMin",
                    )

        elif code == "INVERTER_CLIPPING_HIGH" and sub0 is not None and allow_resize:
            vals = sub0.get("values") or {}
            cur_str = _parse_int(vals.get("NStringCh"))
            cur_mppt = _parse_int(vals.get("NInvMPPT")) or 1
            if cur_str is not None and cur_str > cur_mppt:
                # Reduce strings by one MPPT-divisible step (at least 1 string, preserving divisibility)
                step = cur_mppt if cur_str >= 2 * cur_mppt else 1
                new_str = max(1, cur_str - step)
                if new_str < cur_str and "NStringCh" not in sub_updates:
                    sub_updates["NStringCh"] = new_str
                    actions.append({
                        "finding_code": code,
                        "target": f"subarray[{sub0['id']}].NStringCh",
                        "before": cur_str,
                        "after": new_str,
                        "reason": f"Reduce parallel strings from {cur_str} to {new_str} to lower DC/AC ratio and IL_Pmax clipping",
                    })

        elif code == "SHADING_LOSS_HIGH" and orient0 is not None:
            ovals = orient0.get("values") or {}
            ft = ovals.get("FieldType")
            if ft in ("Sheds", "UnlimSheds", "UnlimTracking") and "Pitch" in ovals:
                cur_pitch = _parse_float(ovals.get("Pitch"))
                if cur_pitch is not None and cur_pitch > 0:
                    new_pitch = round(cur_pitch * 1.15, 2)
                    tool_name = "pvsyst_simulate_design"
                    advisories.append({
                        "finding_code": code,
                        "action": "manual_tool_call",
                        "message": f"Increase row pitch +15% ({cur_pitch} m -> {new_pitch} m) using {tool_name} to reduce inter-row shading.",
                    })
            elif ft == "FixedPlane" and "FieldTilt" in ovals:
                cur_tilt = _parse_float(ovals.get("FieldTilt"))
                if cur_tilt is not None and cur_tilt > 10.0 and "FieldTilt" not in orient_updates:
                    new_tilt = round(max(10.0, cur_tilt - 5.0), 1)
                    orient_updates["FieldTilt"] = new_tilt
                    actions.append({
                        "finding_code": code,
                        "target": f"orientation[{orient0['id']}].FieldTilt",
                        "before": cur_tilt,
                        "after": new_tilt,
                        "reason": f"Lower plane tilt ({cur_tilt} deg -> {new_tilt} deg) to reduce near-shading loss",
                    })

        elif code == "LOAD_NOT_ENABLED":
            advisories.append({
                "finding_code": code,
                "action": "manual_tool_call",
                "message": "Rebind hourly load so root pvVCalcul.Flags bit 19 ($00080000) is enabled.",
            })
        elif code in ("SOILING_LOSS_HIGH", "GRID_CURTAILMENT_HIGH", "UNMET_LOAD_HIGH",
                      "SOC_PINNED_LOW", "SOC_PINNED_HIGH", "NIGHTTIME_EXPORT",
                      "IRRADIANCE_OUTPUT_PHASE_MISMATCH"):
            advisories.append({
                "finding_code": code,
                "action": "manual_review",
                "message": "; ".join(finding.get("recommended_actions") or [finding.get("message", "")]),
            })

    return sub_updates, orient_updates, actions, advisories


def study_ageing_years(spec, design_spec, existing_csv):
    ageing_years: list[int] | None = None
    if (raw_age_yrs := spec.get("ageing_years")) is not None:
        if (not isinstance(raw_age_yrs, list) or not 2 <= len(raw_age_yrs) <= 20
                or any(type(y) is not int or not 1 <= y <= 50 for y in raw_age_yrs)
                or len(set(raw_age_yrs)) != len(raw_age_yrs)):
            raise ValueError("spec.ageing_years must list 2..20 unique integer years in 1..50")
        if design_spec and design_spec.get("scope") == "stand_alone":
            raise ValueError("spec.ageing_years is only supported for Grid PV systems")
        if existing_csv and (not spec.get("existing_project") or not spec.get("existing_variant")):
            raise ValueError("spec.existing_project and spec.existing_variant are required with spec.ageing_years")
        ageing_years = sorted(raw_age_yrs)
    return ageing_years


SHARDED_STAGE2_ERROR = (
    "Stage-2 native BESS verification is not supported on multi-zone sharded designs; set verify_top_k=0"
)


def design_declares_sharding(design: Any) -> bool:
    """Return whether a design request necessarily expands into independent shards."""
    if not isinstance(design, dict):
        return False
    zones = design.get("zones")
    if isinstance(zones, (list, tuple)) and len(zones) > 1:
        return True
    layout = design.get("ground_layout")
    orientations = layout.get("sub_orientations") if isinstance(layout, dict) else None
    return bool(
        design.get("variant_policy") == "independent"
        and isinstance(orientations, (list, tuple))
        and len(orientations) > 8
    )


def enforce_sharded_stage2_preflight(spec: dict[str, Any], summary: Any = None) -> None:
    """Fail closed before any BESS Stage-2 side effect on sharded designs."""
    bess = spec.get("bess_sizing") if isinstance(spec, dict) else None
    try:
        verify_top_k = int(bess.get("verify_top_k", 0)) if isinstance(bess, dict) else 0
    except (TypeError, ValueError):
        verify_top_k = 0
    sharded = design_declares_sharding(spec.get("design") if isinstance(spec, dict) else None)
    if isinstance(summary, dict):
        try:
            sharded = sharded or int(summary.get("shard_count", 0)) > 1
        except (TypeError, ValueError):
            sharded = sharded or bool(summary.get("shards"))
    if sharded and verify_top_k > 0:
        raise ValueError(SHARDED_STAGE2_ERROR)

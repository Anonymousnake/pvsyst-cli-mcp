"""Diagnostic thresholds, unit conversions and variant/grid-limit context checks."""
from __future__ import annotations

import math
import re

from pvsyst_auto.pvobject import root_block
from pvsyst_auto.results import ENERGY_TO_KWH, IRRAD_UNIT_KIND, POWER_TO_KW

SEVERITY_ORDER = {"none": 0, "info": 1, "medium": 2, "high": 3, "critical": 4}

DEFAULT_THRESHOLDS: dict[str, float] = {
    "pr_min": 0.65, "pr_max": 0.94, "bifacial_pr_min": 0.70, "bifacial_pr_max": 1.12,
    "clipping_loss_max_pct": 3.0, "overvoltage_loss_max_kwh": 0.0,
    "undervoltage_loss_max_pct": 1.5, "current_limit_loss_max_pct": 1.0,
    "threshold_loss_max_pct": 2.0, "shading_loss_max_pct": 12.0,
    "electrical_shading_max_pct": 8.0, "soiling_loss_max_pct": 5.0,
    "curtailment_max_pct": 5.0, "unmet_load_max_pct": 10.0, "soc_pinned_max_pct": 35.0,
    "zero_output_irrad_min_w_m2": 100.0, "zero_output_max_hours": 24.0,
    "night_export_max_kwh": 1.0, "phase_lag_max_hours": 2.0,
}

_APPARENT_POWER_SCALE = {"VA": 0.001, "kVA": 1.0}
_APPARENT_ENERGY_SCALE = {"VAh": 0.001, "kVAh": 1.0}
_PR_SCALE = {"ratio": 1.0, "%": 0.01}
_HEX_FLAG = re.compile(r"\$[0-9a-fA-F]{1,8}")
_LOAD_FLAG_BIT = 0x00080000
_GRID_LIMIT_ENABLED_BIT = 0x01000000
_GRID_LIMIT_APPARENT_BIT = 0x02000000
_LOCAL_USE_COLUMNS = (
    "E_User", "E_Solar", "EFrGrid", "E_Miss", "EUseful", "EDirUse",
    "EBatCh", "EBatDis", "SOC", "SOC_End", "SOC_Beg", "SOCmean",
)
_GENERATION_COLUMNS = ("EArray", "EOutInv", "E_Avail")

_INV_LIMIT_RULES = (
    ("IL_Pmax", "INVERTER_CLIPPING_HIGH", "clipping_loss_max_pct", "medium",
     "Inverter overpower clipping loss (IL_Pmax)",
     "Review DC/AC ratio (NInverter / NStringCh / GInverter) or evaluate PeakShaving storage."),
    ("IL_Vmin", "INVERTER_UNDERVOLTAGE", "undervoltage_loss_max_pct", "high",
     "Inverter under-voltage loss (IL_Vmin)",
     "Increase NModSerie so hot string Vmp stays above inverter VMppMin."),
    ("IL_Imax", "INVERTER_CURRENT_LIMIT", "current_limit_loss_max_pct", "high",
     "Inverter current-limit loss (IL_Imax)",
     "Reduce parallel strings per MPPT or select an inverter with higher IDCMax."),
    ("IL_Pmin", "INVERTER_THRESHOLD_LOSS", "threshold_loss_max_pct", "medium",
     "Inverter power-threshold loss (IL_Pmin)",
     "Verify inverter is not oversized relative to installed DC capacity."),
)


def _validate_thresholds(overrides: dict | None) -> dict[str, float]:
    merged = dict(DEFAULT_THRESHOLDS)
    if overrides is None:
        return merged
    if not isinstance(overrides, dict):
        raise ValueError("thresholds must be a mapping of threshold names to finite numbers")
    unknown = sorted(set(overrides) - set(DEFAULT_THRESHOLDS))
    if unknown:
        raise ValueError("Unknown diagnostic threshold keys: " + ", ".join(unknown))
    for key, val in overrides.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise ValueError(f"thresholds.{key} must be a finite nonnegative number")
        merged[key] = float(val)
    if merged["pr_min"] >= merged["pr_max"]:
        raise ValueError("thresholds.pr_min must be less than thresholds.pr_max")
    if merged["bifacial_pr_min"] >= merged["bifacial_pr_max"]:
        raise ValueError("thresholds.bifacial_pr_min must be less than thresholds.bifacial_pr_max")
    return merged


def _to_kwh(raw_sum: float, unit: str, step_hours: float) -> float | None:
    if unit in POWER_TO_KW:
        return raw_sum * POWER_TO_KW[unit] * step_hours
    if unit in ENERGY_TO_KWH:
        return raw_sum * ENERGY_TO_KWH[unit]
    return None


def _scale_to_kw(
    value: float, unit: str, step_hours: float, power_scale: dict[str, float], energy_scale: dict[str, float]
) -> float | None:
    if unit in power_scale:
        return value * power_scale[unit]
    if unit in energy_scale and step_hours > 0:
        return value * energy_scale[unit] / step_hours
    return None


def _to_kw(value: float, unit: str, step_hours: float) -> float | None:
    return _scale_to_kw(value, unit, step_hours, POWER_TO_KW, ENERGY_TO_KWH)


def _to_kva(value: float, unit: str, step_hours: float) -> float | None:
    return _scale_to_kw(value, unit, step_hours, _APPARENT_POWER_SCALE, _APPARENT_ENERGY_SCALE)


def _to_kwh_m2(raw_sum: float, unit: str, step_hours: float) -> float | None:
    info = IRRAD_UNIT_KIND.get(unit)
    return None if info is None else raw_sum * info[0] * (step_hours if info[1] else 1.0)


def _to_w_m2(value: float, unit: str, step_hours: float = 1.0) -> float | None:
    info = IRRAD_UNIT_KIND.get(unit)
    if info is None:
        return None
    scale, is_power = info
    if not is_power and step_hours <= 0:
        return None
    return value * (scale * 1000.0) / (1.0 if is_power else step_hours)


def _variant_context(store, project: str | None, variant: str | None) -> tuple[dict | None, dict | None]:
    if not project and not variant:
        return None, None
    if bool(project) != bool(variant):
        raise ValueError("Provide both project and variant for .VC0 root-cause attribution, or omit both")
    if store is None:
        raise ValueError("VariantStore is required for .VC0 root-cause attribution")
    vc_info = store.inspect_parameters(project, variant)
    load_ctx = None
    if hasattr(store, "_read") and hasattr(store, "_path"):
        try:
            with store.lock:
                data = store._read(store._path(project, variant))
            lines = data.decode("utf-8-sig", errors="replace").splitlines(keepends=True)
            has_pvload = any(line.strip() == "PVObject_UserNeeds=pvLoad" for line in lines)
            raw_flags = None
            load_flag_enabled = None
            try:
                _, raw_flags = root_block(lines).one("Flags")
                if _HEX_FLAG.fullmatch(raw_flags):
                    load_flag_enabled = bool(int(raw_flags[1:], 16) & _LOAD_FLAG_BIT)
            except (ValueError, KeyError):
                pass
            load_ctx = {"has_pvload": has_pvload, "root_flags": raw_flags, "load_flag_enabled": load_flag_enabled, "vc_lines": lines}
        except OSError:
            load_ctx = None
    return vc_info, load_ctx


def _parse_monthly_tan_phi(raw) -> list[float] | None:
    if isinstance(raw, list) and len(raw) == 12:
        items = raw
    elif isinstance(raw, str):
        items = [part.strip() for part in raw.removesuffix(",").split(",") if part.strip()]
        if len(items) != 12:
            return None
    else:
        return None
    vals: list[float] = []
    for item in items:
        if isinstance(item, bool):
            return None
        try:
            v = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v):
            return None
        vals.append(v)
    return vals


def _pf_from_dict(pf: dict | None) -> tuple[float | None, list[float] | None]:
    """Extract (scalar tan_phi, monthly tan_phi list) from a normalized power_factor dict."""
    if not isinstance(pf, dict):
        return None, None
    mode = pf.get("mode")
    if mode == "constant":
        raw_tp = pf.get("tan_phi")
        if isinstance(raw_tp, (int, float)) and math.isfinite(raw_tp):
            return float(raw_tp), None
    elif mode == "monthly":
        return None, _parse_monthly_tan_phi(pf.get("monthly_tan_phi"))
    return None, None


def _extract_grid_limit_context(
    vc_info: dict | None,
    *,
    peak_egrid_kw: float | None,
    peak_eap_kva: float | None,
    peak_egrid_kw_by_month: dict[int, float] | None = None,
) -> dict | None:
    """Resolve active dispatch cap for kW or kVA (apparent) PLimGrid variants."""
    if not vc_info:
        return None
    limit = None
    quantity = None
    tan_phi = None
    monthly_tan_phi: list[float] | None = None

    pc = vc_info.get("power_controls")
    if isinstance(pc, dict):
        gl = pc.get("grid_limit")
        if isinstance(gl, dict) and gl.get("mode") == "constant" and isinstance(gl.get("limit"), (int, float)):
            limit = float(gl["limit"])
            quantity = gl.get("quantity") or "active"
        tan_phi, monthly_tan_phi = _pf_from_dict(pc.get("power_factor"))

    sys_params = vc_info.get("system_parameters") or {}
    raw_flags = sys_params.get("Flags")
    sys_flags = int(raw_flags[1:], 16) if isinstance(raw_flags, str) and _HEX_FLAG.fullmatch(raw_flags) else 0

    if limit is None and (sys_flags & _GRID_LIMIT_ENABLED_BIT) and sys_params.get("PLimGrid") is not None:
        try:
            parsed_lim = float(sys_params["PLimGrid"])
        except (TypeError, ValueError):
            parsed_lim = None
        if parsed_lim is not None and math.isfinite(parsed_lim) and parsed_lim > 0:
            limit = parsed_lim
            quantity = "apparent" if (sys_flags & _GRID_LIMIT_APPARENT_BIT) else "active"

    if tan_phi is None and monthly_tan_phi is None:
        tan_phi, monthly_tan_phi = _pf_from_dict(vc_info.get("power_factor"))
    if tan_phi is None and monthly_tan_phi is None:
        if (sys_flags & 0x00300000) == 0x00300000 and sys_params.get("TanPhiM") is not None:
            monthly_tan_phi = _parse_monthly_tan_phi(sys_params.get("TanPhiM"))
        elif sys_params.get("TanPhi") is not None:
            try:
                parsed_tp = float(sys_params["TanPhi"])
                if math.isfinite(parsed_tp):
                    tan_phi = parsed_tp
            except (TypeError, ValueError):
                pass

    if limit is None or not math.isfinite(limit) or limit <= 0:
        return None

    base = {
        "enabled": True,
        "quantity": quantity,
        "configured_limit": round(limit, 4),
        "configured_unit": "kVA" if quantity == "apparent" else "kW",
        "peak_e_grid_kw": round(peak_egrid_kw, 4) if peak_egrid_kw is not None else None,
        "peak_eap_grid_kva": round(peak_eap_kva, 4) if peak_eap_kva is not None else None,
        "apparent_exceeds_configured_is_expected": quantity == "apparent",
    }
    if monthly_tan_phi is not None:
        monthly_cos = [1.0 / math.sqrt(1.0 + tp * tp) for tp in monthly_tan_phi]
        monthly_caps = [(limit * cp if quantity == "apparent" else limit) for cp in monthly_cos]
        uniform = all(math.isclose(tp, monthly_tan_phi[0], rel_tol=1e-9, abs_tol=1e-9) for tp in monthly_tan_phi)
        scalar_cap = round(monthly_caps[0], 4) if uniform else None
        if peak_egrid_kw_by_month:
            binding = any(
                peak_m >= monthly_caps[m - 1] * 0.995
                for m, peak_m in peak_egrid_kw_by_month.items()
                if 1 <= m <= 12 and monthly_caps[m - 1] > 0
            )
        else:
            binding = bool(peak_egrid_kw is not None and scalar_cap is not None and scalar_cap > 0
                           and peak_egrid_kw >= scalar_cap * 0.995)
        return {
            **base,
            "power_factor_mode": "monthly",
            "tan_phi": round(monthly_tan_phi[0], 6) if uniform else None,
            "cos_phi": round(monthly_cos[0], 6) if uniform else None,
            "active_dispatch_cap_kw": scalar_cap,
            "monthly_tan_phi": [round(tp, 6) for tp in monthly_tan_phi],
            "monthly_cos_phi": [round(cp, 6) for cp in monthly_cos],
            "monthly_active_dispatch_cap_kw": [round(cap, 4) for cap in monthly_caps],
            "active_cap_binding": binding,
        }

    eff_tp = tan_phi if tan_phi is not None else 0.0
    cos_phi = 1.0 / math.sqrt(1.0 + eff_tp * eff_tp)
    active_cap_kw = limit * cos_phi if quantity == "apparent" else limit
    return {
        **base,
        "tan_phi": round(eff_tp, 6),
        "cos_phi": round(cos_phi, 6),
        "active_dispatch_cap_kw": round(active_cap_kw, 4),
        "active_cap_binding": bool(peak_egrid_kw is not None and active_cap_kw > 0 and peak_egrid_kw >= active_cap_kw * 0.995),
    }


def _finite_float(val) -> float | None:
    return float(val) if isinstance(val, (int, float)) and math.isfinite(val) else None

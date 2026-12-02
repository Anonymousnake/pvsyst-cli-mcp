"""Catalog-driven automated PV module and inverter selection engine.

Implements hard electrical gates (cold-temperature Voc with safety margin,
hot-temperature Vmp window, bifacial-adjusted MPPT operating/short-circuit
current limits, DC/AC ratio, AC grid voltage/phases, multi-orientation MPPT
fit), scenario-aware multi-dimensional Top-K ranking, structured gap
specifications when no catalog inverter qualifies, and explicit opt-in-only
workspace Generic fallback with prominent red warnings.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.catalog.store import CatalogStore

_TEMP_COL_CANDIDATES = (
    "t_amb", "tamb", "temp", "temperature", "temperature_2m", "t2m", "ambient_temp", "ta",
)
_DEFAULT_COLD_MARGIN_C = 4.0
_DEFAULT_BIFACIAL_GAIN_COEFF = 0.15
_DEFAULT_REF_ALBEDO = 0.20
_DEFAULT_BIFACIALITY_FALLBACK = 0.75
_DEFAULT_BETA_VOC_PCT = -0.27
_DEFAULT_BETA_VMP_PCT = -0.34
_DEFAULT_ALPHA_ISC_PCT = 0.045


def _finite_float(val: Any, label: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite, got {val!r}")
    if minimum is not None and out < minimum:
        raise ValueError(f"{label} must be >= {minimum}, got {out}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{label} must be <= {maximum}, got {out}")
    return out


def _as_optional_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def extract_meteo_min_temperature_c(csv_path: str | Path) -> dict[str, Any]:
    """Extract hourly ambient temperature min/max from a weather or PVsyst result CSV."""
    path = Path(csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"Weather/meteo CSV not found: {path}")

    raw_lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    if not raw_lines:
        raise ValueError(f"Weather/meteo CSV is empty: {path}")

    header_idx: int | None = None
    delimiter = ","
    col_idx: int | None = None
    col_name = ""

    for idx, line in enumerate(raw_lines[:60]):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        delim = ";" if stripped.count(";") > stripped.count(",") else ","
        parts = [p.strip() for p in stripped.split(delim)]
        if len(parts) < 2:
            continue
        for ci, raw_col in enumerate(parts):
            norm = raw_col.strip().strip('"').strip("'").lower().replace(" ", "_")
            base = norm.split("[", 1)[0].split("(", 1)[0].strip("_")
            if base in _TEMP_COL_CANDIDATES:
                header_idx = idx
                delimiter = delim
                col_idx = ci
                col_name = raw_col.strip().strip('"').strip("'")
                break
        if header_idx is not None:
            break

    if header_idx is None or col_idx is None:
        raise ValueError(
            f"Could not locate an ambient temperature column ({', '.join(_TEMP_COL_CANDIDATES)}) in {path.name}"
        )

    temps: list[float] = []
    reader = csv.reader(raw_lines[header_idx + 1:], delimiter=delimiter)
    for row in reader:
        if len(row) <= col_idx:
            continue
        cell = row[col_idx].strip().strip('"').strip("'")
        if not cell:
            continue
        try:
            val = float(cell)
        except ValueError:
            continue
        if math.isfinite(val) and -70.0 <= val <= 65.0:
            temps.append(val)

    if len(temps) < 24:
        raise ValueError(
            f"Weather/meteo CSV {path.name} yielded only {len(temps)} valid temperature samples (need >= 24)"
        )

    return {
        "min_ambient_c": round(min(temps), 2),
        "max_ambient_c": round(max(temps), 2),
        "sample_count": len(temps),
        "column": col_name,
        "source_file": path.name,
    }


def resolve_design_temperatures(
    *,
    meteo_csv: str | Path | None = None,
    min_ambient_c: float | None = None,
    cold_safety_margin_c: float = _DEFAULT_COLD_MARGIN_C,
    min_operating_c: float | None = None,
    max_operating_c: float = 65.0,
) -> dict[str, Any]:
    """Resolve extreme cold design temperature; block & ask if neither meteo nor explicit value is given."""
    margin = _finite_float(cold_safety_margin_c, "cold_safety_margin_c", minimum=0.0, maximum=15.0)
    max_op = _finite_float(max_operating_c, "max_operating_c", minimum=25.0, maximum=95.0)

    if meteo_csv is not None:
        meteo_stats = extract_meteo_min_temperature_c(meteo_csv)
        design_min = round(meteo_stats["min_ambient_c"] - margin, 2)
        op_min = (
            _finite_float(min_operating_c, "min_operating_c", minimum=-60.0, maximum=45.0)
            if min_operating_c is not None
            else round(max(design_min + 5.0, meteo_stats["min_ambient_c"]), 2)
        )
        return {
            "ready": True,
            "source": "meteo_csv_with_safety_margin",
            "meteo_min_ambient_c": meteo_stats["min_ambient_c"],
            "cold_safety_margin_c": margin,
            "design_min_ambient_c": design_min,
            "min_operating_c": op_min,
            "max_operating_c": max_op,
            "meteo_stats": meteo_stats,
        }

    if min_ambient_c is not None:
        explicit_min = _finite_float(min_ambient_c, "min_ambient_c", minimum=-65.0, maximum=40.0)
        op_min = (
            _finite_float(min_operating_c, "min_operating_c", minimum=-60.0, maximum=45.0)
            if min_operating_c is not None
            else round(explicit_min + 5.0, 2)
        )
        return {
            "ready": True,
            "source": "explicit_min_ambient_c",
            "meteo_min_ambient_c": None,
            "cold_safety_margin_c": 0.0,
            "design_min_ambient_c": explicit_min,
            "min_operating_c": op_min,
            "max_operating_c": max_op,
            "meteo_stats": None,
        }

    return {
        "ready": False,
        "status": "needs_input",
        "missing_inputs": ["min_ambient_c_or_meteo_csv"],
        "questions": [
            {
                "field": "min_ambient_c",
                "question_zh": "请提供项目气象 8760 CSV（自动提取逐时最低温并叠加 3~5°C 安全裕度）或显式指定极端最低环境温度（°C），不能静默猜默认低温。",
                "question_en": "Provide the project 8760 weather CSV (to derive hourly min ambient temp minus 3-5 C safety margin) or an explicit extreme minimum ambient temperature (degC).",
            }
        ],
    }


def compute_bifacial_current_factor(
    pan_specs: dict[str, Any],
    *,
    bifacial_current_gain_override: float | None = None,
    albedo: float | None = None,
) -> dict[str, Any]:
    """Compute STC current multiplier for inverter MPPT Idc_max / Isc_max checks."""
    if bifacial_current_gain_override is not None:
        factor = _finite_float(
            bifacial_current_gain_override,
            "bifacial_current_gain_override",
            minimum=1.0,
            maximum=1.50,
        )
        return {
            "is_bifacial": factor > 1.0 or bool(pan_specs.get("bifacial")),
            "bifaciality_factor": _as_optional_float(pan_specs.get("bifaciality_factor")),
            "current_factor": round(factor, 4),
            "source": "explicit_override",
            "assumption": None,
        }

    bf = _as_optional_float(pan_specs.get("bifaciality_factor"))
    is_bi = bool(pan_specs.get("bifacial") or pan_specs.get("is_bifacial") or (bf is not None and bf > 0))
    if not is_bi:
        return {
            "is_bifacial": False,
            "bifaciality_factor": 0.0,
            "current_factor": 1.0,
            "source": "monofacial",
            "assumption": None,
        }

    assumption: str | None = None
    if bf is None or bf <= 0:
        bf = _DEFAULT_BIFACIALITY_FALLBACK
        assumption = (
            f"Bifacial module lacks explicit bifaciality_factor; conservatively assumed BF={bf:.2f} "
            "for MPPT current derating."
        )

    if albedo is not None:
        alb = _finite_float(albedo, "albedo", minimum=0.05, maximum=0.85)
        rear_gain = min(0.35, _DEFAULT_BIFACIAL_GAIN_COEFF * (alb / _DEFAULT_REF_ALBEDO))
        factor = 1.0 + rear_gain * bf
        source = f"albedo_scaled(albedo={alb:.2f},BF={bf:.2f})"
    else:
        factor = 1.0 + _DEFAULT_BIFACIAL_GAIN_COEFF * bf
        source = f"default_bifacial_1_plus_0.15_BF(BF={bf:.2f})"

    return {
        "is_bifacial": True,
        "bifaciality_factor": round(bf, 4),
        "current_factor": round(factor, 4),
        "source": source,
        "assumption": assumption,
    }


def _extract_pan_temp_coeffs(
    pan_record: dict[str, Any],
    *,
    beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None,
) -> tuple[float, float, float, list[str]]:
    entry = pan_record.get("entry") or pan_record
    specs = entry.get("specs") or {}
    prov = pan_record.get("provenance") or {}
    norm = prov.get("normalized_values") or {}
    assumptions: list[str] = []

    voc_v = _as_optional_float(specs.get("voc_v") or norm.get("voc_v"))
    isc_a = _as_optional_float(specs.get("isc_a") or norm.get("isc_a"))

    if beta_voc_pct_per_c is not None:
        b_voc = _finite_float(beta_voc_pct_per_c, "beta_voc_pct_per_c", minimum=-1.5, maximum=-0.01)
    else:
        mu_voc_mv = _as_optional_float(norm.get("mu_voc_mv_per_c") or specs.get("mu_voc_mv_per_c"))
        if mu_voc_mv is not None and voc_v and voc_v > 0:
            b_voc = (mu_voc_mv / 1000.0) / voc_v * 100.0
        else:
            b_voc = _DEFAULT_BETA_VOC_PCT
            assumptions.append(f"PAN beta_voc not found in catalog provenance; assumed {b_voc:.3f} %/degC.")

    if alpha_isc_pct_per_c is not None:
        a_isc = _finite_float(alpha_isc_pct_per_c, "alpha_isc_pct_per_c", minimum=-0.2, maximum=0.5)
    else:
        mu_isc_ma = _as_optional_float(norm.get("mu_isc_ma_per_c") or specs.get("mu_isc_ma_per_c"))
        if mu_isc_ma is not None and isc_a and isc_a > 0:
            a_isc = (mu_isc_ma / 1000.0) / isc_a * 100.0
        else:
            a_isc = _DEFAULT_ALPHA_ISC_PCT
            assumptions.append(f"PAN alpha_isc not found in catalog provenance; assumed {a_isc:.3f} %/degC.")

    if beta_vmp_pct_per_c is not None:
        b_vmp = _finite_float(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.5, maximum=-0.01)
    else:
        mu_pmp = _as_optional_float(norm.get("mu_pmp_pct_per_c") or specs.get("mu_pmp_pct_per_c"))
        if mu_pmp is not None:
            b_vmp = mu_pmp - a_isc
            if b_vmp >= -0.05:
                b_vmp = min(mu_pmp, b_voc * 1.15)
        else:
            b_vmp = min(_DEFAULT_BETA_VMP_PCT, b_voc * 1.15)
            assumptions.append(f"PAN beta_vmp derived conservatively as {b_vmp:.3f} %/degC.")

    return round(b_voc, 4), round(b_vmp, 4), round(a_isc, 4), assumptions


def _resolve_ond_vnom_eff(ond_specs: dict[str, Any], norm_vals: dict[str, Any]) -> float:
    for key in ("vnom_dc_v", "v_nom_eff_2"):
        v = _as_optional_float(norm_vals.get(key) or ond_specs.get(key))
        if v is not None and v > 0:
            return v
    vmin = _as_optional_float(ond_specs.get("vmpp_min_v")) or 200.0
    vmax = _as_optional_float(ond_specs.get("vmpp_max_v")) or 800.0
    return 0.5 * (vmin + vmax)


def _evaluate_ond_candidate(
    *,
    pan_specs: dict[str, Any],
    pan_temps: tuple[float, float, float],
    ond_id: str,
    ond_entry: dict[str, Any],
    ond_norm: dict[str, Any],
    temp_plan: dict[str, Any],
    bifacial_info: dict[str, Any],
    target_dc_kw: float,
    voltage_standard: str,
    min_dc_ac_ratio: float,
    max_dc_ac_ratio: float,
    capacity_tolerance_pct: float,
    ac_voltage_v: float | None,
    phases: int | None,
    orientation_count: int,
    scenario: str,
    require_explicit_isc_limit: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Run zero-compromise hard gates and compute scenario-aware score for one OND."""
    specs = ond_entry.get("specs") or {}
    rejections: list[dict[str, Any]] = []

    def reject(code: str, message: str, observed: Any = None, limit: Any = None) -> None:
        rejections.append({"code": code, "message": message, "observed": observed, "limit": limit})

    pnom_ac_kw = _as_optional_float(specs.get("pnom_ac_kw"))
    vmpp_min = _as_optional_float(specs.get("vmpp_min_v"))
    vmpp_max = _as_optional_float(specs.get("vmpp_max_v"))
    vabs_max = _as_optional_float(specs.get("vabs_max_v"))
    nb_mppt = int(specs["nb_mppt"]) if specs.get("nb_mppt") is not None else None
    nb_inputs = int(specs["nb_inputs"]) if specs.get("nb_inputs") is not None else None
    idc_max_a = _as_optional_float(specs.get("idc_max_a"))
    idc_per_mppt = _as_optional_float(specs.get("idc_max_per_mppt_a"))
    if idc_per_mppt is None and idc_max_a is not None and nb_mppt and nb_mppt > 0:
        idc_per_mppt = idc_max_a / nb_mppt
    isc_per_mppt = _as_optional_float(specs.get("isc_max_per_mppt_a"))
    ond_v_ac = _as_optional_float(specs.get("vout_ac_v"))
    ond_phases = int(specs["phases"]) if specs.get("phases") is not None else None

    for req_k, req_v in (
        ("pnom_ac_kw", pnom_ac_kw), ("vmpp_min_v", vmpp_min), ("vmpp_max_v", vmpp_max),
        ("vabs_max_v", vabs_max), ("nb_mppt", nb_mppt), ("nb_inputs", nb_inputs),
        ("idc_max_per_mppt_a", idc_per_mppt),
    ):
        if req_v is None or req_v <= 0:
            reject("INCOMPLETE_OND_SPECS", f"Missing required positive spec {req_k}", observed=req_v)

    if ac_voltage_v is not None:
        tol_v = max(15.0, 0.05 * ac_voltage_v)
        if ond_v_ac is None or abs(ond_v_ac - ac_voltage_v) > tol_v:
            reject(
                "AC_VOLTAGE_MISMATCH",
                f"Inverter AC voltage {ond_v_ac} V does not match required {ac_voltage_v} V (±{tol_v:.1f} V)",
                observed=ond_v_ac,
                limit=ac_voltage_v,
            )

    if phases is not None and ond_phases != phases:
        reject(
            "PHASE_MISMATCH",
            f"Inverter phases={ond_phases} does not match required phases={phases}",
            observed=ond_phases,
            limit=phases,
        )

    if nb_mppt is not None and nb_mppt < orientation_count:
        reject(
            "INSUFFICIENT_MPPT_FOR_ORIENTATIONS",
            f"Inverter has {nb_mppt} MPPT(s), fewer than required {orientation_count} independent orientation(s)",
            observed=nb_mppt,
            limit=orientation_count,
        )

    if rejections:
        return None, rejections

    assert pnom_ac_kw is not None and vmpp_min is not None and vmpp_max is not None
    assert vabs_max is not None and nb_mppt is not None and nb_inputs is not None and idc_per_mppt is not None

    b_voc, b_vmp, a_isc = pan_temps
    pnom_w = float(pan_specs["pnom_w"])
    voc_v = float(pan_specs["voc_v"])
    vmp_v = float(pan_specs["vmp_v"])
    imp_a = float(pan_specs["imp_a"])
    isc_a = float(pan_specs["isc_a"])

    vmax_std = _as_optional_float(
        pan_specs.get("vmax_ul_v") if voltage_standard == "UL" else pan_specs.get("vmax_iec_v")
    )
    if vmax_std is None or vmax_std <= 0:
        reject(
            "MISSING_MODULE_VMAX",
            f"PAN module lacks {voltage_standard} maximum system voltage rating",
            observed=vmax_std,
            limit=voltage_standard,
        )
        return None, rejections

    v_sys_max = min(vabs_max, vmax_std)
    t_min_design = float(temp_plan["design_min_ambient_c"])
    t_op_min = float(temp_plan["min_operating_c"])
    t_op_max = float(temp_plan["max_operating_c"])

    voc_cold = voc_v * (1.0 + (b_voc / 100.0) * (t_min_design - 25.0))
    vmp_cold = vmp_v * (1.0 + (b_vmp / 100.0) * (t_op_min - 25.0))
    vmp_hot = vmp_v * (1.0 + (b_vmp / 100.0) * (t_op_max - 25.0))

    n_series_max_voc = int(math.floor(v_sys_max / voc_cold)) if voc_cold > 0 else 0
    n_series_max_vmp = int(math.floor(vmpp_max / vmp_cold)) if vmp_cold > 0 else 0
    n_series_max = min(n_series_max_voc, n_series_max_vmp)
    n_series_min = int(math.ceil(vmpp_min / vmp_hot)) if vmp_hot > 0 else 9999

    if n_series_max < 1 or n_series_min > n_series_max:
        reject(
            "VOLTAGE_WINDOW_INCOMPATIBLE",
            (
                f"No feasible string length: min={n_series_min} (hot Vmp {vmp_hot:.1f}V >= {vmpp_min:.0f}V) "
                f"> max={n_series_max} (cold Voc {voc_cold:.1f}V <= {v_sys_max:.0f}V, MPPT max {vmpp_max:.0f}V)"
            ),
            observed={"n_series_min": n_series_min, "n_series_max": n_series_max},
            limit={"vmpp_min_v": vmpp_min, "vmpp_max_v": vmpp_max, "v_sys_max_v": v_sys_max},
        )
        return None, rejections

    bi_factor = float(bifacial_info["current_factor"])
    imp_eff = imp_a * bi_factor
    isc_temp_factor = 1.0 + max(0.0, a_isc / 100.0) * max(0.0, t_op_max - 25.0)
    isc_eff = isc_a * bi_factor * isc_temp_factor
    isc_assumed = False
    if isc_per_mppt is None or isc_per_mppt <= 0:
        if require_explicit_isc_limit:
            reject(
                "MISSING_OND_ISC_LIMIT",
                "Inverter omits datasheet isc_max_per_mppt_a; cannot pass strict verified_only current check",
                observed=isc_per_mppt,
                limit=round(isc_eff, 2),
            )
            return None, rejections
        isc_per_mppt = round(1.25 * idc_per_mppt, 2)
        isc_assumed = True

    max_str_mppt_imp = int(math.floor(idc_per_mppt / imp_eff))
    max_str_mppt_isc = int(math.floor(isc_per_mppt / isc_eff))
    if max_str_mppt_imp < 1:
        reject(
            "MPPT_IDC_EXCEEDED",
            (
                f"Effective string Imp={imp_eff:.2f} A (STC {imp_a:.2f} A * {bi_factor:.3f}) "
                f"exceeds per-MPPT Idc_max={idc_per_mppt:.2f} A"
            ),
            observed=round(imp_eff, 2),
            limit=round(idc_per_mppt, 2),
        )
    if max_str_mppt_isc < 1:
        reject(
            "MPPT_ISC_EXCEEDED",
            (
                f"Effective string Isc={isc_eff:.2f} A (STC {isc_a:.2f} A * {bi_factor:.3f}) "
                f"exceeds per-MPPT Isc_max={isc_per_mppt:.2f} A"
            ),
            observed=round(isc_eff, 2),
            limit=round(isc_per_mppt, 2),
        )
    if rejections:
        return None, rejections

    max_str_per_mppt = min(max_str_mppt_imp, max_str_mppt_isc)
    max_str_total_curr = int(math.floor(idc_max_a / imp_eff)) if idc_max_a and idc_max_a > 0 else nb_inputs
    max_strings_per_inv = min(nb_inputs, nb_mppt * max_str_per_mppt, max_str_total_curr)
    if max_strings_per_inv < max(1, orientation_count):
        reject(
            "INVERTER_STRING_CAPACITY_INSUFFICIENT",
            f"Max feasible strings per inverter ({max_strings_per_inv}) < required {max(1, orientation_count)}",
            observed=max_strings_per_inv,
            limit=max(1, orientation_count),
        )
        return None, rejections

    # Candidate inverter count search within target DC/AC band
    min_ac_needed = target_dc_kw * (1.0 - capacity_tolerance_pct / 100.0) / max_dc_ac_ratio
    max_ac_needed = target_dc_kw * (1.0 + capacity_tolerance_pct / 100.0) / min_dc_ac_ratio
    n_inv_min = max(1, int(math.floor(min_ac_needed / pnom_ac_kw)))
    n_inv_max = max(n_inv_min, int(math.ceil(max_ac_needed / pnom_ac_kw)))
    if n_inv_max - n_inv_min > 80:
        center = max(1, int(round((target_dc_kw / ((min_dc_ac_ratio + max_dc_ac_ratio) * 0.5)) / pnom_ac_kw)))
        n_inv_min = max(1, center - 20)
        n_inv_max = center + 20

    vnom_eff = _resolve_ond_vnom_eff(specs, ond_norm)
    target_dc_ac = 1.15 if scenario in ("utility", "ground") else 1.10
    target_dc_ac = max(min_dc_ac_ratio, min(max_dc_ac_ratio, target_dc_ac))

    best_cfg: dict[str, Any] | None = None
    best_cfg_cost = float("inf")
    for n_inv in range(n_inv_min, n_inv_max + 1):
        ac_total_kw = n_inv * pnom_ac_kw
        if ac_total_kw <= 0:
            continue
        for n_ser in range(n_series_min, n_series_max + 1):
            str_kw = (n_ser * pnom_w) / 1000.0
            ideal_str_per_inv = (target_dc_kw / n_inv) / str_kw
            lo_str = max(1, int(math.floor(ideal_str_per_inv)) - 2)
            hi_str = min(max_strings_per_inv, int(math.ceil(ideal_str_per_inv)) + 2)
            for n_str in range(lo_str, hi_str + 1):
                if n_inv * n_str < orientation_count:
                    continue
                dc_total_kw = n_inv * n_str * str_kw
                cap_err_pct = abs(dc_total_kw - target_dc_kw) / target_dc_kw * 100.0
                if cap_err_pct > capacity_tolerance_pct + 1e-9:
                    continue
                dc_ac = dc_total_kw / ac_total_kw
                if dc_ac < min_dc_ac_ratio - 1e-9 or dc_ac > max_dc_ac_ratio + 1e-9:
                    continue
                vmp_stc_str = n_ser * vmp_v
                v_err = abs(vmp_stc_str - vnom_eff) / max(1.0, vnom_eff)
                ratio_err = abs(dc_ac - target_dc_ac) / max(0.1, target_dc_ac)
                cap_err = cap_err_pct / max(1.0, capacity_tolerance_pct)
                # Prefer clean string distribution across MPPTs
                asym_pen = 0.05 if (n_str % nb_mppt != 0 and n_str > nb_mppt) else 0.0
                cost = 0.45 * v_err + 0.30 * cap_err + 0.20 * ratio_err + asym_pen
                if cost < best_cfg_cost:
                    best_cfg_cost = cost
                    best_cfg = {
                        "n_inverters": n_inv,
                        "n_series": n_ser,
                        "n_strings_per_inverter": n_str,
                        "total_strings": n_inv * n_str,
                        "total_modules": n_inv * n_str * n_ser,
                        "actual_dc_kw": round(dc_total_kw, 3),
                        "actual_ac_kw": round(ac_total_kw, 3),
                        "dc_ac_ratio": round(dc_ac, 4),
                        "capacity_error_pct": round(cap_err_pct, 2),
                        "string_voc_cold_v": round(n_ser * voc_cold, 2),
                        "string_vmp_stc_v": round(vmp_stc_str, 2),
                        "string_vmp_hot_v": round(n_ser * vmp_hot, 2),
                        "string_vmp_cold_v": round(n_ser * vmp_cold, 2),
                        "vnom_eff_v": round(vnom_eff, 1),
                        "effective_imp_a": round(imp_eff, 2),
                        "effective_isc_a": round(isc_eff, 2),
                        "max_strings_per_mppt": max_str_per_mppt,
                        "used_strings_per_mppt_max": int(math.ceil(n_str / nb_mppt)),
                    }

    if best_cfg is None:
        reject(
            "DC_AC_OR_CAPACITY_OUT_OF_RANGE",
            (
                f"No integer (n_inverters, n_series, n_strings) meets target {target_dc_kw:.1f} kWp "
                f"(±{capacity_tolerance_pct:.1f}%) and DC/AC [{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}] "
                f"for {pnom_ac_kw:.1f} kW inverter"
            ),
            observed={"pnom_ac_kw": pnom_ac_kw, "n_series_range": [n_series_min, n_series_max], "max_strings_per_inv": max_strings_per_inv},
            limit={"target_dc_kw": target_dc_kw, "dc_ac_range": [min_dc_ac_ratio, max_dc_ac_ratio]},
        )
        return None, rejections

    # Multi-dimensional scoring (0..100)
    v_dev = abs(best_cfg["string_vmp_stc_v"] - vnom_eff) / max(1.0, (vmpp_max - vmpp_min) * 0.5)
    voltage_score = max(0.0, min(100.0, 100.0 * (1.0 - 0.65 * v_dev)))

    eff_euro = _as_optional_float(specs.get("effic_euro_pct"))
    eff_max = _as_optional_float(specs.get("effic_max_pct"))
    eff_ref = eff_euro if eff_euro is not None else (eff_max if eff_max is not None else 97.5)
    efficiency_score = max(0.0, min(100.0, ((eff_ref - 94.0) / 5.0) * 100.0))

    mppt_headroom = min(1.0, (nb_mppt - orientation_count) / max(1.0, float(orientation_count + 2)))
    sym_bonus = 15.0 if (best_cfg["n_strings_per_inverter"] % nb_mppt == 0 or best_cfg["n_strings_per_inverter"] <= nb_mppt) else 0.0
    mppt_score = max(0.0, min(100.0, 65.0 + 20.0 * mppt_headroom + sym_bonus))

    n_inv = best_cfg["n_inverters"]
    if target_dc_kw <= 30.0:
        ideal_inv_max = 3
    elif target_dc_kw <= 500.0:
        ideal_inv_max = 12
    else:
        ideal_inv_max = 40
    if n_inv <= ideal_inv_max:
        gran_score = max(60.0, 100.0 - 1.5 * best_cfg["capacity_error_pct"] - 1.5 * max(0, n_inv - 4))
    else:
        gran_score = max(20.0, 75.0 - 2.0 * (n_inv - ideal_inv_max))

    trust_tier = str(ond_entry.get("trust_tier") or "datasheet_verified")
    native_verified = bool(ond_entry.get("native_verified"))
    trust_score = (90.0 if trust_tier == "datasheet_verified" else 72.0) + (10.0 if native_verified else 0.0)

    total_score = round(
        0.25 * voltage_score
        + 0.25 * efficiency_score
        + 0.20 * mppt_score
        + 0.15 * gran_score
        + 0.15 * trust_score,
        2,
    )

    assumptions: list[str] = []
    if isc_assumed:
        assumptions.append(
            f"OND {ond_id} omitted isc_max_per_mppt_a; checked against 1.25 * idc_max_per_mppt_a ({isc_per_mppt:.1f} A)."
        )
    for af in ond_entry.get("assumption_fields") or ():
        assumptions.append(f"OND {ond_id} carries Tier-3 catalog assumption on field '{af}'.")

    return {
        "component_id": ond_id,
        "manufacturer": ond_entry.get("manufacturer", ""),
        "model": ond_entry.get("model", ""),
        "native_filename": ond_entry.get("native_filename", ""),
        "trust_tier": trust_tier,
        "native_verified": native_verified,
        "score": total_score,
        "score_breakdown": {
            "voltage_alignment": round(voltage_score, 1),
            "efficiency": round(efficiency_score, 1),
            "mppt_fit": round(mppt_score, 1),
            "granularity": round(gran_score, 1),
            "trust_tier": round(trust_score, 1),
        },
        "sizing": best_cfg,
        "electrical_limits": {
            "pnom_ac_kw": pnom_ac_kw,
            "vout_ac_v": ond_v_ac,
            "phases": ond_phases,
            "vmpp_min_v": vmpp_min,
            "vmpp_max_v": vmpp_max,
            "vabs_max_v": vabs_max,
            "nb_mppt": nb_mppt,
            "nb_inputs": nb_inputs,
            "idc_max_per_mppt_a": round(idc_per_mppt, 2),
            "isc_max_per_mppt_a": round(isc_per_mppt, 2),
            "effic_euro_pct": eff_euro,
            "effic_max_pct": eff_max,
        },
        "assumptions": assumptions,
    }, []


def _build_gap_specification(
    *,
    pan_specs: dict[str, Any],
    pan_temps: tuple[float, float, float],
    temp_plan: dict[str, Any],
    bifacial_info: dict[str, Any],
    target_dc_kw: float,
    voltage_standard: str,
    min_dc_ac_ratio: float,
    max_dc_ac_ratio: float,
    ac_voltage_v: float | None,
    phases: int | None,
    orientation_count: int,
    rejected_candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    b_voc, _b_vmp, _a_isc = pan_temps
    voc_v = float(pan_specs["voc_v"])
    imp_eff = float(pan_specs["imp_a"]) * float(bifacial_info["current_factor"])
    isc_eff = float(pan_specs["isc_a"]) * float(bifacial_info["current_factor"])
    voc_cold = voc_v * (1.0 + (b_voc / 100.0) * (float(temp_plan["design_min_ambient_c"]) - 25.0))
    vmax_std = _as_optional_float(
        pan_specs.get("vmax_ul_v") if voltage_standard == "UL" else pan_specs.get("vmax_iec_v")
    ) or 1500.0

    reason_counts: dict[str, int] = {}
    for item in rejected_candidates:
        for r in item.get("rejected_reasons") or ():
            code = str(r.get("code") or "UNKNOWN")
            reason_counts[code] = reason_counts.get(code, 0) + 1

    return {
        "required_min_idc_per_mppt_a": round(imp_eff * 1.05, 2),
        "required_min_isc_per_mppt_a": round(isc_eff * 1.05, 2),
        "module_voc_cold_v": round(voc_cold, 2),
        "recommended_vabs_max_v": 1500.0 if vmax_std >= 1500.0 and target_dc_kw >= 100.0 else 1100.0,
        "recommended_total_ac_kw_range": [
            round(target_dc_kw / max_dc_ac_ratio, 1),
            round(target_dc_kw / min_dc_ac_ratio, 1),
        ],
        "required_ac_voltage_v": ac_voltage_v,
        "required_phases": phases,
        "required_min_mppt": orientation_count,
        "evaluated_catalog_inverters": len(rejected_candidates),
        "rejection_reason_counts": reason_counts,
        "action_required": (
            "No catalog inverter passed hard electrical gates. Ingest a compliant inverter datasheet "
            "via pvsyst-catalog (meeting the voltage/current/power envelope above), or explicitly pass "
            "fallback_to_workspace_generic=True to evaluate unverified workspace Generic inverters."
        ),
    }


def _evaluate_workspace_generic_fallback(
    *, workspace_store: Any, pan_specs: dict[str, Any], pan_temps: tuple[float, float, float],
    temp_plan: dict[str, Any], bifacial_info: dict[str, Any], target_dc_kw: float,
    voltage_standard: str, min_dc_ac_ratio: float, max_dc_ac_ratio: float,
    capacity_tolerance_pct: float, ac_voltage_v: float | None, phases: int | None,
    orientation_count: int, scenario: str, top_k: int,
) -> list[dict[str, Any]]:
    from pvsyst_auto.components.store import ComponentStore
    comp_store = workspace_store.components if hasattr(workspace_store, "components") else workspace_store
    if not isinstance(comp_store, ComponentStore):
        return []
    listed = comp_store.list("OND", library="workspace", limit=200)
    passing: list[dict[str, Any]] = []
    for item in listed.get("items") or ():
        name = item.get("name") or item.get("file_name")
        if not name:
            continue
        try:
            raw = comp_store._read(comp_store._path("OND", name, "workspace"))
            _fmt, text = comp_store._text("OND", raw)
            if not text:
                continue
            raw_fields = comp_store._fields(text)
        except (ValueError, OSError, FileNotFoundError):
            continue
        def _f(key: str) -> str | None:
            vals = raw_fields.get(key)
            return vals[0] if vals else None
        nb_mppt = int(_as_optional_float(_f("NbMPPT")) or 1)
        nb_inputs = int(_as_optional_float(_f("NbInputs")) or nb_mppt)
        idc_max = _as_optional_float(_f("IDCMax"))
        vout_ac = _as_optional_float(_f("VOutConv"))
        ond_entry = {
            "manufacturer": str(_f("Manufacturer") or "Workspace"),
            "model": str(_f("Model") or name),
            "native_filename": name,
            "trust_tier": "unverified_workspace_fallback",
            "native_verified": False,
            "assumption_fields": ["workspace_generic_fallback"],
            "specs": {
                "pnom_ac_kw": _as_optional_float(_f("PNomConv")),
                "pmax_ac_kw": _as_optional_float(_f("PMaxOUT")),
                "vout_ac_v": vout_ac,
                "phases": 3 if (vout_ac or 400.0) >= 350.0 else 1,
                "vmpp_min_v": _as_optional_float(_f("VMppMin")),
                "vmpp_max_v": _as_optional_float(_f("VMPPMax")),
                "vabs_max_v": _as_optional_float(_f("VAbsMax")),
                "nb_mppt": nb_mppt, "nb_inputs": nb_inputs, "idc_max_a": idc_max,
                "idc_max_per_mppt_a": (idc_max / nb_mppt) if idc_max and nb_mppt > 0 else None,
                "effic_max_pct": _as_optional_float(_f("EfficMax")),
                "effic_euro_pct": _as_optional_float(_f("EfficEuro")),
            },
        }
        cand, _rej = _evaluate_ond_candidate(
            pan_specs=pan_specs, pan_temps=pan_temps, ond_id=f"workspace:{name}", ond_entry=ond_entry, ond_norm={},
            temp_plan=temp_plan, bifacial_info=bifacial_info, target_dc_kw=target_dc_kw,
            voltage_standard=voltage_standard, min_dc_ac_ratio=min_dc_ac_ratio, max_dc_ac_ratio=max_dc_ac_ratio,
            capacity_tolerance_pct=capacity_tolerance_pct, ac_voltage_v=ac_voltage_v, phases=phases,
            orientation_count=orientation_count, scenario=scenario,
        )
        if cand is not None:
            cand["is_generic_fallback"] = True
            passing.append(cand)
    passing.sort(key=lambda c: (-c["score"], c["component_id"]))
    return passing[:top_k]


def select_pv_inverter_from_catalog(
    catalog: CatalogStore, *, pan_component_id: str, target_dc_kw: float,
    meteo_csv: str | Path | None = None, min_ambient_c: float | None = None,
    cold_safety_margin_c: float = _DEFAULT_COLD_MARGIN_C, min_operating_c: float | None = None,
    max_operating_c: float = 65.0, voltage_standard: str = "IEC",
    min_dc_ac_ratio: float = 0.90, max_dc_ac_ratio: float = 1.35, capacity_tolerance_pct: float = 8.0,
    ac_voltage_v: float | None = None, phases: int | None = None, orientation_count: int = 1,
    bifacial_current_gain_override: float | None = None, albedo: float | None = None,
    beta_voc_pct_per_c: float | None = None, beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None, manufacturer: str | None = None,
    verified_only: bool = False, scenario: str = "ci", top_k: int = 3,
    fallback_to_workspace_generic: bool = False, workspace_store: Any | None = None,
) -> dict[str, Any]:
    """Select Top-K compliant catalog inverters for a catalog PV module under hard electrical gates."""
    target_kw = _finite_float(target_dc_kw, "target_dc_kw", minimum=0.5, maximum=5_000_000.0)
    min_ratio = _finite_float(min_dc_ac_ratio, "min_dc_ac_ratio", minimum=0.5, maximum=2.5)
    max_ratio = _finite_float(max_dc_ac_ratio, "max_dc_ac_ratio", minimum=min_ratio, maximum=2.5)
    tol_pct = _finite_float(capacity_tolerance_pct, "capacity_tolerance_pct", minimum=0.5, maximum=50.0)
    if voltage_standard not in ("IEC", "UL"):
        raise ValueError("voltage_standard must be 'IEC' or 'UL'")
    if ac_voltage_v is not None:
        ac_voltage_v = _finite_float(ac_voltage_v, "ac_voltage_v", minimum=50.0, maximum=100_000.0)
    if phases is not None and (type(phases) is not int or phases not in (1, 3)):
        raise ValueError("phases must be integer 1 or 3")
    if type(orientation_count) is not int or not 1 <= orientation_count <= 32:
        raise ValueError("orientation_count must be an integer in 1..32")
    if type(top_k) is not int or not 1 <= top_k <= 10:
        raise ValueError("top_k must be an integer in 1..10")
    if type(verified_only) is not bool or type(fallback_to_workspace_generic) is not bool:
        raise ValueError("verified_only and fallback_to_workspace_generic must be strict booleans")

    temp_plan = resolve_design_temperatures(
        meteo_csv=meteo_csv, min_ambient_c=min_ambient_c, cold_safety_margin_c=cold_safety_margin_c,
        min_operating_c=min_operating_c, max_operating_c=max_operating_c,
    )
    if not temp_plan.get("ready"):
        return {"status": "needs_input", "pan_component_id": pan_component_id, "missing_inputs": temp_plan["missing_inputs"], "questions": temp_plan["questions"], "top_candidates": [], "rejected_candidates": []}

    pan_rec = catalog.get(pan_component_id)
    pan_entry = pan_rec["entry"]
    if pan_entry.get("component_type") != "PAN":
        raise ValueError(f"Component {pan_component_id!r} is {pan_entry.get('component_type')}, expected PAN")
    pan_specs = pan_entry.get("specs") or {}

    b_voc, b_vmp, a_isc, pan_assumptions = _extract_pan_temp_coeffs(
        pan_rec, beta_voc_pct_per_c=beta_voc_pct_per_c, beta_vmp_pct_per_c=beta_vmp_pct_per_c,
        alpha_isc_pct_per_c=alpha_isc_pct_per_c,
    )
    for af in pan_entry.get("assumption_fields") or ():
        pan_assumptions.append(f"PAN {pan_component_id} carries Tier-3 catalog assumption on field '{af}'.")

    bi_info = compute_bifacial_current_factor(
        pan_specs, bifacial_current_gain_override=bifacial_current_gain_override, albedo=albedo,
    )
    if bi_info.get("assumption"):
        pan_assumptions.append(bi_info["assumption"])

    ond_entries = catalog.search(component_type="OND", manufacturer=manufacturer, verified_only=verified_only)
    passing: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for ond_item in ond_entries:
        ond_id = ond_item["component_id"]
        try:
            ond_norm = (catalog.get(ond_id).get("provenance") or {}).get("normalized_values") or {}
        except (FileNotFoundError, ValueError, OSError):
            ond_norm = {}
        cand, reasons = _evaluate_ond_candidate(
            pan_specs=pan_specs, pan_temps=(b_voc, b_vmp, a_isc), ond_id=ond_id, ond_entry=ond_item,
            ond_norm=ond_norm, temp_plan=temp_plan, bifacial_info=bi_info, target_dc_kw=target_kw,
            voltage_standard=voltage_standard, min_dc_ac_ratio=min_ratio, max_dc_ac_ratio=max_ratio,
            capacity_tolerance_pct=tol_pct, ac_voltage_v=ac_voltage_v, phases=phases,
            orientation_count=orientation_count, scenario=scenario, require_explicit_isc_limit=verified_only,
        )
        if cand is not None:
            cand["assumptions"] = list(dict.fromkeys([*pan_assumptions, *cand["assumptions"]]))
            passing.append(cand)
        else:
            rejected.append({
                "component_id": ond_id, "manufacturer": ond_item.get("manufacturer", ""),
                "model": ond_item.get("model", ""), "trust_tier": ond_item.get("trust_tier", ""),
                "rejected_reasons": reasons,
            })

    passing.sort(key=lambda c: (-c["score"], c["component_id"]))
    top_candidates = passing[:top_k]
    for rank, cand in enumerate(top_candidates, start=1):
        cand["rank"] = rank

    base_meta = {
        "pan": {
            "component_id": pan_component_id, "manufacturer": pan_entry.get("manufacturer", ""),
            "model": pan_entry.get("model", ""), "native_filename": pan_entry.get("native_filename", ""),
            "trust_tier": pan_entry.get("trust_tier", ""), "pnom_w": pan_specs.get("pnom_w"),
            "bifacial": bi_info["is_bifacial"],
        },
        "temperature_design": temp_plan, "bifacial_current_check": bi_info,
        "temp_coefficients_used": {"beta_voc_pct_per_c": b_voc, "beta_vmp_pct_per_c": b_vmp, "alpha_isc_pct_per_c": a_isc},
        "target_dc_kw": target_kw, "evaluated_catalog_count": len(ond_entries),
        "passing_count": len(passing), "rejected_count": len(rejected), "assumptions": pan_assumptions,
    }
    if top_candidates:
        return {
            "status": "selected", **base_meta, "recommended": top_candidates[0],
            "top_candidates": top_candidates, "rejected_candidates": rejected, "used_generic_fallback": False,
        }

    gap_spec = _build_gap_specification(
        pan_specs=pan_specs, pan_temps=(b_voc, b_vmp, a_isc), temp_plan=temp_plan, bifacial_info=bi_info,
        target_dc_kw=target_kw, voltage_standard=voltage_standard, min_dc_ac_ratio=min_ratio,
        max_dc_ac_ratio=max_ratio, ac_voltage_v=ac_voltage_v, phases=phases,
        orientation_count=orientation_count, rejected_candidates=rejected,
    )
    if fallback_to_workspace_generic and workspace_store is not None:
        generic_cands = _evaluate_workspace_generic_fallback(
            workspace_store=workspace_store, pan_specs=pan_specs, pan_temps=(b_voc, b_vmp, a_isc),
            temp_plan=temp_plan, bifacial_info=bi_info, target_dc_kw=target_kw, voltage_standard=voltage_standard,
            min_dc_ac_ratio=min_ratio, max_dc_ac_ratio=max_ratio, capacity_tolerance_pct=tol_pct,
            ac_voltage_v=ac_voltage_v, phases=phases, orientation_count=orientation_count,
            scenario=scenario, top_k=top_k,
        )
        if generic_cands:
            for rank, cand in enumerate(generic_cands, start=1):
                cand["rank"] = rank
            return {
                "status": "fallback_generic_warning", **base_meta, "recommended": generic_cands[0],
                "top_candidates": generic_cands, "rejected_candidates": rejected, "gap_specification": gap_spec,
                "used_generic_fallback": True,
                "red_warnings": [
                    "RED WARNING: Zero catalog inverters met hard electrical gates; fell back to unverified "
                    "workspace Generic inverter per explicit fallback_to_workspace_generic=True. "
                    "Final investment conclusion MUST be blocked until verified datasheet equipment is ingested."
                ],
            }
    return {"status": "blocked_no_match", **base_meta, "recommended": None, "top_candidates": [], "rejected_candidates": rejected, "gap_specification": gap_spec, "used_generic_fallback": False}

"""Layer-1 cross-field physics validation & Layer-2 non-mutating error-correction suggestions."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.catalog.specs import FIELD_SPECS, VALID_CHEMISTRIES, VALID_COUPLING_TYPES, VALID_TECHNOLS


def _err(errors: list[dict[str, Any]], field: str, code: str, message: str) -> None:
    errors.append({"field": field, "code": code, "message": message})


def _warn(warnings: list[dict[str, Any]], field: str, code: str, message: str) -> None:
    warnings.append({"field": field, "code": code, "message": message})


def _suggest(
    suggestions: list[dict[str, Any]],
    *,
    field: str,
    observed: Any,
    suggested_value: Any,
    suggested_unit: str | None = None,
    reason: str,
    confidence: str = "high",
) -> None:
    item: dict[str, Any] = {
        "field": field,
        "observed": observed,
        "suggested_value": suggested_value,
        "reason": reason,
        "confidence": confidence,
    }
    if suggested_unit:
        item["suggested_unit"] = suggested_unit
    suggestions.append(item)


def _sanitize_for_physics(ctype: str, values: dict[str, Any], errors: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate direct caller types & finiteness so validator never crashes on bool/NaN/Inf/str."""
    specs = FIELD_SPECS[ctype]
    clean: dict[str, Any] = {}
    structured_keys = {"three_voltage_voltages", "three_voltage_effic_max", "three_voltage_effic_euro", "three_voltage_curves"}
    for k, val in (values or {}).items():
        if val is None:
            continue
        spec = specs.get(k)
        if spec is not None and spec.value_kind == "str":
            if not isinstance(val, str) or not val.strip():
                _err(errors, k, "invalid_string", f"{k} must be a non-empty string")
            else:
                clean[k] = val.strip()
        elif spec is not None and spec.value_kind == "bool":
            if type(val) is not bool:
                _err(errors, k, "invalid_bool", f"{k} must be a strict boolean")
            else:
                clean[k] = val
        elif k in structured_keys:
            clean[k] = val
        else:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                _err(errors, k, "invalid_number", f"{k} must be a finite number, got {val!r}")
                continue
            try:
                fval = float(val)
            except OverflowError:
                _err(errors, k, "numeric_overflow", f"{k} overflows IEEE-754 float")
                continue
            if not math.isfinite(fval):
                _err(errors, k, "non_finite", f"{k} must be finite, got {val!r}")
                continue
            if spec is not None and spec.value_kind == "int":
                if not fval.is_integer():
                    _err(errors, k, "invalid_int", f"{k} must be an integer, got {val!r}")
                    continue
                clean[k] = int(fval)
            else:
                clean[k] = fval
    return clean


def _validate_pan(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    pnom = v.get("pnom_w")
    voc = v.get("voc_v")
    isc = v.get("isc_a")
    vmp = v.get("vmp_v")
    imp = v.get("imp_a")
    width = v.get("width_m")
    height = v.get("height_m")
    ncels = v.get("n_cells_s")
    ncelp = v.get("n_cells_p")
    ndiode = v.get("n_diode")

    for k in ("pnom_w", "voc_v", "isc_a", "vmp_v", "imp_a", "width_m", "height_m", "depth_m", "weight_kg", "vmax_iec_v", "vmax_ul_v"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")

    if ncels is not None and not 1 <= ncels <= 500:
        _err(errors, "n_cells_s", "out_of_range", f"n_cells_s must be in 1..500, got {ncels}")
    if ncelp is not None and not 1 <= ncelp <= 16:
        _err(errors, "n_cells_p", "out_of_range", f"n_cells_p must be in 1..16, got {ncelp}")
    if ndiode is not None and not 1 <= ndiode <= 12:
        _err(errors, "n_diode", "out_of_range", f"n_diode must be in 1..12, got {ndiode}")

    if pnom is not None and 0 < pnom < 10.0:
        _err(errors, "pnom_w", "implausible_power", f"pnom_w={pnom} W is implausibly small for a PV module")
        sug_p = round(pnom * 1000.0, 1)
        if 10.0 <= sug_p <= 2000.0:
            _suggest(suggestions, field="pnom_w", observed=pnom, suggested_value=sug_p,
                     suggested_unit="W", reason="Value looks like kW entered as W (e.g. 0.585 kW -> 585 W)")

    for dim_k in ("width_m", "height_m"):
        if dim_k in v and v[dim_k] > 10.0:
            _err(errors, dim_k, "implausible_dimension", f"{dim_k}={v[dim_k]} m exceeds 10 m")
            sug_d = round(v[dim_k] / 1000.0, 4)
            if 0.1 <= sug_d <= 10.0:
                _suggest(suggestions, field=dim_k, observed=v[dim_k], suggested_value=sug_d,
                         suggested_unit="m", reason="Dimension > 10 m looks like millimeters entered with unit 'm'")
    if "depth_m" in v and v["depth_m"] > 0.5:
        _err(errors, "depth_m", "implausible_depth", f"depth_m={v['depth_m']} m exceeds 0.5 m")
        sug_dep = round(v["depth_m"] / 1000.0, 4)
        if 0.001 <= sug_dep <= 0.5:
            _suggest(suggestions, field="depth_m", observed=v["depth_m"], suggested_value=sug_dep,
                     suggested_unit="m", reason="Frame thickness > 0.5 m looks like millimeters entered with unit 'm'")

    if voc is not None and vmp is not None and vmp >= voc:
        _err(errors, "vmp_v", "vmp_ge_voc", f"Vmp ({vmp} V) must be strictly less than Voc ({voc} V)")
    if isc is not None and imp is not None and imp >= isc:
        _err(errors, "imp_a", "imp_ge_isc", f"Imp ({imp} A) must be strictly less than Isc ({isc} A)")

    if pnom and vmp and imp and pnom > 0:
        vi_p = vmp * imp
        if not math.isfinite(vi_p):
            _err(errors, "pnom_w", "numeric_overflow", "Vmp * Imp overflows float")
        else:
            rel_diff = abs(vi_p - pnom) / pnom
            metrics["vmp_x_imp_w"] = round(vi_p, 3)
            metrics["pnom_vi_deviation_pct"] = round(rel_diff * 100.0, 3)
            if rel_diff > 0.015:
                _err(
                    errors, "pnom_w", "pnom_vi_mismatch",
                    f"Vmp*Imp ({vi_p:.2f} W) differs from PNom ({pnom:.2f} W) by {rel_diff * 100:.2f}% (> 1.5%); "
                    "check whether values were copied from different power-bin columns",
                )
                sug_vi = round(vi_p, 1)
                if 10.0 <= sug_vi <= 2000.0:
                    _suggest(suggestions, field="pnom_w", observed=pnom, suggested_value=sug_vi,
                             suggested_unit="W", reason="Verify datasheet power-bin column alignment between Pnom, Vmp, and Imp",
                             confidence="medium")

    if voc and isc and vmp and imp and voc > 0 and isc > 0:
        denom = voc * isc
        if denom > 0 and math.isfinite(denom):
            ff = (vmp * imp) / denom
            if math.isfinite(ff):
                metrics["fill_factor"] = round(ff, 4)
                if not 0.65 <= ff <= 0.89:
                    _err(errors, "vmp_v", "implausible_fill_factor",
                         f"Computed Fill Factor {ff:.4f} is outside physical range [0.65, 0.89]")
                elif not 0.72 <= ff <= 0.86:
                    _warn(warnings, "vmp_v", "unusual_fill_factor", f"Fill Factor {ff:.4f} is outside typical Si range [0.72, 0.86]")

    if pnom and width and height and 0 < width <= 10.0 and 0 < height <= 10.0:
        area_m2 = width * height
        if area_m2 <= 0.0:
            _err(errors, "width_m", "implausible_dimension", "Module area width_m * height_m underflowed to zero")
        else:
            eta = pnom / (area_m2 * 1000.0)
            metrics["module_area_m2"] = round(area_m2, 4)
            metrics["stc_efficiency_pct"] = round(eta * 100.0, 2)
            if not 0.10 <= eta <= 0.32:
                _err(errors, "pnom_w", "implausible_efficiency",
                     f"Computed STC efficiency {eta * 100:.2f}% (Pnom={pnom}W, area={area_m2:.3f}m2) is outside [10%, 32%]")

    if voc and ncels and ncels > 0:
        voc_cell = voc / ncels
        metrics["voc_per_cell_v"] = round(voc_cell, 4)
        half_voc = voc / (ncels // 2) if (ncels % 2 == 0 and ncels >= 2) else 0.0
        if voc_cell < 0.45 and ncels % 2 == 0 and (ncelp is None or ncelp == 1) and 0.50 <= half_voc <= 0.85:
            _err(errors, "n_cells_s", "half_cut_cell_count_trap",
                 f"Voc/NCelS = {voc_cell:.3f} V/cell is too low; a {ncels}-cell half-cut module has "
                 f"NCelS={ncels // 2} and NCelP=2")
            _suggest(suggestions, field="n_cells_s", observed=ncels, suggested_value=ncels // 2,
                     reason=f"Half-cut {ncels}-cell module splits into 2 parallel strings of {ncels // 2} series cells")
            if ncelp == 1:
                _suggest(suggestions, field="n_cells_p", observed=1, suggested_value=2,
                         reason="Half-cut twin sub-module layout uses 2 parallel strings")
        elif not 0.50 <= voc_cell <= 0.85:
            _err(errors, "n_cells_s", "implausible_cell_voc",
                 f"Voc/NCelS = {voc_cell:.3f} V/cell is outside crystalline Si range [0.50, 0.85] V")

    if "mu_voc_mv_per_c" in v:
        mu_v = v["mu_voc_mv_per_c"]
        if mu_v >= 0:
            _err(errors, "mu_voc_mv_per_c", "positive_temp_coeff", f"mu_voc_mv_per_c ({mu_v}) must be negative")
            if mu_v > 0:
                neg_v = -abs(mu_v)
                neg_pct = ((neg_v / 1000.0) / voc * 100.0) if (voc and voc > 0) else None
                if neg_pct is None or (-0.60 <= neg_pct <= -0.15):
                    _suggest(suggestions, field="mu_voc_mv_per_c", observed=mu_v, suggested_value=neg_v,
                             suggested_unit="mV/degC", reason="Datasheet Voc temperature coefficient is negative; minus sign likely omitted")
        elif voc and voc > 0:
            mu_v_pct = (mu_v / 1000.0) / voc * 100.0
            if math.isfinite(mu_v_pct):
                metrics["mu_voc_pct_per_c"] = round(mu_v_pct, 4)
                if not -0.60 <= mu_v_pct <= -0.15:
                    _err(errors, "mu_voc_mv_per_c", "implausible_mu_voc",
                         f"Equivalent beta_Voc = {mu_v_pct:.3f} %/degC is outside [-0.60, -0.15] %/degC")

    if "mu_pmp_pct_per_c" in v:
        mu_p = v["mu_pmp_pct_per_c"]
        if mu_p >= 0:
            _err(errors, "mu_pmp_pct_per_c", "positive_temp_coeff", f"mu_pmp_pct_per_c ({mu_p}) must be negative")
            if mu_p > 0 and -0.75 <= -abs(mu_p) <= -0.15:
                _suggest(suggestions, field="mu_pmp_pct_per_c", observed=mu_p, suggested_value=-abs(mu_p),
                         suggested_unit="%/degC", reason="Datasheet Pmax temperature coefficient is negative; minus sign likely omitted")
        elif -0.01 < mu_p < 0:
            _err(errors, "mu_pmp_pct_per_c", "decimal_instead_of_pct",
                 f"mu_pmp_pct_per_c={mu_p} looks like a fractional ratio instead of %/degC")
            sug_p = round(mu_p * 100.0, 4)
            if -0.75 <= sug_p <= -0.15:
                _suggest(suggestions, field="mu_pmp_pct_per_c", observed=mu_p, suggested_value=sug_p,
                         suggested_unit="%/degC", reason="Looks like decimal fraction (e.g. -0.003 -> -0.30 %/degC)")
        elif not -0.75 <= mu_p <= -0.15:
            _err(errors, "mu_pmp_pct_per_c", "implausible_mu_pmp",
                 f"mu_pmp_pct_per_c={mu_p} %/degC is outside [-0.75, -0.15] %/degC")

    if "mu_isc_ma_per_c" in v:
        mu_i = v["mu_isc_ma_per_c"]
        if mu_i <= 0:
            _err(errors, "mu_isc_ma_per_c", "non_positive_mu_isc", f"mu_isc_ma_per_c ({mu_i}) must be positive")
        elif isc and isc > 0:
            mu_i_pct = (mu_i / 1000.0) / isc * 100.0
            metrics["mu_isc_pct_per_c"] = round(mu_i_pct, 4)
            if not 0.005 <= mu_i_pct <= 0.15:
                _warn(warnings, "mu_isc_ma_per_c", "unusual_mu_isc",
                      f"Equivalent alpha_Isc = {mu_i_pct:.4f} %/degC is outside typical [0.005, 0.15] %/degC")

    if "mu_voc_pct_per_c" in metrics and "mu_isc_pct_per_c" in metrics and "mu_pmp_pct_per_c" in v:
        approx_pmp = metrics["mu_voc_pct_per_c"] + metrics["mu_isc_pct_per_c"]
        if abs(v["mu_pmp_pct_per_c"] - approx_pmp) > 0.22:
            _warn(warnings, "mu_pmp_pct_per_c", "temp_coeff_inconsistency",
                  f"gamma_Pmp ({v['mu_pmp_pct_per_c']:.3f} %/C) diverges significantly from beta_Voc+alpha_Isc ({approx_pmp:.3f} %/C)")

    if "vmax_iec_v" in v and not 600.0 <= v["vmax_iec_v"] <= 2000.0:
        _err(errors, "vmax_iec_v", "implausible_vmax", f"VMaxIEC={v['vmax_iec_v']} V is outside [600, 2000] V")

    is_bifi = v.get("is_bifacial")
    bf = v.get("bifaciality_factor")
    if bf is not None:
        if not 0.0 <= bf <= 1.0:
            _err(errors, "bifaciality_factor", "out_of_range", f"bifaciality_factor={bf} must be in [0, 1]")
            if 1.0 < bf <= 100.0:
                _suggest(suggestions, field="bifaciality_factor", observed=bf,
                         suggested_value=round(bf / 100.0, 4), suggested_unit="ratio",
                         reason="Percentage value supplied without '%' unit")
        elif is_bifi is True and bf == 0.0:
            _err(errors, "bifaciality_factor", "bifacial_conflict", "is_bifacial=true requires bifaciality_factor > 0")
        elif is_bifi is False and bf > 0.0:
            _err(errors, "is_bifacial", "bifacial_conflict", f"is_bifacial=false conflicts with bifaciality_factor={bf} > 0")
    if "technol" in v and v["technol"] not in VALID_TECHNOLS:
        _err(errors, "technol", "invalid_enum", f"technol must be one of {VALID_TECHNOLS}")


def _validate_ond(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    pnom = v.get("pnom_ac_kw")
    pmax = v.get("pmax_ac_kw")
    vout = v.get("vout_ac_v")
    phases = v.get("phases")
    vmin = v.get("vmpp_min_v")
    vmax = v.get("vmpp_max_v")
    vabs = v.get("vabs_max_v")
    nb_mppt = v.get("nb_mppt")
    nb_inputs = v.get("nb_inputs")
    idc_max = v.get("idc_max_a")
    idc_per = v.get("idc_max_per_mppt_a")
    isc_per = v.get("isc_max_per_mppt_a")
    emax = v.get("effic_max_pct")
    eeuro = v.get("effic_euro_pct")

    for k in ("pnom_ac_kw", "pmax_ac_kw", "vout_ac_v", "vmpp_min_v", "vmpp_max_v", "vabs_max_v",
              "idc_max_a", "idc_max_per_mppt_a", "isc_max_per_mppt_a", "effic_max_pct", "effic_euro_pct",
              "p_seuil_w", "width_m", "height_m", "depth_m", "weight_kg"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")
    if "night_loss_w" in v and v["night_loss_w"] < 0:
        _err(errors, "night_loss_w", "negative_value", f"night_loss_w cannot be negative, got {v['night_loss_w']}")

    if pnom is not None and pnom > 10000.0:
        _err(errors, "pnom_ac_kw", "implausible_power", f"pnom_ac_kw={pnom} kW (>10 MW) looks like W entered as kW")
        _suggest(suggestions, field="pnom_ac_kw", observed=pnom, suggested_value=round(pnom / 1000.0, 3),
                 suggested_unit="kW", reason="Power > 10,000 kW looks like watts entered with unit 'kW'")
    if pnom and pmax:
        if pmax < pnom:
            _err(errors, "pmax_ac_kw", "pmax_lt_pnom", f"Pmax_AC ({pmax} kW) cannot be less than Pnom_AC ({pnom} kW)")
        elif pmax > pnom * 1.35:
            _warn(warnings, "pmax_ac_kw", "high_overload_ratio", f"Pmax_AC / Pnom_AC = {pmax / pnom:.2f} (> 1.35)")
    if pnom and "p_seuil_w" in v and v["p_seuil_w"] >= pnom * 1000.0 * 0.25:
        _err(errors, "p_seuil_w", "p_seuil_too_high", f"p_seuil_w ({v['p_seuil_w']} W) must be < 25% of Pnom_AC")

    if vmin is not None and vmax is not None and vabs is not None:
        if not (vmin < vmax <= vabs):
            _err(errors, "vmpp_max_v", "voltage_order",
                 f"Require VMppMin ({vmin} V) < VMppMax ({vmax} V) <= VAbsMax ({vabs} V)")
        if "vnom_dc_v" in v and not (vmin <= v["vnom_dc_v"] <= vmax):
            _err(errors, "vnom_dc_v", "vnom_outside_mppt",
                 f"VNomDC ({v['vnom_dc_v']} V) must lie inside [VMppMin, VMppMax] ([{vmin}, {vmax}] V)")

    if phases is not None:
        if phases not in (1, 3):
            _err(errors, "phases", "invalid_phases", f"phases must be 1 or 3, got {phases}")
        elif vout is not None:
            if phases == 1 and not 100.0 <= vout <= 277.0:
                _err(errors, "vout_ac_v", "phase_voltage_mismatch",
                     f"Single-phase inverter AC voltage {vout} V is outside [100, 277] V")
            elif phases == 3 and not 190.0 <= vout <= 1500.0:
                _err(errors, "vout_ac_v", "phase_voltage_mismatch",
                     f"Three-phase inverter AC voltage {vout} V is outside [190, 1500] V")

    if nb_mppt is not None and not 1 <= nb_mppt <= 64:
        _err(errors, "nb_mppt", "invalid_mppt", f"nb_mppt must be in 1..64, got {nb_mppt}")
    if nb_inputs is not None and not 1 <= nb_inputs <= 256:
        _err(errors, "nb_inputs", "invalid_inputs", f"nb_inputs must be in 1..256, got {nb_inputs}")
    if nb_mppt is not None and nb_inputs is not None and nb_mppt >= 1 and nb_inputs < nb_mppt:
        _err(errors, "nb_inputs", "inputs_lt_mppt", f"nb_inputs ({nb_inputs}) cannot be less than nb_mppt ({nb_mppt})")

    if emax is not None:
        if 0 < emax <= 1.0:
            _err(errors, "effic_max_pct", "ratio_as_pct", f"effic_max_pct={emax} looks like a ratio instead of %")
            sug_em = round(emax * 100.0, 2)
            if 50.0 <= sug_em <= 99.8:
                _suggest(suggestions, field="effic_max_pct", observed=emax, suggested_value=sug_em,
                         suggested_unit="%", reason="Efficiency <= 1.0 looks like ratio (e.g. 0.986 -> 98.6%)")
        elif not 50.0 <= emax <= 99.8:
            _err(errors, "effic_max_pct", "implausible_efficiency", f"EfficMax ({emax}%) is outside [50.0, 99.8]%")
    if eeuro is not None:
        if 0 < eeuro <= 1.0:
            _err(errors, "effic_euro_pct", "ratio_as_pct", f"effic_euro_pct={eeuro} looks like a ratio instead of %")
            sug_eu = round(eeuro * 100.0, 2)
            max_cap = emax if (emax and 50.0 <= emax <= 99.8) else 99.8
            if 50.0 <= sug_eu <= max_cap:
                _suggest(suggestions, field="effic_euro_pct", observed=eeuro, suggested_value=sug_eu,
                         suggested_unit="%", reason="Efficiency <= 1.0 looks like ratio (e.g. 0.982 -> 98.2%)")
        elif emax and eeuro > emax:
            _err(errors, "effic_euro_pct", "euro_gt_max", f"EfficEuro ({eeuro}%) cannot exceed EfficMax ({emax}%)")
        elif emax and emax - eeuro > 5.0:
            _warn(warnings, "effic_euro_pct", "wide_efficiency_gap", f"EfficMax - EfficEuro = {emax - eeuro:.2f}% (> 5%)")

    if idc_max is not None and idc_per is not None and nb_mppt and nb_mppt >= 1:
        expected_total = idc_per * nb_mppt
        if not math.isfinite(expected_total):
            _err(errors, "idc_max_a", "numeric_overflow", "idc_max_per_mppt_a * nb_mppt overflows float")
        elif expected_total > 0 and abs(idc_max - expected_total) / expected_total > 0.05:
            _err(
                errors, "idc_max_a", "idc_total_per_mppt_conflict",
                f"idc_max_a ({idc_max} A) conflicts with idc_max_per_mppt_a * nb_mppt ({expected_total:.2f} A)",
            )

    if idc_max and vmax and pnom and nb_mppt and nb_mppt >= 1:
        per_mppt = idc_per if idc_per is not None else (idc_max / nb_mppt)
        if math.isfinite(per_mppt):
            metrics["idc_max_per_mppt_a"] = round(per_mppt, 3)
        if isc_per is not None and isc_per < per_mppt:
            _err(errors, "isc_max_per_mppt_a", "isc_lt_idc",
                 f"isc_max_per_mppt_a ({isc_per} A) cannot be less than per-MPPT operating current ({per_mppt:.2f} A)")
        eff_idc = min(idc_max, idc_per * nb_mppt) if (idc_per is not None and math.isfinite(idc_per * nb_mppt)) else idc_max
        eff_factor = (emax / 100.0) if (emax and 50.0 <= emax <= 99.8) else 1.0
        p_seuil_w = float(v["p_seuil_w"]) if ("p_seuil_w" in v and v["p_seuil_w"] >= 0) else 0.0
        eta_top = max(0.5, eff_factor - 0.4 * max(0.001, ((emax - eeuro) / 100.0) if (emax and eeuro) else 0.003))
        shifted_pseuil = p_seuil_w > 0 and ((pnom * 1000.0 / eta_top) * 0.03 <= p_seuil_w + 1.0)
        dc_ceiling_kw = (eff_idc / 1000.0) * vmax
        max_ac_from_dc_kw = (
            max(0.0, (dc_ceiling_kw - p_seuil_w / 1000.0) * eta_top)
            if shifted_pseuil
            else dc_ceiling_kw * eff_factor
        )
        if not (math.isfinite(dc_ceiling_kw) and math.isfinite(max_ac_from_dc_kw)):
            _err(errors, "idc_max_a", "numeric_overflow", "DC/AC power ceiling overflows float")
        else:
            metrics["max_dc_power_at_vmpp_max_kw"] = round(dc_ceiling_kw, 2)
            metrics["max_ac_from_dc_ceiling_kw"] = round(max_ac_from_dc_kw, 2)
            if max_ac_from_dc_kw + 1e-6 < pnom:
                _err(
                    errors, "idc_max_a", "idc_too_low_for_pnom",
                    f"Effective DC current ({eff_idc} A) * VMppMax ({vmax} V) * eta ({eff_factor:.3f}) = {max_ac_from_dc_kw:.2f} kW "
                    f"< Pnom_AC ({pnom} kW); inverter cannot physically deliver rated AC power",
                )
                sug_idc = round(idc_max * nb_mppt, 2)
                req_kw = max(pnom, pmax) if (pmax and pmax > pnom) else pnom
                if nb_mppt > 1 and idc_per is None and math.isfinite(sug_idc) and ((sug_idc / 1000.0) * vmax * eff_factor) >= req_kw:
                    _suggest(
                        suggestions, field="idc_max_a", observed=idc_max,
                        suggested_value=sug_idc, suggested_unit="A",
                        reason=f"Looks like per-MPPT current ({idc_max} A); total across {nb_mppt} MPPTs would be {sug_idc:.1f} A",
                    )
            elif pmax and max_ac_from_dc_kw + 1e-6 < pmax:
                _err(
                    errors, "pmax_ac_kw", "idc_too_low_for_pmax",
                    f"Effective DC current ({eff_idc} A) * VMppMax ({vmax} V) * eta ({eff_factor:.3f}) = {max_ac_from_dc_kw:.2f} kW "
                    f"< Pmax_AC ({pmax} kW); inverter cannot physically deliver declared maximum AC power",
                )

    if phases and vout and pnom:
        if phases == 1:
            metrics["application_class"] = "residential_1p"
        elif vout <= 480.0:
            metrics["application_class"] = "ci_lv_400v"
        else:
            metrics["application_class"] = "utility_mv_800v"


def _validate_bess(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    coupling = v.get("coupling_type")
    chem = str(v.get("chemistry") or "").upper()
    energy = v.get("rated_energy_kwh")
    power = v.get("rated_power_kw")
    vnom = v.get("nominal_voltage_v")
    rte = v.get("round_trip_efficiency_pct")
    dod = v.get("dod_max_pct")
    cycles = v.get("cycle_life_80dod")
    ncels = v.get("n_cells_s")
    ncelp = v.get("n_cells_p")

    if coupling is not None and coupling not in VALID_COUPLING_TYPES:
        _err(errors, "coupling_type", "invalid_enum", f"coupling_type must be one of {VALID_COUPLING_TYPES}")
    if "chemistry" in v and chem not in VALID_CHEMISTRIES:
        _err(errors, "chemistry", "invalid_enum", f"chemistry must be one of {VALID_CHEMISTRIES}")

    for k in ("rated_energy_kwh", "rated_power_kw", "nominal_voltage_v", "dod_max_pct", "ac_voltage_v",
              "capacity_ah", "usable_energy_kwh", "max_charge_current_a", "max_discharge_current_a",
              "internal_resistance_mohm", "lifetime_years_20c", "width_m", "height_m", "depth_m", "weight_kg"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")
    if "aux_power_kw" in v:
        if v["aux_power_kw"] < 0:
            _err(errors, "aux_power_kw", "negative_value", f"aux_power_kw cannot be negative, got {v['aux_power_kw']}")
        elif power and v["aux_power_kw"] >= power * 0.25:
            _err(errors, "aux_power_kw", "implausible_aux_power", f"aux_power_kw ({v['aux_power_kw']} kW) exceeds 25% of rated_power_kw")
    if "pcs_efficiency_pct" in v:
        pe = v["pcs_efficiency_pct"]
        if not 80.0 <= pe <= 99.6:
            _err(errors, "pcs_efficiency_pct", "implausible_pcs_efficiency", f"pcs_efficiency_pct ({pe}%) must be in [80.0, 99.6]%")
    if ncels is not None and not 1 <= ncels <= 500:
        _err(errors, "n_cells_s", "out_of_range", f"n_cells_s must be in 1..500, got {ncels}")
    if ncelp is not None and not 1 <= ncelp <= 200:
        _err(errors, "n_cells_p", "out_of_range", f"n_cells_p must be in 1..200, got {ncelp}")

    if energy and power and energy > 0:
        c_rate = power / energy
        metrics["c_rate"] = round(c_rate, 3)
        metrics["duration_hours"] = round(energy / power, 2)
        if c_rate > 10.0:
            _err(errors, "rated_power_kw", "implausible_c_rate", f"C-rate P/E = {c_rate:.2f}C exceeds 10C; check kW/kWh units")
        elif c_rate < 0.05:
            _warn(warnings, "rated_power_kw", "long_duration_bess", f"C-rate {c_rate:.3f}C (> 20h duration); verify kW/kWh units")
        elif c_rate > 1.05:
            _warn(warnings, "rated_power_kw", "high_c_rate", f"C-rate {c_rate:.2f}C exceeds typical 1C stationary BESS")

    if energy and vnom and vnom > 0:
        derived_ah = (energy / vnom) * 1000.0
        if not math.isfinite(derived_ah):
            _err(errors, "rated_energy_kwh", "numeric_overflow", "Derived capacity_ah (rated_energy_kwh * 1000 / Vnom) overflows float")
        else:
            metrics["derived_capacity_ah"] = round(derived_ah, 2)
            if "capacity_ah" in v and v["capacity_ah"] > 0:
                ah_kwh = (v["capacity_ah"] / 1000.0) * vnom
                if not math.isfinite(ah_kwh):
                    _err(errors, "capacity_ah", "numeric_overflow", "capacity_ah * Vnom overflows float")
                else:
                    rel_diff = abs(ah_kwh - energy) / energy
                    if rel_diff > 0.01:
                        _err(errors, "capacity_ah", "energy_ah_mismatch",
                             f"capacity_ah*Vnom/1000 ({ah_kwh:.2f} kWh) differs from "
                             f"rated_energy_kwh ({energy:.2f} kWh) by {rel_diff * 100:.2f}% (> 1%)")

    if power and vnom and vnom > 0:
        is_ac_bess = coupling in ("ac_cabinet", "central_container")
        eta_pcs = (v["pcs_efficiency_pct"] / 100.0) if ("pcs_efficiency_pct" in v and 80.0 <= v["pcs_efficiency_pct"] <= 99.6) else 1.0
        aux_kw = float(v["aux_power_kw"]) if ("aux_power_kw" in v and v["aux_power_kw"] >= 0) else 0.0
        req_dis_dc_kw = (power + aux_kw) / eta_pcs
        req_ch_dc_kw = power * (eta_pcs if is_ac_bess else 1.0)
        if "max_discharge_current_a" in v and v["max_discharge_current_a"] > 0:
            avail_dis_dc_kw = (v["max_discharge_current_a"] / 1000.0) * vnom
            if not math.isfinite(avail_dis_dc_kw):
                _err(errors, "max_discharge_current_a", "numeric_overflow", "max_discharge_current_a * Vnom overflows float")
            elif avail_dis_dc_kw + 1e-6 < req_dis_dc_kw * 0.995:
                avail_ac_kw = avail_dis_dc_kw * eta_pcs - aux_kw
                _err(
                    errors, "max_discharge_current_a", "current_too_low_for_power",
                    f"max_discharge_current_a ({v['max_discharge_current_a']} A) at {vnom} V delivers {avail_dis_dc_kw:.2f} kW DC "
                    f"(~{avail_ac_kw:.2f} kW net AC after PCS eta={eta_pcs:.3f} and aux={aux_kw:.2f} kW), "
                    f"insufficient to sustain rated_power_kw ({power} kW; need >= {req_dis_dc_kw:.2f} kW DC)",
                )
        if "max_charge_current_a" in v and v["max_charge_current_a"] > 0:
            avail_ch_dc_kw = (v["max_charge_current_a"] / 1000.0) * vnom
            if not math.isfinite(avail_ch_dc_kw):
                _err(errors, "max_charge_current_a", "numeric_overflow", "max_charge_current_a * Vnom overflows float")
            elif avail_ch_dc_kw + 1e-6 < req_ch_dc_kw * 0.995:
                _err(
                    errors, "max_charge_current_a", "current_too_low_for_power",
                    f"max_charge_current_a ({v['max_charge_current_a']} A) * Vnom ({vnom} V) = {avail_ch_dc_kw:.2f} kW DC "
                    f"< required charge power ({req_ch_dc_kw:.2f} kW DC)",
                )

    if vnom and ncels and ncels > 0 and chem in VALID_CHEMISTRIES:
        v_cell = vnom / ncels
        if math.isfinite(v_cell):
            metrics["nominal_v_per_cell"] = round(v_cell, 4)
        lo, hi = (2.8, 3.55) if chem == "LFP" else (3.2, 4.05)
        if not (lo < v_cell < hi):
            _err(errors, "n_cells_s", "cell_voltage_out_of_range",
                 f"VNom/NCellSerie ({v_cell:.3f} V/cell) is outside {chem} window ({lo}, {hi}) V")
            rec_ns = max(1, int(round(vnom / (3.2 if chem == "LFP" else 3.65))))
            if 1 <= rec_ns <= 500 and lo < (vnom / rec_ns) < hi:
                _suggest(suggestions, field="n_cells_s", observed=ncels, suggested_value=rec_ns,
                         reason=f"For {chem} at {vnom} V, expected ~{rec_ns} series cells")

    if rte is not None:
        if 0 < rte <= 1.0:
            _err(errors, "round_trip_efficiency_pct", "ratio_as_pct", f"round_trip_efficiency_pct={rte} looks like a ratio")
            sug_rte = round(rte * 100.0, 2)
            if 70.0 <= sug_rte <= 98.0:
                _suggest(suggestions, field="round_trip_efficiency_pct", observed=rte, suggested_value=sug_rte,
                         suggested_unit="%", reason="RTE <= 1.0 looks like ratio (e.g. 0.88 -> 88%)")
        elif not 70.0 <= rte <= 98.0:
            _err(errors, "round_trip_efficiency_pct", "implausible_rte", f"RTE ({rte}%) is outside [70%, 98%]")
        elif coupling in ("ac_cabinet", "central_container") and rte > 93.0:
            _warn(warnings, "round_trip_efficiency_pct", "likely_dc_rte_not_ac",
                  f"AC-coupled BESS RTE {rte}% > 93%; verify this is AC-side RTE (including PCS) rather than DC-only cell RTE")

    if dod is not None and not 50.0 <= dod <= 100.0:
        _err(errors, "dod_max_pct", "implausible_dod", f"dod_max_pct ({dod}%) must be in [50%, 100%]")
    if energy and dod:
        expected_usable = round(energy * (dod / 100.0), 3)
        if "usable_energy_kwh" in v:
            u_e = v["usable_energy_kwh"]
            if u_e > energy * 1.001:
                _err(errors, "usable_energy_kwh", "usable_gt_rated", f"usable_energy_kwh ({u_e}) cannot exceed rated_energy_kwh ({energy})")
            elif abs(u_e - expected_usable) / energy > 0.03:
                _err(errors, "usable_energy_kwh", "usable_dod_mismatch",
                     f"usable_energy_kwh ({u_e} kWh) diverges from rated_energy_kwh * DoD ({expected_usable} kWh) by > 3%")
            metrics["usable_energy_kwh"] = round(u_e, 3)
        else:
            metrics["usable_energy_kwh"] = expected_usable
    if cycles is not None and not 500 <= cycles <= 30000:
        _err(errors, "cycle_life_80dod", "implausible_cycles", f"cycle_life_80dod ({cycles}) must be in [500, 30000]")
    if "coulombic_efficiency" in v and not 0.88 <= v["coulombic_efficiency"] <= 0.99:
        _err(errors, "coulombic_efficiency", "implausible_coulombic", "coulombic_efficiency must be in [0.88, 0.99]")
    if "soh_eol" in v and not 0.50 <= v["soh_eol"] <= 0.95:
        _err(errors, "soh_eol", "implausible_soh_eol", "soh_eol must be in [0.50, 0.95]")
    if "internal_resistance_mohm" in v and "derived_capacity_ah" in metrics:
        n_par = max(1, int(ncelp or 1))
        per_str_i10 = (metrics["derived_capacity_ah"] / n_par) / 10.0
        drop_mv = per_str_i10 * v["internal_resistance_mohm"]
        metrics["ir_drop_i10_mv"] = round(drop_mv, 2)
        if drop_mv > 40.0:
            _err(errors, "internal_resistance_mohm", "excessive_ir_drop",
                 f"Per-cell internal resistance {v['internal_resistance_mohm']} mOhm yields {drop_mv:.1f} mV drop at per-string I10 (> 40 mV)")


def validate_datasheet_physics(component_type: str, values: dict[str, Any]) -> dict[str, Any]:
    """Run Layer-1 physics checks and Layer-2 non-mutating error-correction suggestions."""
    ctype = "BESS" if str(component_type or "").strip().upper() == "BTR" else str(component_type or "").strip().upper()
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}

    if ctype not in FIELD_SPECS:
        _err(errors, "component_type", "invalid_type", f"Unsupported component_type {component_type!r}")
    else:
        clean = _sanitize_for_physics(ctype, values, errors)
        if ctype == "PAN":
            _validate_pan(clean, errors, warnings, suggestions, metrics)
        elif ctype == "OND":
            _validate_ond(clean, errors, warnings, suggestions, metrics)
        elif ctype == "BESS":
            _validate_bess(clean, errors, warnings, suggestions, metrics)

    # Strip any non-finite derived metric so responses remain strictly JSON-safe.
    for mk in list(metrics):
        mv = metrics[mk]
        if isinstance(mv, float) and not math.isfinite(mv):
            del metrics[mk]
            _err(errors, mk, "numeric_overflow", f"Derived metric {mk} overflowed float")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "correction_suggestions": suggestions,
        "derived_metrics": metrics,
    }

"""Numerical and shared helpers for PVsyst single-diode synthesis.

This module contains pure fitting/calibration primitives; text emitters remain in
single_diode for backwards-compatible synthesis APIs.
"""
from __future__ import annotations

import math
from pvsyst_auto.components.cis import CISSynthesisBlocked, _diagnose_cis_fit
from typing import Any

from pvsyst_auto.components._physics_calib import (
    calibrate_low_light_200_rserie,
    calibrate_mu_gamma_for_pmp,
    emit_user_iam_profile,
    fit_single_diode_iec61853_lm,
    resolve_ond_thermal_derating,
    validate_btr_curve,
)
from pvsyst_auto.validation import pos_finite as _pos_finite
from pvsyst_auto.validation import SYNTH_VERSION

# Boltzmann constant * 298.15 K / elementary charge (thermal voltage at 25 degC STC)
_VT_25C = 1.380649e-23 * 298.15 / 1.602176634e-19
_VALID_TECHNOLS = ("mtSiMono", "mtSiPoly", "mtCdTe", "mtCIS", "mtSiAmor", "mtSiThin", "mtGaAs")
_VALID_CELL_TECHNOLOGIES = ("auto", "perc", "topcon", "hjt", "ibc", "cdte")
_VALID_IAM_PRESETS = ("auto", "fresnel_ar", "ashrae_ar", "fresnel_normal", "ashrae_std", "none")
# Technology-calibrated PVsyst single-diode ideality factor windows: (target, min, max)
_CELL_TECH_GAMMA_WINDOWS: dict[str, tuple[float, float, float]] = {
    "topcon": (1.01, 0.98, 1.05),
    "hjt":    (0.98, 0.95, 1.02),
    "ibc":    (1.00, 0.96, 1.04),
    "perc":   (1.04, 1.00, 1.08),
    "cdte":   (1.25, 0.95, 1.45),
}
_FRESNEL_AR_POINTS: tuple[tuple[float, float], ...] = (
    (0.0, 1.00000), (30.0, 0.99896), (50.0, 0.98727), (60.0, 0.96252),
    (70.0, 0.89160), (75.0, 0.81433), (80.0, 0.67885), (85.0, 0.43754), (90.0, 0.00000),
)
_FRESNEL_NORMAL_POINTS: tuple[tuple[float, float], ...] = (
    (0.0, 1.00000), (30.0, 0.99807), (50.0, 0.98090), (60.0, 0.94774),
    (70.0, 0.86173), (75.0, 0.77559), (80.0, 0.63554), (85.0, 0.40254), (90.0, 0.00000),
)
_LI_CHEM_DEFAULTS = {
    "LFP": {
        "batt_technol": "Li_LFP", "v_nom_cell": 3.20, "v_half_soc": 3.30, "alpha_soc": 0.16,
        "v_max_charge_cell": 3.60, "v_min_discharge_cell": 2.80, "coulombic_eff": 0.985,
        "cycle_life_80dod": 6000, "lifetime_years_20c": 15.0, "ir_drop_i10_mv": 16.0,
    },
    "NMC": {
        "batt_technol": "Li_NMC", "v_nom_cell": 3.65, "v_half_soc": 3.70, "alpha_soc": 0.70,
        "v_max_charge_cell": 4.15, "v_min_discharge_cell": 3.00, "coulombic_eff": 0.980,
        "cycle_life_80dod": 3500, "lifetime_years_20c": 12.0, "ir_drop_i10_mv": 18.0,
    },
}


def _int_range(value: Any, name: str, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{name} must be an integer in {lo}..{hi}")
    return value


def _component_commercial_header(
    obj_type: str, *, manufacturer: str, model: str, source_note: str, flags: str,
    width_m: float, height_m: float, depth_m: float, weight_kg: float,
) -> list[str]:
    return [
        f"PVObject_={obj_type}",
        f"  Comment={manufacturer}\t{model}\t{source_note}",
        f"  Version={SYNTH_VERSION}",
        f"  Flags={flags}",
        "  PVObject_Commercial=pvCommercial",
        "    Flags=$0041",
        f"    Manufacturer={manufacturer}",
        f"    Model={model}",
        f"    DataSource={source_note}",
        f"    Width={width_m:.3f}",
        f"    Height={height_m:.3f}",
        f"    Depth={depth_m:.3f}",
        f"    Weight={weight_kg:.2f}",
        "  End of PVObject pvCommercial",
    ]


def _solve_rs_for_gamma(
    *, voc: float, isc: float, vmp: float, imp: float, r_sh: float, a_mod: float
) -> tuple[float, float, float] | None:
    """Solve RSerie > 0 for a given modified ideality voltage a_mod = Gamma * Ns * Vt."""
    exp_voc = math.exp(min(voc / a_mod, 700.0))
    if exp_voc <= 1.0 + 1e-12 or isc <= voc / r_sh:
        return None
    i_0 = (isc - voc / r_sh) / (exp_voc - 1.0)
    if i_0 <= 0.0 or not math.isfinite(i_0):
        return None
    rs_max = max(1e-4, 0.95 * (voc - vmp) / imp)

    def residual(rs: float) -> float:
        i_l = isc * (1.0 + rs / r_sh)
        arg = (vmp + imp * rs) / a_mod
        return -1e30 if arg > 700.0 else i_l - i_0 * (math.exp(arg) - 1.0) - (vmp + imp * rs) / r_sh - imp

    if residual(0.0) < 0.0 or residual(rs_max) > 0.0:
        return None
    lo, hi = 0.0, rs_max
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if residual(mid) > 0.0 else (lo, mid)
        if hi - lo < 1e-9:
            break
    rs = 0.5 * (lo + hi)
    return rs, isc * (1.0 + rs / r_sh), i_0


def infer_cell_technology(
    *, model: str = "", technol: str = "mtSiMono",
    mu_pmp_pct_per_c: float | None = None, bifaciality_factor: float | None = None,
) -> tuple[str, str]:
    """Infer PV cell technology (perc/topcon/hjt/ibc/cdte) for Gamma anchor calibration."""
    if technol == "mtCdTe":
        return "cdte", "technol=mtCdTe"
    if technol == "mtCIS":
        return "cis", "technol=mtCIS"
    if technol != "mtSiMono":
        return "perc", f"technol={technol}"
    low = (model or "").lower()
    if any(k in low for k in ("hjt", "heterojunction")) or (" hit" in low) or low.startswith("hit"):
        return "hjt", "model_keyword"
    if any(k in low for k in ("ibc", "hpbc", "abc", "hi-mo x6", "hi-mo 9", "himo x6", "himo 9", "back contact")):
        return "ibc", "model_keyword"
    if any(k in low for k in ("topcon", "n-type", "ntype", "tiger neo", "vertex n", "hi-mo 7", "himo 7", "deepblue 4", "astro n")):
        return "topcon", "model_keyword"
    if any(k in low for k in ("perc", "p-type", "ptype")):
        return "perc", "model_keyword"
    if mu_pmp_pct_per_c is not None and abs(mu_pmp_pct_per_c) <= 0.27:
        return "hjt", "muPmpReq<=0.27"
    if (mu_pmp_pct_per_c is not None and abs(mu_pmp_pct_per_c) <= 0.31) or (
        bifaciality_factor is not None and bifaciality_factor >= 0.78
    ):
        return "topcon", "n_type_signature"
    return "perc", "default_mono_si"


def _emit_pan_iam_lines(iam_preset: str, technol: str) -> tuple[list[str], str, str | None]:
    """Build PVsyst 8.1.7 PVObject_IAM=pvIAM lines for a .PAN module."""
    preset = str(iam_preset or "auto").strip().lower()
    if preset not in _VALID_IAM_PRESETS:
        raise ValueError(f"iam_preset must be one of: {', '.join(_VALID_IAM_PRESETS)}")
    resolved = ("fresnel_ar" if technol in ("mtSiMono", "mtSiPoly") else "ashrae_std") if preset == "auto" else preset
    if resolved == "none":
        return [], "none", None
    if resolved in ("ashrae_ar", "ashrae_std"):
        b0 = 0.040 if resolved == "ashrae_ar" else 0.050
        return [
            "  PVObject_IAM=pvIAM",
            "    Flags=$00",
            "    IAMMode=Ashrae",
            f"    B0_IAM={b0:.3f}",
            "  End of PVObject pvIAM",
        ], resolved, "Ashrae"
    is_ar = resolved == "fresnel_ar"
    pts = _FRESNEL_AR_POINTS if is_ar else _FRESNEL_NORMAL_POINTS
    mode = "FresnelAR" if is_ar else "FresnelSmooth"
    return [
        "  PVObject_IAM=pvIAM",
        "    Flags=$00",
        f"    IAMMode={mode}",
        "    N_Glass=1.526",
        "    N_EVA=1.490",
        f"    N_ARCoating={'1.290' if is_ar else '1.000'}",
        "    DGlass=4.00",
        f"    DArCoating={'0.100' if is_ar else '0.000'}",
        "    IAMProfile=TCubicProfile",
        "      NPtsMax=9",
        "      NPtsEff=9",
        "      LastCompile=$B18D",
        "      Mode=3",
        *(f"      Point_{i}={ang:.1f},{fac:.5f}" for i, (ang, fac) in enumerate(pts, 1)),
        "    End of TCubicProfile",
        "  End of PVObject pvIAM",
    ], resolved, mode


def derive_single_diode_parameters(
    *, voc: float, isc: float, vmp: float, imp: float, n_cells_s: int,
    r_shunt: float | None = None, cell_technology: str | None = None,
) -> dict[str, Any]:
    """Derive physically consistent PVsyst single-diode parameters from STC datasheet values.

    When ``cell_technology`` is provided (e.g. ``topcon``, ``hjt``, ``ibc``, ``perc``),
    constrains Gamma to the technology-calibrated PVsyst window and jointly balances
    RShunt and RSerie to minimize MPP slope error and keep low-light accuracy tight.
    """
    voc = _pos_finite(voc, "Voc")
    isc = _pos_finite(isc, "ISC")
    vmp = _pos_finite(vmp, "Vmp")
    imp = _pos_finite(imp, "Imp")
    n_cells_s = _int_range(n_cells_s, "NCelS", 1, 500)
    if vmp >= voc or imp >= isc:
        raise ValueError("Require Vmp < Voc and Imp < ISC at STC")
    tech_key = (cell_technology or "").strip().lower()
    if tech_key == "auto":
        tech_key = ""
    if tech_key and tech_key not in _CELL_TECH_GAMMA_WINDOWS:
        raise ValueError(f"cell_technology must be one of: {', '.join(_VALID_CELL_TECHNOLOGIES)}")
    if r_shunt is not None:
        r_sh_base = _pos_finite(r_shunt, "RShunt")
    elif tech_key == "cdte":
        # Thin-film CdTe modules have lower parallel resistance relative to Vmp/(Isc-Imp) than c-Si.
        r_sh_base = max(250.0, min(1200.0, 2.3 * vmp / max(isc - imp, 1e-4)))
    else:
        r_sh_base = max(300.0, min(1500.0, vmp / max(0.06 * (isc - imp), 1e-4)))
    vt_mod = n_cells_s * _VT_25C
    window = _CELL_TECH_GAMMA_WINDOWS.get(tech_key)

    def _eval_grid(gammas, *, target_g: float | None = None):
        best_cand = None
        for g in gammas:
            a_mod = g * vt_mod
            solved = _solve_rs_for_gamma(voc=voc, isc=isc, vmp=vmp, imp=imp, r_sh=r_sh_base, a_mod=a_mod)
            if solved is None or solved[0] <= 0.005:
                continue
            rs, _, i_0 = solved
            g_d = (i_0 / a_mod) * math.exp(min((vmp + imp * rs) / a_mod, 700.0)) + (1.0 / r_sh_base)
            dp_dv = abs(imp - vmp * g_d / (1.0 + rs * g_d))
            # For calibrated silicon technologies, anchor Gamma tightly to the PVsyst target
            # rather than letting dP/dV=0 drift Gamma up and degrade 200 W/m2 low-light accuracy.
            # For thin-film CdTe, prioritize STC MPP zero-slope accuracy inside the [0.95, 1.45] window
            # so low-fill-factor I-V curves remain physically valid in native PVsyst simulations.
            if target_g is None:
                score = dp_dv
            elif tech_key == "cdte":
                score = (dp_dv / max(imp, 1e-6)) * 10.0 + abs(g - target_g) * 0.5
            else:
                score = abs(g - target_g) * 100.0 + (dp_dv / max(imp, 1e-6))
            if best_cand is None or score < best_cand[0]:
                best_cand = (score, dp_dv, g, rs, i_0, r_sh_base)
        return best_cand

    gamma_window_fallback = False
    best = None
    if window is not None:
        g_target, g_lo, g_hi = window
        steps = max(20, int(round((g_hi - g_lo) / 0.002)))
        best = _eval_grid((g_lo + (g_hi - g_lo) * (i / steps) for i in range(steps + 1)), target_g=g_target)
        if best is not None:
            lo_r, hi_r = max(g_lo, best[2] - 0.004), min(g_hi, best[2] + 0.004)
            refined = _eval_grid((lo_r + (hi_r - lo_r) * (k / 24.0) for k in range(25)), target_g=g_target)
            if refined is not None and refined[0] < best[0]:
                best = refined
        else:
            gamma_window_fallback = True

    if best is None:
        best = _eval_grid(0.88 + i * 0.005 for i in range(115))
        if best is not None:
            lo_g, hi_g = max(0.85, best[2] - 0.006), min(1.50, best[2] + 0.006)
            refined = _eval_grid(lo_g + (hi_g - lo_g) * (k / 24.0) for k in range(25))
            if refined is not None and refined[0] < best[0]:
                best = refined

    used_fallback = best is None
    if used_fallback:
        r_sh = r_sh_base
        gamma = window[0] if window is not None else 1.05
        rs = max(0.05, min(0.5, 0.25 * (voc - vmp) / imp))
        a_mod = gamma * vt_mod
        i_0 = (isc - voc / r_sh) / max(math.exp(min(voc / a_mod, 700.0)) - 1.0, 1.0)
        g_d = (i_0 / a_mod) * math.exp(min((vmp + imp * rs) / a_mod, 700.0)) + (1.0 / r_sh)
        dp_dv = abs(imp - vmp * g_d / (1.0 + rs * g_d))
    else:
        _, dp_dv, gamma, rs, i_0, r_sh = best

    return {
        "RShunt": round(r_sh, 2), "Rp_0": round(r_sh * 4.0, 1), "Rp_Exp": 5.50,
        "RSerie": round(rs, 4), "Gamma": round(gamma, 4), "muGamma": -0.0004,
        "I0Ref_A": i_0, "mpp_slope_residual_a": round(dp_dv, 6), "fallback": used_fallback,
        "cell_technology": tech_key or None,
        "gamma_target_window": [window[1], window[2]] if window is not None else None,
        "gamma_window_fallback": gamma_window_fallback,
    }



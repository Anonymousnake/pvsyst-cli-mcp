"""Zero-template datasheet synthesizer for PVsyst 8.1.7 .PAN (single-diode) and .OND files.

Derives physically consistent single-diode parameters (RShunt, Rp_0, RSerie, Gamma, muGamma)
directly from commercial module STC & temperature-coefficient datasheet values, and builds
valid Mode-1 efficiency curves (ProfilPIO) for string/central inverters.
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
    r_sh_base = (_pos_finite(r_shunt, "RShunt") if r_shunt is not None
                 else max(300.0, min(1500.0, vmp / max(0.06 * (isc - imp), 1e-4))))
    vt_mod = n_cells_s * _VT_25C

    tech_key = (cell_technology or "").strip().lower()
    if tech_key == "auto":
        tech_key = ""
    if tech_key and tech_key not in _CELL_TECH_GAMMA_WINDOWS:
        raise ValueError(f"cell_technology must be one of: {', '.join(_VALID_CELL_TECHNOLOGIES)}")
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
            # For calibrated cell technologies, anchor Gamma tightly to the PVsyst target
            # (within [g_lo, g_hi]) rather than letting dP/dV=0 drift Gamma up to ~1.18 and
            # degrade 200 W/m2 low-light accuracy.
            score = (abs(g - target_g) * 100.0 + (dp_dv / max(imp, 1e-6))) if target_g is not None else dp_dv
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


from pvsyst_auto.components._single_diode_matrix import evaluate_single_diode_matrix  # noqa: E402,F401


def synthesize_pan_from_datasheet(
    *, manufacturer: str, model: str, pnom_w: float, isc_a: float, voc_v: float,
    imp_a: float, vmp_v: float, width_m: float, height_m: float, depth_m: float = 0.035,
    weight_kg: float = 28.0, n_cells_s: int | None = None, n_cells_p: int = 2, n_diode: int = 3,
    technol: str = "mtSiMono", mu_isc_ma_per_c: float | None = None,
    mu_voc_mv_per_c: float | None = None, mu_pmp_pct_per_c: float | None = None,
    bifaciality_factor: float | None = None, vmax_iec_v: float = 1500.0,
    vmax_ul_v: float = 1500.0, cell_technology: str = "auto", iam_preset: str = "auto",
    iam_profile_points: list[tuple[float, float]] | list[list[float]] | None = None,
    low_light_200_rel_eff_pct: float | None = None,
    calibrate_mu_gamma: bool = False,
    iec61853_matrix: list[Any] | None = None,
    source_note: str = "Zero-template datasheet synthesis",
) -> tuple[str, dict[str, Any]]:
    """Generate complete PVsyst 8.1.7 UTF-8 CRLF .PAN text from datasheet electrical specs."""
    if technol not in _VALID_TECHNOLS:
        raise ValueError(f"technol must be one of: {', '.join(_VALID_TECHNOLS)}")
    if technol == "mtCIS":
        raise CISSynthesisBlocked(_diagnose_cis_fit(
            pnom=pnom_w, voc=voc_v, isc=isc_a, vmp=vmp_v, imp=imp_a, n_cells_s=n_cells_s,
            low_light_target=low_light_200_rel_eff_pct,
            temperature_coefficients={"mu_isc_ma_per_c": mu_isc_ma_per_c, "mu_voc_mv_per_c": mu_voc_mv_per_c,
                                      "mu_pmp_pct_per_c": mu_pmp_pct_per_c},
        ))
    n_cells_s = 72 if n_cells_s is None else n_cells_s
    mu_pmp_pct_per_c = -0.32 if mu_pmp_pct_per_c is None else mu_pmp_pct_per_c
    pnom_w, isc_a, voc_v, imp_a, vmp_v, width_m, height_m, depth_m, weight_kg, vmax_iec_v, vmax_ul_v = (
        _pos_finite(v, k) for v, k in (
            (pnom_w, "PNom"), (isc_a, "ISC"), (voc_v, "Voc"), (imp_a, "Imp"), (vmp_v, "Vmp"),
            (width_m, "Width"), (height_m, "Height"), (depth_m, "Depth"), (weight_kg, "Weight"),
            (vmax_iec_v, "VMaxIEC"), (vmax_ul_v, "VMaxUL"),
        )
    )
    n_cells_s = _int_range(n_cells_s, "NCelS", 1, 500)
    n_cells_p = _int_range(n_cells_p, "NCelP", 1, 16)
    n_diode = _int_range(n_diode, "NDiode", 1, 12)
    if bifaciality_factor is not None:
        bifaciality_factor = _pos_finite(bifaciality_factor, "BifacialityFactor", allow_zero=True)
        if bifaciality_factor > 1.0:
            raise ValueError("BifacialityFactor must be in [0, 1]")

    if mu_isc_ma_per_c is not None and (isinstance(mu_isc_ma_per_c, bool) or not math.isfinite(float(mu_isc_ma_per_c))):
        raise ValueError("mu_isc_ma_per_c must be a finite number")
    if mu_voc_mv_per_c is not None and (isinstance(mu_voc_mv_per_c, bool) or not math.isfinite(float(mu_voc_mv_per_c))):
        raise ValueError("mu_voc_mv_per_c must be a finite number")
    eff_mu_isc = float(mu_isc_ma_per_c) if mu_isc_ma_per_c is not None else round(isc_a * 0.00045 * 1000.0, 2)
    eff_mu_voc = float(mu_voc_mv_per_c) if mu_voc_mv_per_c is not None else round(-0.0026 * voc_v * 1000.0, 2)
    eff_mu_pmp = float(mu_pmp_pct_per_c)
    if not math.isfinite(eff_mu_pmp) or not -1.0 <= eff_mu_pmp <= -0.05:
        raise ValueError("muPmpReq must be in [-1.0, -0.05] %/degC")

    raw_tech = str(cell_technology or "auto").strip().lower()
    if raw_tech not in _VALID_CELL_TECHNOLOGIES:
        raise ValueError(f"cell_technology must be one of: {', '.join(_VALID_CELL_TECHNOLOGIES)}")
    if raw_tech == "auto":
        resolved_tech, tech_source = infer_cell_technology(
            model=model, technol=technol, mu_pmp_pct_per_c=eff_mu_pmp, bifaciality_factor=bifaciality_factor,
        )
    else:
        resolved_tech, tech_source = raw_tech, "explicit"

    diode = derive_single_diode_parameters(
        voc=voc_v, isc=isc_a, vmp=vmp_v, imp=imp_a, n_cells_s=n_cells_s, cell_technology=resolved_tech,
    )
    low_light_meta: dict[str, Any] | None = None
    if low_light_200_rel_eff_pct is not None:
        if isinstance(low_light_200_rel_eff_pct, bool):
            raise ValueError("low_light_200_rel_eff_pct must be a finite number, not bool")
        ll = calibrate_low_light_200_rserie(
            target_rel_eff_200_pct=float(low_light_200_rel_eff_pct),
            voc=voc_v, isc=isc_a, vmp=vmp_v, imp=imp_a, n_cells_s=n_cells_s,
            r_sh=diode["RShunt"], rp_0=diode["Rp_0"], rp_exp=diode["Rp_Exp"],
            mu_isc_a_per_c=eff_mu_isc / 1000.0, solve_rs_fn=_solve_rs_for_gamma, vt_25c=_VT_25C,
        )
        if ll is not None:
            diode["Gamma"] = ll["Gamma"]
            diode["RSerie"] = ll["RSerie"]
            diode["I0Ref_A"] = ll["I0Ref_A"]
            low_light_meta = {
                "target_rel_eff_200_pct": float(low_light_200_rel_eff_pct),
                "simulated_rel_eff_200_pct": ll["low_light_200_rel_eff_sim_pct"],
                "residual_pct": ll["low_light_200_residual_pct"],
            }
    mu_gamma_sim_pmp: float | None = None
    if calibrate_mu_gamma:
        mg_val, mu_gamma_sim_pmp = calibrate_mu_gamma_for_pmp(
            target_mu_pmp_pct_per_c=eff_mu_pmp,
            voc=voc_v, isc=isc_a, n_cells_s=n_cells_s,
            gamma_ref=diode["Gamma"], rs=diode["RSerie"], r_sh=diode["RShunt"],
            rp_0=diode["Rp_0"], rp_exp=diode["Rp_Exp"], i_0_ref=diode["I0Ref_A"],
            mu_isc_a_per_c=eff_mu_isc / 1000.0,
        )
        diode["muGamma"] = mg_val
    iec61853_meta: dict[str, Any] | None = None
    if iec61853_matrix is not None:
        if low_light_200_rel_eff_pct is not None or calibrate_mu_gamma:
            raise ValueError(
                "iec61853_matrix jointly fits (RSerie, RShunt, Gamma, muGamma) and cannot be combined with "
                "single-point low_light_200_rel_eff_pct or calibrate_mu_gamma"
            )
        lm = fit_single_diode_iec61853_lm(
            voc_stc=voc_v, isc_stc=isc_a, vmp_stc=vmp_v, imp_stc=imp_a, n_cells_s=n_cells_s,
            mu_isc_a_per_c=eff_mu_isc / 1000.0, iec61853_matrix=iec61853_matrix,
            mu_pmp_pct_per_c=eff_mu_pmp, r_sh_init=diode["RShunt"], gamma_init=diode["Gamma"],
            rs_init=diode["RSerie"], mu_gamma_init=diode["muGamma"], rp_exp=diode["Rp_Exp"],
        )
        if not lm["converged"] or lm["rmse_pct"] > 5.0 or abs(lm["stc_pmp_err_pct"]) > 2.5:
            raise ValueError(
                f"IEC 61853 LM fit failed quality gate (converged={lm['converged']}, "
                f"rmse={lm['rmse_pct']:.3f}%, stc_err={lm['stc_pmp_err_pct']:.3f}%): "
                "matrix operating points are physically inconsistent with the STC datasheet"
            )
        for k in ("RSerie", "RShunt", "Rp_0", "Rp_Exp", "Gamma", "muGamma", "I0Ref_A"):
            diode[k] = lm[k]
        iec61853_meta = {
            k: lm[k] for k in ("rmse_pct", "max_abs_err_pct", "stc_pmp_err_pct", "iterations", "converged", "points_fitted", "per_point_errors_pct", "backend")
        }
    if iam_profile_points is not None:
        iam_lines = emit_user_iam_profile(iam_profile_points)
        resolved_iam_preset, iam_mode = "user_profile", "UserProfile"
    else:
        iam_lines, resolved_iam_preset, iam_mode = _emit_pan_iam_lines(iam_preset, technol)
    is_bifi = bifaciality_factor is not None and bifaciality_factor > 0.0
    flags = "$00800000" if is_bifi else "$00"
    lines = [
        *_component_commercial_header("pvModule", manufacturer=manufacturer, model=model, source_note=source_note,
                                      flags=flags, width_m=width_m, height_m=height_m, depth_m=depth_m, weight_kg=weight_kg),
        f"  Technol={technol}", f"  NCelS={n_cells_s}", f"  NCelP={n_cells_p}", f"  NDiode={n_diode}",
        f"  SubModuleLayout={'slTwinHalfCells' if n_cells_p >= 2 else 'slInLength'}",
        f"  PNom={pnom_w:.1f}", "  PNomTolLow=0.0", "  PNomTolUp=3.0",
        *(["  BifacialityFactor=" + f"{bifaciality_factor:.3f}"] if is_bifi else []),
        f"  LargApp={width_m:.3f}", f"  LongApp={height_m:.3f}", "  GRef=1000", "  TRef=25", "  Absorb=0.90",
        f"  ISC={isc_a:.3f}", f"  Voc={voc_v:.2f}", f"  Imp={imp_a:.3f}", f"  Vmp={vmp_v:.2f}",
        f"  MuISC={eff_mu_isc:.2f}", f"  muVocSpec={eff_mu_voc:.2f}", f"  muPmpReq={eff_mu_pmp:.3f}",
        f"  RShunt={diode['RShunt']:.2f}", f"  Rp_0={diode['Rp_0']:.1f}", f"  Rp_Exp={diode['Rp_Exp']:.2f}",
        f"  RSerie={diode['RSerie']:.4f}", f"  Gamma={diode['Gamma']:.4f}", f"  muGamma={diode['muGamma']:.5f}",
        f"  VMaxIEC={int(round(vmax_iec_v))}", f"  VMaxUL={int(round(vmax_ul_v))}",
        *iam_lines,
        "End of PVObject pvModule",
    ]
    return "\r\n".join(lines) + "\r\n", {
        "single_diode": diode, "bifacial": is_bifi, "flags": flags,
        "mu_isc_ma_per_c": eff_mu_isc, "mu_voc_mv_per_c": eff_mu_voc, "mu_pmp_pct_per_c": eff_mu_pmp,
        "cell_technology": resolved_tech, "cell_technology_source": tech_source,
        "iam_preset": resolved_iam_preset, "iam_mode": iam_mode,
        **({"low_light_calibration": low_light_meta} if low_light_meta is not None else {}),
        **({"mu_gamma_calibrated_pmp_pct_per_c": mu_gamma_sim_pmp} if mu_gamma_sim_pmp is not None else {}),
        **({"iec61853_lm_fit": iec61853_meta} if iec61853_meta is not None else {}),
    }


def _build_ond_curve_points(*, pnom_w: float, p_seuil: float, effic_max_pct: float, effic_euro_pct: float) -> list[tuple[int, int]]:
    """Build a strictly monotonic 8-point Mode-1 P_out(P_in) efficiency profile in W."""
    eta_max = effic_max_pct / 100.0
    eta_delta = max(0.001, (effic_max_pct - effic_euro_pct) / 100.0)
    floor_scale = min(1.0, eta_max / 0.98)
    fracs_and_etas = tuple(
        (frac, min(eta_max, max(floor * floor_scale, eta_max - drop * eta_delta)))
        for frac, floor, drop in ((0.03, 0.85, 4.5), (0.05, 0.88, 3.0), (0.10, 0.92, 1.6),
                                  (0.20, 0.94, 0.6), (0.30, 0.95, 0.2), (0.50, 0.98, 0.0), (1.00, 0.94, 0.4))
    )
    p0 = int(round(p_seuil))
    points: list[tuple[int, int]] = [(p0, 0)]
    base_p_in_max = max(p0 + len(fracs_and_etas), int(round(pnom_w / fracs_and_etas[-1][1])))
    use_shifted = base_p_in_max * fracs_and_etas[0][0] <= p0 + 1
    p_in_max = (
        max(p0 + len(fracs_and_etas), int(math.ceil(p0 + pnom_w / fracs_and_etas[-1][1])))
        if use_shifted
        else base_p_in_max
    )
    span = max(len(fracs_and_etas), p_in_max - p0)
    for frac, eta in fracs_and_etas:
        raw_in = int(round(p0 + span * frac)) if use_shifted else int(round(p_in_max * frac))
        p_in = max(points[-1][0] + 1, raw_in)
        net_cap = max(1, int(math.floor((p_in - p0) * eta_max + 1e-9)))
        eff_cap = min(p_in, int(math.floor(p_in * eta_max + 1e-9)))
        if use_shifted:
            target_out = min(eff_cap, net_cap, int(round((p_in - p0) * eta)))
        else:
            target_out = min(eff_cap, int(round(p_in * eta)))
            if p_in < p0 * 5:
                target_out = min(target_out, net_cap)
        points.append((p_in, max(points[-1][1] + 1, min(eff_cap, target_out))))
    return points


def _emit_cubic_profile(name: str, points: list[tuple[float, float]] | list[list[float]], *, indent: str = "    ") -> list[str]:
    n_pts = len(points)
    n_max = max(11, n_pts)
    return [
        f"{indent}{name}=TCubicProfile", f"{indent}  NPtsMax={n_max}", f"{indent}  NPtsEff={n_pts}",
        f"{indent}  LastCompile=$008D", f"{indent}  Mode=1",
        *(f"{indent}  Point_{i}={xv:.17g},{yv:.17g}" for i, (xv, yv) in enumerate(points, 1)),
        *(f"{indent}  Point_{i}=0,0" for i in range(n_pts + 1, n_max + 1)),
        f"{indent}End of TCubicProfile",
    ]


def synthesize_ond_from_datasheet(
    *, manufacturer: str, model: str, pnom_ac_kw: float, pmax_ac_kw: float | None = None,
    vmpp_min_v: float, vmpp_max_v: float, vabs_max_v: float, effic_max_pct: float = 98.5,
    effic_euro_pct: float | None = None, vout_ac_v: float | None = None, phases: int = 3,
    nb_mppt: int = 2, nb_inputs: int | None = None, idc_max_a: float = 0.0,
    p_seuil_w: float | None = None, night_loss_w: float | None = None,
    width_m: float = 0.70, height_m: float = 0.65, depth_m: float = 0.35, weight_kg: float = 75.0,
    three_voltage_voltages: tuple[float, float, float] | list[float] | None = None,
    three_voltage_effic_max: tuple[float, float, float] | list[float] | None = None,
    three_voltage_effic_euro: tuple[float, float, float] | list[float] | None = None,
    three_voltage_curves: dict[str, list[list[float]]] | None = None,
    thermal_derating: dict[str, Any] | None = None,
    source_note: str = "Zero-template datasheet synthesis",
) -> tuple[str, dict[str, Any]]:
    """Generate complete PVsyst 8.1.7 UTF-8 CRLF .OND text (single-voltage or 3-voltage Mode-1 ProfilPIO)."""
    pnom_ac_kw = _pos_finite(pnom_ac_kw, "PNomConv")
    pmax_ac_kw = _pos_finite(pmax_ac_kw, "PMaxOUT") if pmax_ac_kw is not None else pnom_ac_kw
    if pmax_ac_kw < pnom_ac_kw:
        raise ValueError("Require PMaxOUT >= PNomConv")
    vmpp_min_v, vmpp_max_v, vabs_max_v = _pos_finite(vmpp_min_v, "VMppMin"), _pos_finite(vmpp_max_v, "VMPPMax"), _pos_finite(vabs_max_v, "VAbsMax")
    if not (vmpp_min_v < vmpp_max_v <= vabs_max_v):
        raise ValueError("Require VMppMin < VMPPMax <= VAbsMax")
    effic_max_pct = _pos_finite(effic_max_pct, "EfficMax")
    if not 50.0 <= effic_max_pct <= 99.8:
        raise ValueError("EfficMax must be in [50.0, 99.8] %")
    eff_euro = _pos_finite(effic_euro_pct, "EfficEuro") if effic_euro_pct is not None else round(effic_max_pct - 0.3, 2)
    if eff_euro > effic_max_pct:
        raise ValueError("Require EfficEuro <= EfficMax")
    nb_mppt = _int_range(nb_mppt, "NbMPPT", 1, 64)
    eff_inputs = _int_range(nb_inputs if nb_inputs is not None else nb_mppt * 2, "NbInputs", nb_mppt, 256)
    idc_max_a = _pos_finite(idc_max_a, "IDCMax", allow_zero=True)
    if type(phases) is not int or phases not in (1, 3):
        raise ValueError("phases must be 1 (single-phase) or 3 (three-phase)")
    v_out = _pos_finite(vout_ac_v, "VOutConv") if vout_ac_v is not None else (
        230.0 if phases == 1 else (800.0 if pnom_ac_kw >= 100.0 else 400.0)
    )

    is_3v = any(x is not None for x in (three_voltage_voltages, three_voltage_effic_max, three_voltage_effic_euro, three_voltage_curves))
    v_tri = emax_tri = eeuro_tri = None
    v_curves: dict[str, list[tuple[float, float]]] = {}
    pnom_w = pnom_ac_kw * 1000.0
    p_seuil = (
        _pos_finite(p_seuil_w, "PSeuil")
        if p_seuil_w is not None
        else round(max(5.0, 0.005 * pnom_w), 2)
    )
    if p_seuil >= pnom_w * 0.25:
        raise ValueError("PSeuil must be less than 25% of PNomConv")
    points = _build_ond_curve_points(pnom_w=pnom_w, p_seuil=p_seuil, effic_max_pct=effic_max_pct, effic_euro_pct=eff_euro)

    if is_3v:
        if three_voltage_voltages is None or len(three_voltage_voltages) != 3:
            raise ValueError("three_voltage_voltages must provide exactly 3 voltages [VMin, VNom, VMax]")
        v1, v2, v3 = (_pos_finite(v, f"VNomEff[{i}]") for i, v in enumerate(three_voltage_voltages))
        if not (v1 < v2 < v3):
            raise ValueError("three_voltage_voltages must be strictly increasing (VMin < VNom < VMax)")
        if v1 < vmpp_min_v or v3 > vabs_max_v:
            raise ValueError("three_voltage_voltages must lie within [VMppMin, VAbsMax]")
        v_tri = (v1, v2, v3)
        if three_voltage_effic_max is not None:
            if len(three_voltage_effic_max) != 3:
                raise ValueError("three_voltage_effic_max must contain 3 percentages")
            emax_tri = tuple(_pos_finite(e, f"EfficMaxV[{i}]") for i, e in enumerate(three_voltage_effic_max))
            if any(not 50.0 <= e <= 99.8 for e in emax_tri):
                raise ValueError("three_voltage_effic_max values must be in [50.0, 99.8] %")
        else:
            emax_tri = (round(max(50.0, effic_max_pct - 0.35), 2), round(effic_max_pct, 2), round(max(50.0, effic_max_pct - 0.45), 2))
        if three_voltage_effic_euro is not None:
            if len(three_voltage_effic_euro) != 3:
                raise ValueError("three_voltage_effic_euro must contain 3 percentages")
            eeuro_tri = tuple(_pos_finite(e, f"EfficEuroV[{i}]") for i, e in enumerate(three_voltage_effic_euro))
            if any(eeuro_tri[i] > emax_tri[i] for i in range(3)):
                raise ValueError("Each EfficEuroV must be <= corresponding EfficMaxV")
        else:
            delta_nom = max(0.1, effic_max_pct - eff_euro)
            eeuro_tri = tuple(round(max(50.0, emax_tri[i] - delta_nom), 2) for i in range(3))

        for idx_v, tag in enumerate(("ProfilPIOV1", "ProfilPIOV2", "ProfilPIOV3")):
            if three_voltage_curves and tag in three_voltage_curves:
                pts_in = three_voltage_curves[tag]
                if not isinstance(pts_in, list) or not 4 <= len(pts_in) <= 11:
                    raise ValueError(f"{tag} requires 4..11 [p_in, p_out] points")
                parsed_pts: list[tuple[float, float]] = []
                for p_i, pt in enumerate(pts_in):
                    if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                        raise ValueError(f"{tag}[{p_i}] must be a [p_in, p_out] pair")
                    pin = _pos_finite(pt[0], f"{tag}[{p_i}][0]")
                    pout = _pos_finite(pt[1], f"{tag}[{p_i}][1]", allow_zero=True)
                    if pout > pin + 1e-6:
                        raise ValueError(f"{tag}[{p_i}] p_out ({pout}) cannot exceed p_in ({pin})")
                    if pin > 0 and (pout / pin) * 100.0 > emax_tri[idx_v] + 0.05:
                        raise ValueError(f"{tag}[{p_i}] efficiency exceeds declared EfficMaxV[{idx_v}] ({emax_tri[idx_v]}%)")
                    if pin + 1e-6 < p_seuil and pout > 0:
                        raise ValueError(f"{tag}[{p_i}] positive output ({pout} W) below PSeuil ({p_seuil} W)")
                    if parsed_pts:
                        if pin <= parsed_pts[-1][0]:
                            raise ValueError(f"{tag}[{p_i}] p_in must be strictly increasing")
                        if pout < parsed_pts[-1][1]:
                            raise ValueError(f"{tag}[{p_i}] p_out must be non-decreasing")
                    parsed_pts.append((pin, pout))
                if not any(pout > 0 for _, pout in parsed_pts):
                    raise ValueError(f"{tag} must contain positive AC output points above PSeuil")
                if parsed_pts[-1][1] + 1e-6 < pnom_w * 0.5:
                    raise ValueError(
                        f"{tag} peak output ({parsed_pts[-1][1]:.1f} W) is below 50% of PNomConv ({pnom_w:.1f} W)"
                    )
                v_curves[tag] = parsed_pts
            else:
                v_curves[tag] = _build_ond_curve_points(pnom_w=pnom_w, p_seuil=p_seuil, effic_max_pct=emax_tri[idx_v], effic_euro_pct=eeuro_tri[idx_v])
        points = v_curves["ProfilPIOV2"]

    if idc_max_a > 0 and points[-1][0] > (idc_max_a * vmpp_max_v) * 1.005 + 1.0:
        raise ValueError(
            f"Synthesized OND curve peak DC input ({points[-1][0]:.1f} W) exceeds declared DC limit "
            f"IDCMax*VMPPMax ({idc_max_a * vmpp_max_v:.1f} W)"
        )

    pos_pts = [pt for pt in points if pt[0] > 0 and pt[1] > 0]
    p_in_eff_max = float(max(pos_pts, key=lambda pt: pt[1] / pt[0])[0]) if pos_pts else float(points[-1][0])
    i_nom_ac = round(pnom_w / (v_out if phases == 1 else math.sqrt(3.0) * v_out), 3)
    night_loss = (
        _pos_finite(night_loss_w, "Night_Loss", allow_zero=True)
        if night_loss_w is not None
        else round(max(1.0, 0.0001 * pnom_w), 2)
    )
    mono_tri = "Mono" if phases == 1 else "Tri"
    td = resolve_ond_thermal_derating(thermal_derating, pnom_ac_kw=pnom_ac_kw, pmax_ac_kw=pmax_ac_kw)
    base_flags = 0x1560 if is_3v else 0x0570
    combined_flags = base_flags | td["extra_flags"]
    flags_str = f"${combined_flags:08X}" if combined_flags > 0xFFFF else f"${combined_flags:04X}"

    td_lines = [
        f"    TPNom={td['tp_nom_c']:.1f}",
        f"    TPMax={td['tp_max_c']:.1f}",
        f"    TPLim1={td['tp_lim1_c']:.1f}",
    ]
    if td["enabled"]:
        td_lines.extend([
            f"    TPLimAbs={td['tp_lim_abs_c']:.1f}",
            f"    PLim1={td['p_lim1_kw']:.3f}",
            f"    PLimAbs={td['p_lim_abs_kw']:.3f}",
        ])

    lines = [
        *_component_commercial_header("pvGInverter", manufacturer=manufacturer, model=model, source_note=source_note,
                                      flags=flags_str, width_m=width_m, height_m=height_m, depth_m=depth_m, weight_kg=weight_kg),
        "  Transfo=Without", "  Converter=TConverter",
        f"    PNomConv={pnom_ac_kw:.3f}", f"    PMaxOUT={pmax_ac_kw:.3f}", f"    VOutConv={v_out:.1f}",
        f"    VMppMin={vmpp_min_v:.1f}", f"    VMPPMax={vmpp_max_v:.1f}", f"    VAbsMax={vabs_max_v:.1f}",
        f"    PSeuil={p_seuil:.2f}", f"    EfficMax={effic_max_pct:.2f}", f"    EfficEuro={eff_euro:.2f}",
        f"    FResNorm=3.00", "    ModeOper=MPPT", "    CompPMax=Lim", "    CompVMax=Lim", f"    MonoTri={mono_tri}",
        "    ModeAffEnum=Efficf_PIn", "    UnitAffEnum=kW", f"    IDCMax={idc_max_a:.3f}", f"    INomAC={i_nom_ac:.3f}",
        *td_lines, f"    PInEffMax={p_in_eff_max:.3f}",
        f"    PThreshEff={round(p_seuil * 0.5, 2):.2f}", "    HasdefaultPThresh=True",
        *_emit_cubic_profile("ProfilPIO", points),
    ]
    if is_3v and v_tri is not None and emax_tri is not None and eeuro_tri is not None:
        lines.extend([
            f"    VNomEff={v_tri[0]:.1f},{v_tri[1]:.1f},{v_tri[2]:.1f},",
            f"    EfficMaxV={emax_tri[0]:.3f},{emax_tri[1]:.3f},{emax_tri[2]:.3f},",
            f"    EfficEuroV={eeuro_tri[0]:.3f},{eeuro_tri[1]:.3f},{eeuro_tri[2]:.3f},",
            *(ln for tag in ("ProfilPIOV1", "ProfilPIOV2", "ProfilPIOV3") for ln in _emit_cubic_profile(tag, v_curves[tag])),
        ])
    lines.extend([
        "  End of TConverter", f"  NbInputs={eff_inputs}", f"  NbMPPT={nb_mppt}", f"  NbMSInterne={nb_mppt}",
        "  MasterSlave=No_M_S", "  IsolSurvey=Yes", "  DC_Switch=Yes", "  AC_Switch=No",
        "  DiscAdjust=Yes", "  ENS_Protec=Yes", "  MS_Thresh=0.8", f"  Night_Loss={night_loss:.2f}",
        "End of PVObject pvGInverter",
    ])
    return "\r\n".join(lines) + "\r\n", {
        "nb_mppt": nb_mppt, "nb_inputs": eff_inputs, "vout_ac_v": v_out, "curve_points": len(points),
        "three_voltage": is_3v, "flags": flags_str,
        "v_nom_eff": list(v_tri) if v_tri else None,
        "effic_max_v": list(emax_tri) if emax_tri else None,
        "effic_euro_v": list(eeuro_tri) if eeuro_tri else None,
        "thermal_derating": td if td["enabled"] else None,
    }


def _max_btr_cells_per_block(v_cell: float, v_max_charge_cell: float | None = None) -> int:
    """Return conservative PVsystCLI 8.1.7 Category=BatteryModule single-block cell ceiling.

    Verified empirically on PVsystCLI 8.1.7: NMC 23S (85.1 V) / LFP 25S (80.0 V) pass while
    NMC 24S (88.8 V) / LFP 30S (96.0 V) fail with 'The selected battery is in error'.
    Using <= 80.0 V nominal, <= 92.0 V max charge, and <= 25 cells stays safely inside the envelope.
    """
    by_nom = int(math.floor((80.0 + 1e-9) / max(0.5, float(v_cell))))
    by_max = int(math.floor((92.0 + 1e-9) / max(0.5, float(v_max_charge_cell)))) if v_max_charge_cell else 25
    return min(25, max(2, min(by_nom, by_max)))


def _factor_btr_series_cells(
    total_cells: int, v_cell: float = 3.2, v_max_charge_cell: float | None = None
) -> tuple[int, int]:
    """Factor total series cells into (2 <= NCellSerie <= max_per_block, NBlockSerie) for PVsystCLI 8.1.7."""
    max_per_block = _max_btr_cells_per_block(v_cell, v_max_charge_cell)
    if total_cells <= max_per_block:
        return total_cells, 1
    for d in range(max_per_block, 1, -1):
        if total_cells % d == 0:
            return d, total_cells // d
    nearby: list[str] = []
    for delta in range(1, 6):
        for cand in (total_cells - delta, total_cells + delta):
            if cand < 2:
                continue
            for d in range(max_per_block, 1, -1):
                if cand % d == 0:
                    nearby.append(f"{cand}S ({d}x{cand // d})")
                    break
            if len(nearby) >= 2:
                break
        if len(nearby) >= 2:
            break
    hint = f" Nearby factorable counts: {', '.join(nearby)}." if nearby else ""
    raise ValueError(
        f"PVsyst 8.1.7 Category=BatteryModule requires 2 <= NCellSerie <= {max_per_block} "
        f"(<= 80 V nominal/block at {v_cell:.2f} V/cell); total series cells ({total_cells}) has no divisor "
        f"in [2, {max_per_block}].{hint} Alternatively model a single <= {max_per_block}S module and set variant NBattSerie > 1."
    )


def _nearest_factorable_btr_cells(req_vnom: float, v_cell: float, max_per_block: int) -> int | None:
    """Find nearest cleanly factorable series cell count whose realized voltage stays within +/-2% of req_vnom."""
    raw_ns = max(1, int(round(req_vnom / v_cell)))
    if raw_ns <= max_per_block or any(raw_ns % d == 0 for d in range(max_per_block, 1, -1)):
        return raw_ns
    lo = max(2, int(math.ceil((req_vnom * 0.98) / v_cell - 1e-9)))
    hi = min(500, int(math.floor((req_vnom * 1.02) / v_cell + 1e-9)))
    best: tuple[float, int] | None = None
    for cand in range(lo, hi + 1):
        if cand <= max_per_block or any(cand % d == 0 for d in range(max_per_block, 1, -1)):
            err = abs(cand * v_cell - req_vnom)
            if best is None or err < best[0]:
                best = (err, cand)
    return best[1] if best is not None else None


def synthesize_btr_from_datasheet(
    *, manufacturer: str, model: str, chemistry: str = "LFP", capacity_ah: float | None = None,
    energy_kwh: float | None = None, nominal_voltage_v: float | None = None, n_cells_s: int | None = None,
    n_cells_p: int = 1, internal_resistance_mohm: float | None = None, coulombic_efficiency: float | None = None,
    max_charge_current_a: float | None = None, max_discharge_current_a: float | None = None,
    cycle_life_80dod: int | None = None, soh_eol: float = 0.80, lifetime_years_20c: float | None = None,
    soc_min: float = 0.10, soc_max: float = 0.95, temp_min_charge_c: float = 0.0, temp_min_disch_c: float = -10.0,
    peukert_coeff: float = 1.02, activ_e_res_int: float = 0.0,
    capa_courant_points: list[tuple[float, float]] | list[list[float]] | None = None,
    capa_temper_points: list[tuple[float, float]] | list[list[float]] | None = None,
    nb_cycle_max_points: list[tuple[float, float]] | list[list[float]] | None = None,
    width_m: float = 0.60, height_m: float = 0.25, depth_m: float = 0.55, weight_kg: float = 85.0,
    source_note: str = "Zero-template datasheet synthesis",
) -> tuple[str, dict[str, Any]]:
    """Generate a complete PVsyst 8.1.7 UTF-8 CRLF Li-ion (LFP/NMC) .BTR file directly from datasheet values."""
    chem_key = str(chemistry or "LFP").strip().upper()
    if chem_key not in _LI_CHEM_DEFAULTS:
        raise ValueError("chemistry must be 'LFP' or 'NMC'")
    chem = _LI_CHEM_DEFAULTS[chem_key]
    v_cell = chem["v_nom_cell"]
    n_cells_p = _int_range(n_cells_p, "NCellParall", 1, 200)
    req_vnom_for_snap: float | None = None
    if n_cells_s is not None:
        eff_ns = _int_range(n_cells_s, "NCellSerie", 1, 500)
        eff_vnom = round(eff_ns * v_cell, 2) if nominal_voltage_v is None else _pos_finite(nominal_voltage_v, "VNom")
    elif nominal_voltage_v is not None:
        req_vnom = _pos_finite(nominal_voltage_v, "VNom")
        raw_ns = max(1, int(round(req_vnom / v_cell)))
        max_pb = _max_btr_cells_per_block(v_cell, chem["v_max_charge_cell"])
        snapped = _nearest_factorable_btr_cells(req_vnom, v_cell, max_pb)
        if snapped is not None and snapped != raw_ns:
            req_vnom_for_snap = req_vnom
            eff_ns = snapped
            eff_vnom = round(eff_ns * v_cell, 2)
        else:
            eff_ns = raw_ns
            eff_vnom = req_vnom
    else:
        eff_ns = 16 if chem_key == "LFP" else 14
        eff_vnom = round(eff_ns * v_cell, 2)

    if capacity_ah is not None:
        cap_ah = _pos_finite(capacity_ah, "CapNomC10")
    elif energy_kwh is not None:
        cap_ah = (_pos_finite(energy_kwh, "EnergyKWh") * 1000.0) / eff_vnom
    else:
        raise ValueError("Zero-template BTR synthesis requires capacity_ah (CapNomC10) or energy_kwh (EnergyKWh)")

    v_cell_eff = eff_vnom / eff_ns
    if not (chem["v_min_discharge_cell"] < v_cell_eff < chem["v_max_charge_cell"]):
        raise ValueError(
            f"Per-cell nominal voltage VNom/NCellSerie ({v_cell_eff:.3f} V) must lie strictly within "
            f"({chem['v_min_discharge_cell']:.2f}, {chem['v_max_charge_cell']:.2f}) V for {chem_key}"
        )
    n_cell_s, n_block_s = _factor_btr_series_cells(eff_ns, v_cell_eff, chem["v_max_charge_cell"])
    eff_energy_kwh = round((cap_ah * eff_vnom) / 1000.0, 3)

    per_string_i10 = (cap_ah / n_cells_p) / 10.0
    if internal_resistance_mohm is not None:
        res_ohm = _pos_finite(internal_resistance_mohm, "ResInterne") / 1000.0
        drop_mv = per_string_i10 * res_ohm * 1000.0
        if drop_mv > 40.0:
            raise ValueError(f"Per-cell internal resistance {internal_resistance_mohm} mOhm produces {drop_mv:.1f} mV drop at per-string I10, exceeding 40 mV/cell")
    else:
        res_ohm = max(0.0001, round((chem["ir_drop_i10_mv"] / 1000.0) / max(0.1, per_string_i10), 5))

    eff_i = _pos_finite(coulombic_efficiency, "EfficI") if coulombic_efficiency is not None else chem["coulombic_eff"]
    if not 0.88 <= eff_i <= 0.99:
        raise ValueError("coulombic_efficiency (EfficI) must be in [0.88, 0.99] for Li-ion")
    i_max_ch = _pos_finite(max_charge_current_a, "IMaxCharge") if max_charge_current_a is not None else round(0.5 * cap_ah, 2)
    i_max_dis = _pos_finite(max_discharge_current_a, "IMaxDischarge") if max_discharge_current_a is not None else round(1.0 * cap_ah, 2)
    soh_end = _pos_finite(soh_eol, "SOHEOL")
    if not 0.5 <= soh_end <= 0.95:
        raise ValueError("SOHEOL must be in [0.50, 0.95]")
    life_yr = _pos_finite(lifetime_years_20c, "DureeVie20") if lifetime_years_20c is not None else chem["lifetime_years_20c"]
    cyc_80 = _int_range(cycle_life_80dod if cycle_life_80dod is not None else int(chem["cycle_life_80dod"]),
                        "cycle_life_80dod", 500, 30000)

    soc_lo = _pos_finite(soc_min, "SOCLD", allow_zero=True)
    soc_hi = _pos_finite(soc_max, "SOCLG")
    if not (0.0 <= soc_lo < soc_hi <= 1.0) or round(soc_hi, 2) <= round(soc_lo, 2):
        raise ValueError("Require 0.0 <= soc_min < soc_max <= 1.0 with distinct 0.01 SOC bounds")
    if isinstance(temp_min_charge_c, bool) or isinstance(temp_min_disch_c, bool):
        raise ValueError("temp_min_charge_c and temp_min_disch_c must be finite numbers, not bool")
    t_ch_min = float(temp_min_charge_c)
    t_dis_min = float(temp_min_disch_c)
    if not (math.isfinite(t_ch_min) and math.isfinite(t_dis_min) and -40.0 <= t_dis_min <= 40.0 and -40.0 <= t_ch_min <= 40.0):
        raise ValueError("temp_min_charge_c and temp_min_disch_c must be in [-40, 40] degC")
    peukert = _pos_finite(peukert_coeff, "PeukertCoeff")
    if not 1.0 <= peukert <= 1.4:
        raise ValueError("peukert_coeff must be in [1.0, 1.4]")
    act_e_res = _pos_finite(activ_e_res_int, "ActivE_ResInt", allow_zero=True)
    if act_e_res > 100.0:
        raise ValueError("activ_e_res_int must be in [0.0, 100.0]")

    capa_curve = (
        validate_btr_curve(capa_courant_points, name="capa_courant_points", x_min=0.1, x_max=200.0, y_min=0.4, y_max=1.3, monotonic_y="non_decreasing")
        if capa_courant_points is not None
        else [(0.5, 0.94), (1.0, 0.97), (2.0, 0.99), (5.0, 1.00), (10.0, 1.00), (20.0, 1.01), (100.0, 1.02)]
    )
    temp_curve = (
        validate_btr_curve(capa_temper_points, name="capa_temper_points", x_min=-40.0, x_max=70.0, y_min=0.2, y_max=1.2)
        if capa_temper_points is not None
        else [(-10.0, 0.72), (0.0, 0.85), (10.0, 0.95), (20.0, 1.00), (25.0, 1.00), (45.0, 1.01)]
    )
    cycle_curve = (
        validate_btr_curve(nb_cycle_max_points, name="nb_cycle_max_points", x_min=5.0, x_max=100.0, y_min=100.0, y_max=200000.0, monotonic_y="non_increasing")
        if nb_cycle_max_points is not None
        else [(10.0, round(cyc_80 * 4.5, 0)), (20.0, round(cyc_80 * 2.8, 0)), (50.0, round(cyc_80 * 1.5, 0)),
              (80.0, float(cyc_80)), (90.0, round(cyc_80 * 0.82, 0)), (100.0, round(cyc_80 * 0.65, 0))]
    )

    def _fmt_amp(val: float) -> str:
        r2 = round(val, 2)
        if abs(val - r2) < 1e-9:
            return f"{r2:.2f}"
        return f"{round(val, 4):.4f}".rstrip("0").rstrip(".")

    i_ch_str = _fmt_amp(i_max_ch)
    i_dis_str = _fmt_amp(i_max_dis)
    lines = [
        *_component_commercial_header("pvBattery", manufacturer=manufacturer, model=model, source_note=source_note,
                                      flags="$0000", width_m=width_m, height_m=height_m, depth_m=depth_m, weight_kg=weight_kg),
        "  BattModeAff=PackBatt", f"  BattTechnol={chem['batt_technol']}", "  Category=BatteryModule",
        f"  NCellSerie={n_cell_s}", f"  NCellParall={n_cells_p}", f"  NBlockSerie={n_block_s}", "  NBlockParall=1",
        f"  CapNomC10={cap_ah:.2f}", f"  DataSheetCap={cap_ah:.2f}", "  DataShDishHours=10.0", f"  PeukertCoeff={peukert:.2f}",
        f"  VNomCell={v_cell_eff:.3f}", f"  VHalfSOC_TRef={chem['v_half_soc']:.3f}", f"  AlphaSOC={chem['alpha_soc']:.3f}",
        "  BattTempRef=25.0", "  BattCoeffTemp=-0.0005", f"  ResInterne={res_ohm:.5f}", f"  EfficI={eff_i:.4f}",
        f"  SOCLD={soc_lo:.2f}", "  DVDech=0.15", f"  SOCLG={soc_hi:.2f}",
        f"  VMax_Charge={chem['v_max_charge_cell']:.3f}", f"  VMinDischarge={chem['v_min_discharge_cell']:.3f}",
        f"  IMaxCharge={i_ch_str}", f"  IMaxDischarge={i_dis_str}",
        f"  TempMinCharge={t_ch_min:.1f}", f"  TempMinDisch={t_dis_min:.1f}", f"  ActivE_ResInt={act_e_res:.3f}", "  IAutoDech=0.001",
        f"  DureeVie20={life_yr:.1f}", f"  SOHEOL={soh_end:.2f}",
        *_emit_cubic_profile("CapaCourant", capa_curve, indent="  "),
        *_emit_cubic_profile("CapaTemper", temp_curve, indent="  "),
        *_emit_cubic_profile("NbCycleMax", cycle_curve, indent="  "),
        "End of PVObject pvBattery",
    ]
    meta_out = {
        "chemistry": chem_key, "batt_technol": chem["batt_technol"], "n_cells_s": eff_ns,
        "n_cells_per_block": n_cell_s, "n_blocks_s": n_block_s, "n_cells_p": n_cells_p,
        "nominal_voltage_v": round(eff_vnom, 2), "module_voltage_v": round(eff_vnom, 2),
        "capacity_ah": round(cap_ah, 2), "energy_kwh": eff_energy_kwh,
        "nominal_energy_kwh": eff_energy_kwh, "usable_energy_kwh": round(eff_energy_kwh * (soc_hi - soc_lo), 3),
        "internal_resistance_ohm": round(res_ohm, 5), "coulombic_efficiency": eff_i,
        "max_charge_current_a": float(i_ch_str), "max_discharge_current_a": float(i_dis_str), "cycle_life_80dod": cyc_80,
    }
    if n_block_s > 1:
        meta_out["module_series_hint"] = (
            f"Pack {eff_ns}S ({round(eff_vnom, 1)} V) factored into NCellSerie={n_cell_s} x NBlockSerie={n_block_s}; "
            f"alternatively model a single {n_cell_s}S ({round(n_cell_s * v_cell_eff, 1)} V) module and set variant NBattSerie={n_block_s}."
        )
    if req_vnom_for_snap is not None:
        meta_out["requested_nominal_voltage_v"] = round(req_vnom_for_snap, 2)
        meta_out["voltage_snap_note"] = (
            f"Requested {req_vnom_for_snap:.1f} V snapped to nearest PVsyst-factorable topology "
            f"{eff_ns}S ({n_cell_s}x{n_block_s}, {eff_vnom:.1f} V at {v_cell:.2f} V/cell)."
        )
    return "\r\n".join(lines) + "\r\n", meta_out

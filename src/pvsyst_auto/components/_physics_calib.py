"""Reverse-engineered PVsyst 8.1.7 physics calibration helpers for .PAN, .OND, and .BTR synthesis."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.validation import pos_finite as _pos_finite

_EG_SI_EV = 1.12


def simulate_single_diode_pmp(
    *,
    g_wm2: float,
    temp_c: float,
    voc_stc: float,
    isc_stc: float,
    n_cells_s: int,
    gamma_ref: float,
    mu_gamma: float,
    rs: float,
    r_sh_stc: float,
    rp_0: float,
    rp_exp: float,
    i_0_ref: float,
    mu_isc_a_per_c: float,
    eg_ev: float = _EG_SI_EV,
) -> tuple[float, float, float]:
    """Compute single-diode MPP ``(pmp_w, vmp_v, imp_a)`` at ``(g_wm2, temp_c)`` using PVsyst's Rp(G) & Gamma(T) model."""
    return require_rust_core().simulate_single_diode_pmp_rs(
        float(g_wm2), float(temp_c), float(voc_stc), float(isc_stc), int(n_cells_s),
        float(gamma_ref), float(mu_gamma), float(rs), float(r_sh_stc), float(rp_0),
        float(rp_exp), float(i_0_ref), float(mu_isc_a_per_c), float(eg_ev),
    )


def calibrate_low_light_200_rserie(
    *,
    target_rel_eff_200_pct: float,
    voc: float,
    isc: float,
    vmp: float,
    imp: float,
    n_cells_s: int,
    r_sh: float,
    rp_0: float,
    rp_exp: float,
    mu_isc_a_per_c: float,
    solve_rs_fn: Any = None,
    vt_25c: float = 0.0,
) -> dict[str, Any] | None:
    """Solve ``(Gamma, RSerie, I0Ref)`` matching STC ``(Voc, Isc, Vmp, Imp)`` and IEC 61853 200 W/m2 relative efficiency."""
    del solve_rs_fn, vt_25c
    if not math.isfinite(target_rel_eff_200_pct) or not -15.0 <= target_rel_eff_200_pct <= 5.0:
        raise ValueError("low_light_200_rel_eff_pct must be in [-15.0, +5.0] % (e.g. -2.5 for -2.5% relative efficiency)")
    gamma, rs_val, i_0, rel_eff_sim, err = require_rust_core().calibrate_low_light_200_rs(
        float(target_rel_eff_200_pct), float(voc), float(isc), float(vmp), float(imp),
        int(n_cells_s), float(r_sh), float(rp_0), float(rp_exp), float(mu_isc_a_per_c),
    )
    return {
        "Gamma": round(gamma, 4),
        "RSerie": round(rs_val, 4),
        "I0Ref_A": i_0,
        "low_light_200_rel_eff_sim_pct": round(rel_eff_sim, 3),
        "low_light_200_residual_pct": round(err, 4),
    }


def calibrate_mu_gamma_for_pmp(
    *,
    target_mu_pmp_pct_per_c: float,
    voc: float,
    isc: float,
    n_cells_s: int,
    gamma_ref: float,
    rs: float,
    r_sh: float,
    rp_0: float,
    rp_exp: float,
    i_0_ref: float,
    mu_isc_a_per_c: float,
) -> tuple[float, float]:
    """Bisect PVsyst ``muGamma`` in ``[-0.004, +0.004]`` so simulated 25->50 degC dPmp/dT matches ``muPmpReq``."""
    mg_val, sim_pmp = require_rust_core().calibrate_mu_gamma_rs(
        float(target_mu_pmp_pct_per_c), float(voc), float(isc), int(n_cells_s),
        float(gamma_ref), float(rs), float(r_sh), float(rp_0), float(rp_exp),
        float(i_0_ref), float(mu_isc_a_per_c),
    )
    return round(mg_val, 5), round(sim_pmp, 4)


def emit_user_iam_profile(points: list[tuple[float, float]] | list[list[float]]) -> list[str]:
    """Validate and emit a native PVsyst 8.1.7 ``IAMMode=UserProfile`` block (2..9 points)."""
    if not isinstance(points, (list, tuple)) or not 2 <= len(points) <= 9:
        raise ValueError("iam_profile_points must contain 2..9 [angle_deg, iam_factor] pairs")
    parsed: list[tuple[float, float]] = []
    for idx, pt in enumerate(points):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"iam_profile_points[{idx}] must be a [angle_deg, iam_factor] pair")
        ang = float(pt[0])
        fac = float(pt[1])
        if isinstance(pt[0], bool) or isinstance(pt[1], bool) or not (math.isfinite(ang) and math.isfinite(fac)):
            raise ValueError(f"iam_profile_points[{idx}] values must be finite numbers")
        if not 0.0 <= ang <= 90.0:
            raise ValueError(f"iam_profile_points[{idx}] angle must be in [0, 90] deg")
        if not 0.0 <= fac <= 1.0:
            raise ValueError(f"iam_profile_points[{idx}] IAM factor must be in [0, 1]")
        if idx == 0 and (abs(ang) > 1e-6 or abs(fac - 1.0) > 1e-4):
            raise ValueError("iam_profile_points[0] must start at [0.0, 1.0]")
        if parsed:
            if ang <= parsed[-1][0] or round(ang, 1) <= round(parsed[-1][0], 1):
                raise ValueError(f"iam_profile_points[{idx}] angles must be strictly increasing at 0.1 deg resolution")
            if fac > parsed[-1][1] + 1e-6:
                raise ValueError(f"iam_profile_points[{idx}] IAM factors must be non-increasing")
        parsed.append((ang, fac))
    n_pts = len(parsed)
    return [
        "  PVObject_IAM=pvIAM",
        "    Flags=$00",
        "    IAMMode=UserProfile",
        "    IAMProfile=TCubicProfile",
        "      NPtsMax=9",
        f"      NPtsEff={n_pts}",
        "      LastCompile=$B18D",
        "      Mode=3",
        *(f"      Point_{i}={ang:.1f},{fac:.5f}" for i, (ang, fac) in enumerate(parsed, 1)),
        *(f"      Point_{i}=0,0" for i in range(n_pts + 1, 10)),
        "    End of TCubicProfile",
        "  End of PVObject pvIAM",
    ]


def resolve_ond_thermal_derating(
    thermal_derating: dict[str, Any] | None,
    *,
    pnom_ac_kw: float,
    pmax_ac_kw: float,
) -> dict[str, Any]:
    """Validate optional OND thermal derating & overload parameters and compute exact PVsyst 8.1.7 Flags bits.

    Reverse-engineered bit assignments in ``TGridInverter`` (PVsyst 8.1.7):
    - Bit 18 (``0x00040000``): ``HasPnomOverload`` (active when ``PMaxOUT > PNomConv`` and ``TPMax < TPNom``)
    - Bit 19 (``0x00080000``): ``HasTempLimitation`` (active when ``TPLim1``/``PLim1``/``TPLimAbs``/``PLimAbs`` set)
    """
    if thermal_derating is None:
        return {
            "enabled": False,
            "overload_enabled": False,
            "tp_nom_c": 50.0,
            "tp_max_c": 60.0,
            "tp_lim1_c": 60.0,
            "tp_lim_abs_c": None,
            "p_lim1_kw": None,
            "p_lim_abs_kw": None,
            "extra_flags": 0,
        }
    if not isinstance(thermal_derating, dict):
        raise ValueError("thermal_derating must be an object")
    allowed = {"tp_nom_c", "tp_max_c", "tp_lim1_c", "p_lim1_kw", "tp_lim_abs_c", "p_lim_abs_kw"}
    unknown = sorted(set(thermal_derating.keys()) - allowed)
    if unknown:
        raise ValueError(f"thermal_derating contains unsupported key(s): {', '.join(unknown)}")

    def _temp(key: str, default: float) -> float:
        raw = thermal_derating.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            raise ValueError(f"thermal_derating.{key} must be a finite number")
        val = float(raw)
        if not -20.0 <= val <= 100.0:
            raise ValueError(f"thermal_derating.{key} must be in [-20, 100] degC")
        return val

    tp_nom = _temp("tp_nom_c", 45.0)
    tp_lim1 = _temp("tp_lim1_c", tp_nom + 10.0)
    tp_lim_abs = _temp("tp_lim_abs_c", tp_lim1 + 10.0)
    if not (tp_nom < tp_lim1 < tp_lim_abs) or not (round(tp_nom, 1) < round(tp_lim1, 1) < round(tp_lim_abs, 1)):
        raise ValueError("thermal_derating requires tp_nom_c < tp_lim1_c < tp_lim_abs_c at 0.1 degC resolution")

    p_lim1 = (
        _pos_finite(thermal_derating["p_lim1_kw"], "thermal_derating.p_lim1_kw", allow_zero=True)
        if thermal_derating.get("p_lim1_kw") is not None
        else round(pnom_ac_kw * 0.85, 3)
    )
    p_lim_abs = (
        _pos_finite(thermal_derating["p_lim_abs_kw"], "thermal_derating.p_lim_abs_kw", allow_zero=True)
        if thermal_derating.get("p_lim_abs_kw") is not None
        else round(pnom_ac_kw * 0.50, 3)
    )
    if not (p_lim_abs <= p_lim1 <= pnom_ac_kw + 1e-6):
        raise ValueError("thermal_derating requires 0 <= p_lim_abs_kw <= p_lim1_kw <= PNomConv")

    overload_enabled = pmax_ac_kw > pnom_ac_kw + 1e-6
    if "tp_max_c" in thermal_derating:
        tp_max = _temp("tp_max_c", 25.0)
    else:
        tp_max = min(25.0, tp_nom - 10.0) if overload_enabled else tp_nom
    if overload_enabled and (tp_max >= tp_nom or round(tp_max, 1) >= round(tp_nom, 1)):
        raise ValueError("thermal_derating.tp_max_c must be < tp_nom_c at 0.1 degC resolution when PMaxOUT > PNomConv")

    extra_flags = 0x00080000  # Bit 19: HasTempLimitation
    if overload_enabled:
        extra_flags |= 0x00040000  # Bit 18: HasPnomOverload

    return {
        "enabled": True,
        "overload_enabled": overload_enabled,
        "tp_nom_c": tp_nom,
        "tp_max_c": tp_max,
        "tp_lim1_c": tp_lim1,
        "tp_lim_abs_c": tp_lim_abs,
        "p_lim1_kw": p_lim1,
        "p_lim_abs_kw": p_lim_abs,
        "extra_flags": extra_flags,
    }


def validate_btr_curve(
    points: list[tuple[float, float]] | list[list[float]],
    *,
    name: str,
    x_min: float,
    x_max: float,
    y_min: float,
    y_max: float,
    monotonic_y: str | None = None,
) -> list[tuple[float, float]]:
    """Validate a 2..11 point datasheet battery curve for native PVsyst ``TCubicProfile`` serialization."""
    if not isinstance(points, (list, tuple)) or not 2 <= len(points) <= 11:
        raise ValueError(f"{name} must contain 2..11 [x, y] pairs")
    parsed: list[tuple[float, float]] = []
    for idx, pt in enumerate(points):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"{name}[{idx}] must be an [x, y] pair")
        if isinstance(pt[0], bool) or isinstance(pt[1], bool):
            raise ValueError(f"{name}[{idx}] values must be numeric")
        x, y = float(pt[0]), float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"{name}[{idx}] values must be finite")
        if not x_min <= x <= x_max:
            raise ValueError(f"{name}[{idx}].x ({x}) outside [{x_min}, {x_max}]")
        if not y_min <= y <= y_max:
            raise ValueError(f"{name}[{idx}].y ({y}) outside [{y_min}, {y_max}]")
        if parsed:
            if x <= parsed[-1][0]:
                raise ValueError(f"{name}[{idx}].x must be strictly increasing")
            if monotonic_y == "non_increasing" and y > parsed[-1][1] + 1e-9:
                raise ValueError(f"{name}[{idx}].y must be non-increasing")
            if monotonic_y == "non_decreasing" and y < parsed[-1][1] - 1e-9:
                raise ValueError(f"{name}[{idx}].y must be non-decreasing")
        parsed.append((x, y))
    return parsed


def _parse_iec61853_matrix(raw_matrix: Any) -> list[tuple[float, float, float, float | None, float | None]]:
    """Validate IEC 61853 operating matrix points: dicts or [g_wm2, temp_c, pmp_w, (vmp_v?), (imp_a?)]."""
    if not isinstance(raw_matrix, (list, tuple)) or not 1 <= len(raw_matrix) <= 200:
        raise ValueError("iec61853_matrix must contain 1..200 operating points")
    parsed: list[tuple[float, float, float, float | None, float | None]] = []
    for idx, row in enumerate(raw_matrix):
        if isinstance(row, dict):
            g_raw = row.get("g_wm2", row.get("irradiance_wm2", row.get("G")))
            t_raw = row.get("temp_c", row.get("t_cell_c", row.get("T")))
            p_raw = row.get("pmp_w", row.get("Pmp"))
            v_raw = row.get("vmp_v", row.get("Vmp"))
            i_raw = row.get("imp_a", row.get("Imp"))
        elif isinstance(row, (list, tuple)) and 3 <= len(row) <= 5:
            g_raw, t_raw, p_raw = row[0], row[1], row[2]
            v_raw = row[3] if len(row) >= 4 else None
            i_raw = row[4] if len(row) >= 5 else None
        else:
            raise ValueError(f"iec61853_matrix[{idx}] must be a dict or [g_wm2, temp_c, pmp_w(, vmp_v, imp_a)]")
        for label, val in (("g_wm2", g_raw), ("temp_c", t_raw), ("pmp_w", p_raw)):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"iec61853_matrix[{idx}].{label} must be a finite number")
        g, t, p = float(g_raw), float(t_raw), float(p_raw)
        if not 20.0 <= g <= 1500.0:
            raise ValueError(f"iec61853_matrix[{idx}].g_wm2 must be in [20, 1500] W/m2")
        if not -40.0 <= t <= 100.0:
            raise ValueError(f"iec61853_matrix[{idx}].temp_c must be in [-40, 100] degC")
        if p <= 0.0:
            raise ValueError(f"iec61853_matrix[{idx}].pmp_w must be positive")
        vo = io = None
        if v_raw is not None:
            if isinstance(v_raw, bool) or not isinstance(v_raw, (int, float)) or not math.isfinite(float(v_raw)) or float(v_raw) <= 0.0:
                raise ValueError(f"iec61853_matrix[{idx}].vmp_v must be a positive finite number")
            vo = float(v_raw)
        if i_raw is not None:
            if isinstance(i_raw, bool) or not isinstance(i_raw, (int, float)) or not math.isfinite(float(i_raw)) or float(i_raw) <= 0.0:
                raise ValueError(f"iec61853_matrix[{idx}].imp_a must be a positive finite number")
            io = float(i_raw)
        parsed.append((g, t, p, vo, io))
    return parsed


def fit_single_diode_iec61853_lm(
    *,
    voc_stc: float,
    isc_stc: float,
    vmp_stc: float,
    imp_stc: float,
    n_cells_s: int,
    mu_isc_a_per_c: float,
    iec61853_matrix: Any,
    mu_pmp_pct_per_c: float | None = None,
    r_sh_init: float = 500.0,
    gamma_init: float = 1.02,
    rs_init: float = 0.25,
    mu_gamma_init: float = -0.0004,
    rp_exp: float = 5.50,
    eg_ev: float = _EG_SI_EV,
    max_iter: int = 80,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Jointly fit PVsyst single-diode ``(RSerie, RShunt, Gamma, muGamma)`` against an IEC 61853 (G, T, Pmp) matrix."""
    voc_stc = _pos_finite(voc_stc, "voc_stc")
    isc_stc = _pos_finite(isc_stc, "isc_stc")
    vmp_stc = _pos_finite(vmp_stc, "vmp_stc")
    imp_stc = _pos_finite(imp_stc, "imp_stc")
    if vmp_stc >= voc_stc or imp_stc >= isc_stc:
        raise ValueError("Require Vmp < Voc and Imp < ISC at STC")
    if type(n_cells_s) is not int or not 1 <= n_cells_s <= 500:
        raise ValueError("n_cells_s must be an integer in 1..500")
    for name, val in (
        ("mu_isc_a_per_c", mu_isc_a_per_c), ("mu_gamma_init", mu_gamma_init), ("rp_exp", rp_exp),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be a finite number")
    if mu_pmp_pct_per_c is not None and (isinstance(mu_pmp_pct_per_c, bool) or not isinstance(mu_pmp_pct_per_c, (int, float)) or not math.isfinite(float(mu_pmp_pct_per_c))):
        raise ValueError("mu_pmp_pct_per_c must be a finite number")
    r_sh_init = _pos_finite(r_sh_init, "r_sh_init")
    gamma_init = _pos_finite(gamma_init, "gamma_init")
    rs_init = _pos_finite(rs_init, "rs_init")
    eg_ev = _pos_finite(eg_ev, "eg_ev")
    tol = _pos_finite(tol, "tol")
    if type(max_iter) is not int or not 1 <= max_iter <= 500:
        raise ValueError("max_iter must be an integer in 1..500")
    pts = _parse_iec61853_matrix(iec61853_matrix)
    params, metrics, iters, conv, per_pt = require_rust_core().fit_single_diode_iec61853_lm_rs(
        float(voc_stc), float(isc_stc), float(vmp_stc), float(imp_stc), int(n_cells_s),
        float(mu_isc_a_per_c), pts,
        None if mu_pmp_pct_per_c is None else float(mu_pmp_pct_per_c),
        float(r_sh_init), float(gamma_init), float(rs_init), float(mu_gamma_init),
        float(rp_exp), float(eg_ev), int(max_iter), float(tol),
    )
    rs_v, r_sh_v, rp_0_v, rp_exp_v, gamma_v, mg_v, i_0_v = params
    rmse_pct, max_abs_pct, stc_err_pct = metrics
    return {
        "RSerie": round(rs_v, 4), "RShunt": round(r_sh_v, 2), "Rp_0": round(rp_0_v, 1),
        "Rp_Exp": round(rp_exp_v, 2), "Gamma": round(gamma_v, 4), "muGamma": round(mg_v, 5),
        "I0Ref_A": i_0_v, "rmse_pct": round(rmse_pct, 4), "max_abs_err_pct": round(max_abs_pct, 4),
        "stc_pmp_err_pct": round(stc_err_pct, 4), "iterations": int(iters), "converged": bool(conv),
        "points_fitted": len(pts), "per_point_errors_pct": [round(e, 4) for e in per_pt],
        "backend": "rust_lm",
    }


_ADVANCED_PHYSICS_KEYS: dict[str, frozenset[str]] = {
    "PAN": frozenset(("iam_profile_points", "low_light_200_rel_eff_pct", "calibrate_mu_gamma", "iec61853_matrix")),
    "OND": frozenset(("thermal_derating", "input_output_points_w")),
    "BTR": frozenset((
        "capa_courant_points", "capa_temper_points", "nb_cycle_max_points",
        "soc_min", "soc_max", "temp_min_charge_c", "temp_min_disch_c",
        "peukert_coeff", "activ_e_res_int",
    )),
}


def extract_advanced_physics_kwargs(component_type: str, advanced_physics: dict[str, Any] | None) -> dict[str, Any]:
    """Validate optional component-specific v0.18 physics kwargs for zero-template synthesis."""
    if advanced_physics is None:
        return {}
    if not isinstance(advanced_physics, dict):
        raise ValueError("advanced_physics must be an object")
    kind = "BTR" if str(component_type).upper() == "BESS" else str(component_type).upper()
    allowed = _ADVANCED_PHYSICS_KEYS.get(kind)
    if allowed is None:
        raise ValueError(f"Unsupported component_type for advanced_physics: {component_type!r}")
    unknown = sorted(set(advanced_physics.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"advanced_physics for {kind} contains unsupported key(s): {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )
    out = {k: v for k, v in advanced_physics.items() if v is not None}
    if "calibrate_mu_gamma" in out and type(out["calibrate_mu_gamma"]) is not bool:
        raise ValueError("advanced_physics.calibrate_mu_gamma must be a strict boolean")
    for num_k in ("low_light_200_rel_eff_pct", "soc_min", "soc_max", "temp_min_charge_c", "temp_min_disch_c", "peukert_coeff", "activ_e_res_int"):
        if num_k in out and isinstance(out[num_k], bool):
            raise ValueError(f"advanced_physics.{num_k} must be a finite number, not bool")
    return out

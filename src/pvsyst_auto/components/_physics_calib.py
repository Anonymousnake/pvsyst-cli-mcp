"""Reverse-engineered PVsyst 8.1.7 physics calibration helpers for .PAN, .OND, and .BTR synthesis."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.validation import pos_finite as _pos_finite

_Q_OVER_K = 11604.518121550082  # q / k_B in K/V
_T_REF_K = 298.15  # 25 degC
_EG_SI_EV = 1.12


def _eval_iv_current(
    v: float,
    *,
    i_ph: float,
    i_0: float,
    a_mod: float,
    rs: float,
    r_sh: float,
) -> float:
    """Solve implicit single-diode equation I = Iph - I0*(exp((V+I*Rs)/a)-1) - (V+I*Rs)/Rsh via Newton-Raphson."""
    if v < 0.0:
        return i_ph
    i_val = max(0.0, i_ph - v / r_sh)
    for _ in range(30):
        arg = min((v + i_val * rs) / a_mod, 700.0)
        exp_term = math.exp(arg)
        f = i_ph - i_0 * (exp_term - 1.0) - (v + i_val * rs) / r_sh - i_val
        df = -i_0 * (rs / a_mod) * exp_term - (rs / r_sh) - 1.0
        step = f / df
        i_next = i_val - step
        if abs(i_next - i_val) <= 1e-10 * max(1.0, abs(i_val)):
            return i_next
        i_val = i_next
    return i_val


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
    t_k = temp_c + 273.15
    dt = temp_c - 25.0
    g_ratio = max(1e-4, g_wm2 / 1000.0)
    gamma_t = max(0.5, gamma_ref + mu_gamma * dt)
    a_mod_t = gamma_t * n_cells_s * (t_k / _Q_OVER_K)
    exp_1 = math.exp(-rp_exp)
    rp_base = (r_sh_stc - rp_0 * exp_1) / (1.0 - exp_1) if abs(1.0 - exp_1) > 1e-9 else r_sh_stc
    r_sh_g = max(1e-3, rp_base + (rp_0 - rp_base) * math.exp(-rp_exp * g_ratio))
    i_ph_ref = isc_stc * (1.0 + rs / r_sh_stc)
    i_ph = g_ratio * max(1e-6, i_ph_ref + mu_isc_a_per_c * dt)

    # PVsyst reverse saturation current temperature law (T/Tref)^3 * exp((q*Eg/(k*Gamma))*(1/Tref - 1/T))
    exp_arg = max(-500.0, min(500.0, (_Q_OVER_K * eg_ev / gamma_t) * (1.0 / _T_REF_K - 1.0 / t_k)))
    i_0_t = i_0_ref * ((t_k / _T_REF_K) ** 3) * math.exp(exp_arg)

    # Find approximate Voc(G, T) upper bracket where I(V) <= 0
    v_hi = voc_stc * (1.0 + 0.004 * max(0.0, -dt)) + 2.0
    while v_hi > 0.5 and _eval_iv_current(v_hi, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g) < 0.0:
        if _eval_iv_current(0.5 * v_hi, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g) < 0.0:
            v_hi *= 0.5
        else:
            break
    # Golden-section search for MPP in [0.0, v_hi]
    phi = 0.6180339887498949
    a, b = 0.0, max(1.0, v_hi)
    c = b - phi * (b - a)
    d = a + phi * (b - a)
    fc = c * max(0.0, _eval_iv_current(c, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g))
    fd = d * max(0.0, _eval_iv_current(d, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g))
    for _ in range(42):
        if fc < fd:
            a, c, fc = c, d, fd
            d = a + phi * (b - a)
            fd = d * max(0.0, _eval_iv_current(d, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g))
        else:
            b, d, fd = d, c, fc
            c = b - phi * (b - a)
            fc = c * max(0.0, _eval_iv_current(c, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g))
    v_mp = 0.5 * (a + b)
    i_mp = max(0.0, _eval_iv_current(v_mp, i_ph=i_ph, i_0=i_0_t, a_mod=a_mod_t, rs=rs, r_sh=r_sh_g))
    return v_mp * i_mp, v_mp, i_mp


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
    solve_rs_fn: Any,
    vt_25c: float,
) -> dict[str, Any] | None:
    """Solve ``(Gamma, RSerie, I0Ref)`` matching STC ``(Voc, Isc, Vmp, Imp)`` and IEC 61853 200 W/m2 relative efficiency."""
    if not math.isfinite(target_rel_eff_200_pct) or not -15.0 <= target_rel_eff_200_pct <= 5.0:
        raise ValueError("low_light_200_rel_eff_pct must be in [-15.0, +5.0] % (e.g. -2.5 for -2.5% relative efficiency)")
    vt_mod = n_cells_s * vt_25c
    p_stc_ref = vmp * imp

    def _eval_gamma(g: float) -> tuple[float, float, float, float] | None:
        a_mod = g * vt_mod
        solved = solve_rs_fn(voc=voc, isc=isc, vmp=vmp, imp=imp, r_sh=r_sh, a_mod=a_mod)
        if solved is None or solved[0] <= 0.005:
            return None
        rs, _, i_0 = solved
        p200, _, _ = simulate_single_diode_pmp(
            g_wm2=200.0, temp_c=25.0, voc_stc=voc, isc_stc=isc, n_cells_s=n_cells_s,
            gamma_ref=g, mu_gamma=-0.0004, rs=rs, r_sh_stc=r_sh, rp_0=rp_0, rp_exp=rp_exp,
            i_0_ref=i_0, mu_isc_a_per_c=mu_isc_a_per_c,
        )
        rel_eff = ((p200 / (0.2 * p_stc_ref)) - 1.0) * 100.0
        return abs(rel_eff - target_rel_eff_200_pct), rel_eff, rs, i_0

    best = None
    for idx in range(101):
        g = 0.85 + 0.005 * idx
        cand = _eval_gamma(g)
        if cand is not None and (best is None or cand[0] < best[0]):
            best = (cand[0], cand[1], g, cand[2], cand[3])
    if best is None:
        raise ValueError(
            f"Requested low_light_200_rel_eff_pct={target_rel_eff_200_pct:.2f}% has no valid single-diode solution "
            "(RSerie > 0.005 Ohm) for this STC curve"
        )
    # Fine local refinement around best Gamma
    lo_g, hi_g = max(0.82, best[2] - 0.006), min(1.40, best[2] + 0.006)
    for k in range(25):
        g = lo_g + (hi_g - lo_g) * (k / 24.0)
        cand = _eval_gamma(g)
        if cand is not None and cand[0] < best[0]:
            best = (cand[0], cand[1], g, cand[2], cand[3])
    err, rel_eff_sim, gamma, rs, i_0 = best
    if err > 0.5:
        raise ValueError(
            f"Requested low_light_200_rel_eff_pct={target_rel_eff_200_pct:.2f}% is unreachable for this STC curve "
            f"(closest achievable: {rel_eff_sim:.2f}%, residual {err:.2f} pp > 0.50 pp tolerance)"
        )
    return {
        "Gamma": round(gamma, 4),
        "RSerie": round(rs, 4),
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
    p25, _, _ = simulate_single_diode_pmp(
        g_wm2=1000.0, temp_c=25.0, voc_stc=voc, isc_stc=isc, n_cells_s=n_cells_s,
        gamma_ref=gamma_ref, mu_gamma=0.0, rs=rs, r_sh_stc=r_sh, rp_0=rp_0, rp_exp=rp_exp,
        i_0_ref=i_0_ref, mu_isc_a_per_c=mu_isc_a_per_c,
    )
    if p25 <= 0.0:
        return -0.0004, target_mu_pmp_pct_per_c

    def _sim_mu_pmp(mg: float) -> float:
        p50, _, _ = simulate_single_diode_pmp(
            g_wm2=1000.0, temp_c=50.0, voc_stc=voc, isc_stc=isc, n_cells_s=n_cells_s,
            gamma_ref=gamma_ref, mu_gamma=mg, rs=rs, r_sh_stc=r_sh, rp_0=rp_0, rp_exp=rp_exp,
            i_0_ref=i_0_ref, mu_isc_a_per_c=mu_isc_a_per_c,
        )
        return ((p50 - p25) / (25.0 * p25)) * 100.0

    lo, hi = -0.004, 0.004
    f_lo = _sim_mu_pmp(lo) - target_mu_pmp_pct_per_c
    f_hi = _sim_mu_pmp(hi) - target_mu_pmp_pct_per_c
    if (f_lo > 0.0 and f_hi > 0.0) or (f_lo < 0.0 and f_hi < 0.0):
        chosen = lo if abs(f_lo) <= abs(f_hi) else hi
        return round(chosen, 5), round(_sim_mu_pmp(chosen), 4)

    for _ in range(32):
        mid = 0.5 * (lo + hi)
        f_mid = _sim_mu_pmp(mid) - target_mu_pmp_pct_per_c
        if abs(f_mid) <= 1e-5 or abs(hi - lo) <= 1e-6:
            return round(mid, 5), round(target_mu_pmp_pct_per_c + f_mid, 4)
        if (f_lo > 0.0 and f_mid > 0.0) or (f_lo < 0.0 and f_mid < 0.0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    mid = 0.5 * (lo + hi)
    return round(mid, 5), round(_sim_mu_pmp(mid), 4)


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


_ADVANCED_PHYSICS_KEYS: dict[str, frozenset[str]] = {
    "PAN": frozenset(("iam_profile_points", "low_light_200_rel_eff_pct", "calibrate_mu_gamma")),
    "OND": frozenset(("thermal_derating",)),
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

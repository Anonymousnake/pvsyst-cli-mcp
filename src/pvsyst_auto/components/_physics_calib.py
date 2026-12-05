"""Reverse-engineered PVsyst 8.1.7 physics calibration helpers for .PAN, .OND, and .BTR synthesis."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.validation import pos_finite as _pos_finite

_Q_OVER_K = 11604.518121550082  # q / k_B in K/V
_T_REF_K = 298.15  # 25 degC
_VT_25C = 1.380649e-23 * 298.15 / 1.602176634e-19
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
    rs_mod = get_rust_core()
    if rs_mod is not None and hasattr(rs_mod, "simulate_single_diode_pmp_rs"):
        return rs_mod.simulate_single_diode_pmp_rs(
            float(g_wm2), float(temp_c), float(voc_stc), float(isc_stc), int(n_cells_s),
            float(gamma_ref), float(mu_gamma), float(rs), float(r_sh_stc), float(rp_0),
            float(rp_exp), float(i_0_ref), float(mu_isc_a_per_c), float(eg_ev),
        )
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
    rs_mod = get_rust_core()
    if rs_mod is not None and hasattr(rs_mod, "calibrate_low_light_200_rs"):
        gamma, rs_val, i_0, rel_eff_sim, err = rs_mod.calibrate_low_light_200_rs(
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
    rs_mod = get_rust_core()
    if rs_mod is not None and hasattr(rs_mod, "calibrate_mu_gamma_rs"):
        mg_val, sim_pmp = rs_mod.calibrate_mu_gamma_rs(
            float(target_mu_pmp_pct_per_c), float(voc), float(isc), int(n_cells_s),
            float(gamma_ref), float(rs), float(r_sh), float(rp_0), float(rp_exp),
            float(i_0_ref), float(mu_isc_a_per_c),
        )
        return round(mg_val, 5), round(sim_pmp, 4)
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


def _solve_4x4_py(a: list[list[float]], b: list[float]) -> list[float] | None:
    mat = [row[:] for row in a]
    rhs = b[:]
    for col in range(4):
        piv_row = max(range(col, 4), key=lambda r: abs(mat[r][col]))
        if abs(mat[piv_row][col]) < 1e-18 or not math.isfinite(mat[piv_row][col]):
            return None
        if piv_row != col:
            mat[col], mat[piv_row] = mat[piv_row], mat[col]
            rhs[col], rhs[piv_row] = rhs[piv_row], rhs[col]
        piv = mat[col][col]
        for row in range(col + 1, 4):
            f = mat[row][col] / piv
            mat[row][col] = 0.0
            for k in range(col + 1, 4):
                mat[row][k] -= f * mat[col][k]
            rhs[row] -= f * rhs[col]
    x = [0.0] * 4
    for i in range(3, -1, -1):
        s = rhs[i] - sum(mat[i][k] * x[k] for k in range(i + 1, 4))
        v = s / mat[i][i]
        if not math.isfinite(v):
            return None
        x[i] = v
    return x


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
    rs_mod = get_rust_core()
    if rs_mod is not None and hasattr(rs_mod, "fit_single_diode_iec61853_lm_rs"):
        params, metrics, iters, conv, per_pt = rs_mod.fit_single_diode_iec61853_lm_rs(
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

    # Pure-Python damped Levenberg-Marquardt fallback matching physics_lm.rs
    p_stc = vmp_stc * imp_stc
    rsh_lo = max(50.0, voc_stc / (0.85 * isc_stc))
    lb = [0.005, rsh_lo, 0.80, -0.004]
    ub = [max(0.05, 0.90 * (voc_stc - vmp_stc) / imp_stc, 0.0051), max(10000.0, rsh_lo * 2.0), 1.50, 0.004]
    step_h = [1e-5, 1e-2, 1e-5, 1e-6]
    temps = [pt[1] for pt in pts]
    use_mu_anchor = mu_pmp_pct_per_c is not None and (max(temps) - min(temps)) < 5.0

    def _i0_ref(g_ref: float, r_sh_v: float) -> float | None:
        a_mod = g_ref * n_cells_s * _VT_25C
        exp_voc = math.exp(min(voc_stc / a_mod, 700.0))
        if exp_voc <= 1.0 + 1e-12 or isc_stc <= voc_stc / r_sh_v:
            return None
        val = (isc_stc - voc_stc / r_sh_v) / (exp_voc - 1.0)
        return val if (val > 0.0 and math.isfinite(val)) else None

    def _eval(x: list[float]) -> tuple[list[float], float] | None:
        rs_v, r_sh_v, g_v, mg_v = x
        rp0_v = r_sh_v * 4.0
        i0 = _i0_ref(g_v, r_sh_v)
        if i0 is None:
            return None
        p_s, v_s, i_s = simulate_single_diode_pmp(
            g_wm2=1000.0, temp_c=25.0, voc_stc=voc_stc, isc_stc=isc_stc, n_cells_s=n_cells_s,
            gamma_ref=g_v, mu_gamma=mg_v, rs=rs_v, r_sh_stc=r_sh_v, rp_0=rp0_v, rp_exp=rp_exp,
            i_0_ref=i0, mu_isc_a_per_c=mu_isc_a_per_c, eg_ev=eg_ev,
        )
        res = [3.0 * (p_s - p_stc) / p_stc, 3.0 * (v_s - vmp_stc) / vmp_stc, 3.0 * (i_s - imp_stc) / imp_stc]
        for g_m, t_m, p_m, v_m, i_m in pts:
            pm, vm, im = simulate_single_diode_pmp(
                g_wm2=g_m, temp_c=t_m, voc_stc=voc_stc, isc_stc=isc_stc, n_cells_s=n_cells_s,
                gamma_ref=g_v, mu_gamma=mg_v, rs=rs_v, r_sh_stc=r_sh_v, rp_0=rp0_v, rp_exp=rp_exp,
                i_0_ref=i0, mu_isc_a_per_c=mu_isc_a_per_c, eg_ev=eg_ev,
            )
            res.append((pm - p_m) / max(p_m, 1e-6))
            if v_m is not None:
                res.append(0.5 * (vm - v_m) / max(v_m, 1e-6))
            if i_m is not None:
                res.append(0.5 * (im - i_m) / max(i_m, 1e-6))
        if use_mu_anchor and mu_pmp_pct_per_c is not None:
            p50, _, _ = simulate_single_diode_pmp(
                g_wm2=1000.0, temp_c=50.0, voc_stc=voc_stc, isc_stc=isc_stc, n_cells_s=n_cells_s,
                gamma_ref=g_v, mu_gamma=mg_v, rs=rs_v, r_sh_stc=r_sh_v, rp_0=rp0_v, rp_exp=rp_exp,
                i_0_ref=i0, mu_isc_a_per_c=mu_isc_a_per_c, eg_ev=eg_ev,
            )
            sim_mu = ((p50 - p_s) / (25.0 * max(p_s, 1e-6))) * 100.0
            res.append((sim_mu - mu_pmp_pct_per_c) / max(abs(mu_pmp_pct_per_c), 0.1))
        cost = sum(r * r for r in res)
        return (res, cost) if math.isfinite(cost) else None

    def _clamp(x: list[float]) -> list[float]:
        return [max(lb[k], min(ub[k], x[k])) for k in range(4)]

    starts = [
        _clamp([rs_init, r_sh_init, gamma_init, mu_gamma_init]),
        _clamp([rs_init * 0.85, min(r_sh_init * 1.4, ub[1]), max(gamma_init - 0.05, lb[2]), mu_gamma_init]),
        _clamp([rs_init * 1.15, max(r_sh_init * 0.65, lb[1]), min(gamma_init + 0.05, ub[2]), mu_gamma_init]),
    ]
    best: tuple[list[float], float, int, bool] | None = None
    for x0 in starts:
        x = x0[:]
        ev0 = _eval(x)
        if ev0 is None:
            continue
        r_cur, cost = ev0
        lam, conv, iters_done = 1e-3, False, 0
        for it in range(max_iter):
            iters_done = it + 1
            m = len(r_cur)
            jac = [[0.0] * m for _ in range(4)]
            ok_j = True
            for col in range(4):
                xp_v = min(x[col] + step_h[col], ub[col])
                xm_v = max(x[col] - step_h[col], lb[col])
                den = xp_v - xm_v
                if den <= 1e-15:
                    continue
                xp, xm = x[:], x[:]
                xp[col], xm[col] = xp_v, xm_v
                ep, em = _eval(xp), _eval(xm)
                if ep is None or em is None:
                    ok_j = False
                    break
                jac[col] = [(ep[0][r] - em[0][r]) / den for r in range(m)]
            if not ok_j:
                break
            jtj = [[sum(jac[i][r] * jac[j][r] for r in range(m)) for j in range(4)] for i in range(4)]
            jtr = [-sum(jac[i][r] * r_cur[r] for r in range(m)) for i in range(4)]
            if max(abs(v) for v in jtr) < tol:
                conv = True
                break
            accepted = False
            for _ in range(12):
                amat = [[jtj[i][j] + (lam * max(jtj[i][i], 1e-6) if i == j else 0.0) for j in range(4)] for i in range(4)]
                dx = _solve_4x4_py(amat, jtr)
                if dx is None:
                    lam = min(lam * 10.0, 1e12)
                    continue
                x_new = _clamp([x[k] + dx[k] for k in range(4)])
                step_norm = max(abs(x_new[k] - x[k]) / max(step_h[k], 1e-9) for k in range(4))
                ev_try = _eval(x_new)
                if ev_try is not None and ev_try[1] < cost:
                    rel_imp = (cost - ev_try[1]) / max(cost, 1e-12)
                    x, (r_cur, cost) = x_new, ev_try
                    lam = max(lam * 0.33, 1e-9)
                    accepted = True
                    if rel_imp < tol or step_norm < 1e-4:
                        conv = True
                    break
                lam = min(lam * 3.0, 1e12)
            if conv or not accepted:
                if not accepted and cost < 1e-6:
                    conv = True
                break
        if best is None or cost < best[1]:
            best = (x, cost, iters_done, conv)
    if best is None:
        raise ValueError("IEC 61853 Levenberg-Marquardt solver failed to find a valid physical solution")
    x_best, _, iters_b, conv_b = best
    rs_v = round(x_best[0], 4)
    r_sh_v = round(x_best[1], 2)
    rp0_v = round(r_sh_v * 4.0, 1)
    rp_exp_r = round(rp_exp, 2)
    g_v = round(x_best[2], 4)
    mg_v = round(x_best[3], 5)
    i0_b = _i0_ref(g_v, r_sh_v)
    if i0_b is None:
        raise ValueError("Invalid I0Ref at fitted parameters")
    p_stc_s, _, _ = simulate_single_diode_pmp(
        g_wm2=1000.0, temp_c=25.0, voc_stc=voc_stc, isc_stc=isc_stc, n_cells_s=n_cells_s,
        gamma_ref=g_v, mu_gamma=mg_v, rs=rs_v, r_sh_stc=r_sh_v, rp_0=rp0_v, rp_exp=rp_exp_r,
        i_0_ref=i0_b, mu_isc_a_per_c=mu_isc_a_per_c, eg_ev=eg_ev,
    )
    per_pt_err: list[float] = []
    for g_m, t_m, p_m, _, _ in pts:
        pm, _, _ = simulate_single_diode_pmp(
            g_wm2=g_m, temp_c=t_m, voc_stc=voc_stc, isc_stc=isc_stc, n_cells_s=n_cells_s,
            gamma_ref=g_v, mu_gamma=mg_v, rs=rs_v, r_sh_stc=r_sh_v, rp_0=rp0_v, rp_exp=rp_exp_r,
            i_0_ref=i0_b, mu_isc_a_per_c=mu_isc_a_per_c, eg_ev=eg_ev,
        )
        per_pt_err.append(((pm - p_m) / p_m) * 100.0)
    rmse = math.sqrt(sum(e * e for e in per_pt_err) / max(len(per_pt_err), 1))
    return {
        "RSerie": rs_v, "RShunt": r_sh_v, "Rp_0": rp0_v,
        "Rp_Exp": rp_exp_r, "Gamma": g_v, "muGamma": mg_v,
        "I0Ref_A": i0_b, "rmse_pct": round(rmse, 4), "max_abs_err_pct": round(max(abs(e) for e in per_pt_err), 4),
        "stc_pmp_err_pct": round(((p_stc_s - p_stc) / p_stc) * 100.0, 4), "iterations": iters_b,
        "converged": conv_b, "points_fitted": len(pts), "per_point_errors_pct": [round(e, 4) for e in per_pt_err],
        "backend": "python_lm",
    }


_ADVANCED_PHYSICS_KEYS: dict[str, frozenset[str]] = {
    "PAN": frozenset(("iam_profile_points", "low_light_200_rel_eff_pct", "calibrate_mu_gamma", "iec61853_matrix")),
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

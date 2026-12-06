"""Dual-backend Rust + pure-Python PVsyst single-diode `(G, T_cell)` matrix evaluator (v0.39.0)."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


def evaluate_single_diode_matrix(
    *,
    isc_ref: float,
    voc_ref: float,
    rs: float,
    rsh: float,
    gamma: float,
    mu_isc_a_per_c: float,
    mu_gamma: float = -0.0004,
    ncels: int = 72,
    conditions: list[tuple[float, float]],
    rp_0: float | None = None,
    rp_exp: float = 5.5,
) -> dict[str, Any]:
    """Evaluate PVsyst single-diode `(Pmp, Vmp, Imp, Voc, Isc)` across `(G_Wm2, T_cell_C)` conditions."""
    rp0_opt = float(rp_0) if rp_0 is not None else None
    rp0_val = rp0_opt if rp0_opt is not None else float(rsh) * 4.0
    rs_core = get_rust_core()
    if rs_core is not None and hasattr(rs_core, "evaluate_single_diode_matrix_rs"):
        rows = rs_core.evaluate_single_diode_matrix_rs(
            float(isc_ref), float(voc_ref), float(rs), float(rsh), float(gamma),
            float(mu_isc_a_per_c), float(mu_gamma), float(ncels), conditions, rp0_opt, float(rp_exp),
        )
        backend = "rust_single_diode_matrix"
    else:
        if not (
            math.isfinite(isc_ref) and isc_ref > 0.0
            and math.isfinite(voc_ref) and voc_ref > 0.0
            and math.isfinite(rs) and rs >= 0.0
            and math.isfinite(rsh) and rsh > 0.0
            and math.isfinite(rp0_val) and rp0_val >= rsh
            and math.isfinite(rp_exp) and 0.0 <= rp_exp <= 20.0
            and math.isfinite(gamma) and 0.4 <= gamma <= 3.5
            and math.isfinite(mu_isc_a_per_c) and math.isfinite(mu_gamma) and ncels >= 1
        ):
            raise ValueError("Invalid single-diode reference parameters")
        cond_f = [(float(g), float(tc)) for g, tc in conditions]
        for ci, (g, tc) in enumerate(cond_f):
            if not (math.isfinite(g) and g >= 0.0 and math.isfinite(tc) and -80.0 <= tc <= 150.0):
                raise ValueError(f"Invalid (G, T_cell) condition at index {ci}")
        k_b, q_e, t_stc = 1.380649e-23, 1.602176634e-19, 298.15
        vt_ref = gamma * ncels * (k_b * t_stc / q_e)
        denom_ref = math.exp(min(voc_ref / vt_ref, 700.0)) - math.exp(min((isc_ref * rs) / vt_ref, 700.0))
        i0_ref = (isc_ref * (1.0 + rs / rsh) - voc_ref / rsh) / denom_ref
        if not (math.isfinite(i0_ref) and i0_ref > 0.0):
            raise ValueError("Inconsistent reference parameters: non-positive I0_ref")
        il_ref = i0_ref * (math.exp(min(voc_ref / vt_ref, 700.0)) - 1.0) + voc_ref / rsh
        flat_rp = rp_exp <= 1e-9
        rp_base = rsh if flat_rp else (rsh - rp0_val * math.exp(-rp_exp)) / (1.0 - math.exp(-rp_exp))
        phi = (math.sqrt(5.0) - 1.0) * 0.5
        rows = []
        for g, tc in cond_f:
            if g <= 1e-3:
                rows.append((0.0, 0.0, 0.0, 0.0, 0.0))
                continue
            t_k = tc + 273.15
            gt = max(0.5, min(3.0, gamma + mu_gamma * (tc - 25.0)))
            vt_t = gt * ncels * (k_b * t_k / q_e)
            i0_t = i0_ref * ((t_k / t_stc) ** 3) * math.exp(max(-700.0, min(700.0, ((q_e * 1.12) / (gt * k_b)) * (1.0 / t_stc - 1.0 / t_k))))
            il_t = max(0.0, (g / 1000.0) * (il_ref + mu_isc_a_per_c * (tc - 25.0)))
            if il_t <= 1e-12 or not math.isfinite(i0_t) or i0_t <= 0.0:
                rows.append((0.0, 0.0, 0.0, 0.0, 0.0))
                continue
            rsh_g = rsh if flat_rp else max(1e-3, rp_base + (rp0_val - rp_base) * math.exp(-rp_exp * (g / 1000.0)))
            v_lo, v_hi = 0.0, max(1.0, voc_ref * 1.5)
            while il_t - i0_t * (math.exp(min(v_hi / vt_t, 700.0)) - 1.0) - v_hi / rsh_g > 0.0 and v_hi < voc_ref * 4.0:
                v_hi *= 1.5
            for _ in range(60):
                vm = 0.5 * (v_lo + v_hi)
                if il_t - i0_t * (math.exp(min(vm / vt_t, 700.0)) - 1.0) - vm / rsh_g > 0.0:
                    v_lo = vm
                else:
                    v_hi = vm
                if v_hi - v_lo < 1e-9:
                    break
            voc_t = 0.5 * (v_lo + v_hi)
            if voc_t <= 1e-6:
                rows.append((0.0, 0.0, 0.0, 0.0, 0.0))
                continue
            def _cur(v: float) -> float:
                i_v = max(0.0, il_t * (1.0 - max(0.0, v / voc_t) ** 4))
                for _ in range(45):
                    ev = math.exp(min((v + i_v * rs) / vt_t, 700.0))
                    step = (il_t - i0_t * (ev - 1.0) - (v + i_v * rs) / rsh_g - i_v) / (-i0_t * ev * (rs / vt_t) - rs / rsh_g - 1.0)
                    i_v -= step
                    if abs(step) < 1e-11:
                        break
                return max(0.0, i_v)
            isc_t = _cur(0.0)
            scan_n = 60
            best_k, best_p = 0, 0.0
            for k in range(1, scan_n):
                vk = voc_t * (k / scan_n)
                pk = vk * _cur(vk)
                if pk > best_p:
                    best_p, best_k = pk, k
            left, right = voc_t * (max(0, best_k - 2) / scan_n), voc_t * (min(scan_n, best_k + 2) / scan_n)
            c, d = right - phi * (right - left), left + phi * (right - left)
            fc, fd = c * _cur(c), d * _cur(d)
            for _ in range(45):
                if fc > fd:
                    right, d, fd = d, c, fc
                    c = right - phi * (right - left)
                    fc = c * _cur(c)
                else:
                    left, c, fc = c, d, fd
                    d = left + phi * (right - left)
                    fd = d * _cur(d)
            vmp_t = 0.5 * (left + right)
            imp_t = _cur(vmp_t)
            rows.append((vmp_t * imp_t, vmp_t, imp_t, voc_t, isc_t))
        backend = "python_single_diode_matrix"
    return {
        "backend": backend,
        "count": len(rows),
        "points": [
            {"g_wm2": float(g), "t_cell_c": float(tc), "pmp_w": round(float(r[0]), 4), "vmp_v": round(float(r[1]), 4), "imp_a": round(float(r[2]), 4), "voc_v": round(float(r[3]), 4), "isc_a": round(float(r[4]), 4)}
            for (g, tc), r in zip(conditions, rows)
        ],
    }

"""Native Rust PVsyst single-diode `(G, T_cell)` matrix evaluator (v0.45.0)."""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import require_rust_core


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
    rows = require_rust_core().evaluate_single_diode_matrix_rs(
        float(isc_ref), float(voc_ref), float(rs), float(rsh), float(gamma),
        float(mu_isc_a_per_c), float(mu_gamma), float(ncels), conditions, rp0_opt, float(rp_exp),
    )
    return {
        "backend": "rust_single_diode_matrix",
        "count": len(rows),
        "points": [
            {"g_wm2": float(g), "t_cell_c": float(tc), "pmp_w": round(float(r[0]), 4), "vmp_v": round(float(r[1]), 4), "imp_a": round(float(r[2]), 4), "voc_v": round(float(r[3]), 4), "isc_a": round(float(r[4]), 4)}
            for (g, tc), r in zip(conditions, rows)
        ],
    }

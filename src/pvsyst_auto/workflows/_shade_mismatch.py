"""3-Bypass-Diode (Full-Cell / Half-Cut 2x3) String Electrical Mismatch Engine (native Rust)."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo


def simulate_string_electrical_mismatch(
    *,
    latitude_deg: float,
    table_quads: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
    mppt_groups: list[int] | None = None,
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    cell_layout: str = "half_cut",
    pvsyst_frame: bool = True,
    mlpe_eta: float = 0.988,
    tracker_meta: list[tuple[bool, float, float, bool]] | None = None,
    skip_string_compare: bool = False,
) -> dict[str, Any]:
    """Run 3-bypass-diode SAH-BVH electrical mismatch analysis comparing String Inverter vs Shade-Aware MPPT vs MLPE."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if cell_layout not in ("half_cut", "full_cell"):
        raise ValueError("cell_layout must be 'half_cut' or 'full_cell'")
    if isinstance(mlpe_eta, bool) or not math.isfinite(float(mlpe_eta)) or not (0.85 <= float(mlpe_eta) <= 1.0):
        raise ValueError("mlpe_eta must be finite in [0.85, 1.0]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, _ = generate_clear_sky_meteo(float(latitude_deg))
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not math.isfinite(float(gv)):
            raise ValueError(f"ghi_8760[{h}] must be finite")
        if not math.isfinite(float(dv)):
            raise ValueError(f"dhi_8760[{h}] must be finite")
    n_tbl = len(table_quads)
    raw_groups = list(mppt_groups) if mppt_groups is not None else [0] * n_tbl
    if len(raw_groups) != n_tbl:
        raise ValueError("mppt_groups length must match table_quads length")
    if any(isinstance(g, bool) or not isinstance(g, int) or g < 0 for g in raw_groups):
        raise ValueError("mppt_groups must contain non-negative integers")
    if tracker_meta is not None and len(tracker_meta) != n_tbl:
        raise ValueError("tracker_meta length must match table_quads length")
    uniq = {g: idx for idx, g in enumerate(sorted(set(raw_groups)))}
    compact_groups = [uniq[g] for g in raw_groups]
    trk_list = list(tracker_meta) if tracker_meta is not None else [(False, 0.35, 55.0, True)] * n_tbl
    obs = list(obstacle_tris or [])

    rs = require_rust_core()
    lin_pct, elec_pct, profs, (ov_lin, ov_seq, ov_mppt, ov_mlpe, mism_r) = rs.simulate_string_electrical_mismatch_rs(
        float(latitude_deg), ghi_8760, dhi_8760, table_quads, obs, compact_groups,
        cell_layout, bool(pvsyst_frame), float(mlpe_eta), trk_list, bool(skip_string_compare),
    )

    return {
        "enabled": True,
        "backend": "rust_diode_mismatch",
        "cell_layout": cell_layout,
        "table_count": n_tbl,
        "overall_linear_loss_pct": round(float(ov_lin), 3),
        "overall_electrical_loss_pct": round(float(ov_seq), 3),
        "mismatch_amplification_ratio": round(float(mism_r), 3),
        "architecture_comparison": {
            "string_inverter_loss_pct": round(float(ov_seq), 3),
            "shade_aware_mppt_loss_pct": round(float(ov_mppt), 3),
            "mlpe_optimizer_loss_pct": round(float(ov_mlpe), 3),
            "shade_mppt_recovery_pct_pts": round(float(ov_seq - ov_mppt), 3),
            "mlpe_recovery_pct_pts": round(float(ov_seq - ov_mlpe), 3),
        },
        "table_linear_loss_pct": [round(float(x), 3) for x in lin_pct],
        "table_electrical_loss_pct": [round(float(x), 3) for x in elec_pct],
        "table_mismatch_profiles_24d": profs,
    }

"""Deterministic uneven MPPT subarray allocator preserving physical inverter identity and electrical limits."""
from __future__ import annotations

from typing import Any


def allocate_uneven_mppt_subarrays(
    *,
    n_mod_serie: int,
    n_string_ch: int,
    n_inverter: int,
    mppt_per_inverter: int,
    ac_kw_per_inverter: float,
    orientation_id: int,
    next_ps_id: int = 0,
    label_prefix: str = "Subarray",
    max_parallel_per_mppt: int | None = None,
    mppt_op_limit_a: float | None = None,
    declared_uniform_isc_a: float | None = None,
    mod_op_a: float | None = None,
    mod_sc_a: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Split a non-divisible string count across physical inverters/MPPTs into PVsyst-valid subarrays.

    Distributes ``n_string_ch`` across ``total_mppt = n_inverter * mppt_per_inverter`` so every MPPT
    carries either ``q = n_string_ch // total_mppt`` or ``q + 1`` strings, using dedicated subarrays
    for uniform inverters and at most one ``power_sharing_inverter_id`` shared inverter for the
    remainder MPPTs. Validates input-count and operating/short-circuit current limits for the
    heavier ``q + 1`` strings/MPPT load before emitting.
    """
    total_mppt = n_inverter * mppt_per_inverter
    if n_inverter < 1 or mppt_per_inverter < 1 or total_mppt < 2:
        raise ValueError(
            f"n_string_ch ({n_string_ch}) is not divisible by n_inv_mppt ({total_mppt}) "
            f"and only {total_mppt} total MPPT/inverter channel is configured (cannot split unevenly)"
        )
    q = n_string_ch // total_mppt
    r = n_string_ch % total_mppt
    if r == 0:
        raise ValueError("allocate_uneven_mppt_subarrays called on an already-divisible string count")
    if q < 1:
        raise ValueError(
            f"n_string_ch ({n_string_ch}) is smaller than total MPPTs ({total_mppt} = "
            f"{n_inverter}x{mppt_per_inverter}); reduce inverter count or specify explicit MPPT subarrays"
        )

    s_low = q
    s_high = q + 1
    if max_parallel_per_mppt is not None and s_high > max_parallel_per_mppt:
        raise ValueError(
            f"Auto uneven MPPT split requires {s_high} strings/MPPT, exceeding inverter input limit "
            f"({max_parallel_per_mppt} inputs/MPPT)"
        )
    if mppt_op_limit_a is not None and mod_op_a is not None and s_high * mod_op_a > mppt_op_limit_a * 1.001:
        raise ValueError(
            f"Auto uneven MPPT split ({s_high} strings/MPPT = {s_high * mod_op_a:.1f} A) exceeds "
            f"inverter per-MPPT operating current limit ({mppt_op_limit_a:.1f} A)"
        )
    if declared_uniform_isc_a is not None and mod_sc_a is not None and s_high * mod_sc_a > declared_uniform_isc_a * 1.001:
        raise ValueError(
            f"Auto uneven MPPT split ({s_high} strings/MPPT = {s_high * mod_sc_a:.1f} A) exceeds "
            f"declared OND per-MPPT IscMax ({declared_uniform_isc_a:.1f} A)"
        )

    full_high_invs = r // mppt_per_inverter
    rem_mppts = r % mppt_per_inverter
    full_low_invs = n_inverter - full_high_invs - (1 if rem_mppts > 0 else 0)
    p_uni = round(ac_kw_per_inverter / mppt_per_inverter, 2)
    if p_uni <= 0:
        raise ValueError("Uniform MPPT nominal AC allocation must remain positive")

    out: list[dict[str, Any]] = []
    parts_desc: list[str] = []

    if full_low_invs > 0:
        m_cnt = full_low_invs * mppt_per_inverter
        out.append({
            "orientation_id": orientation_id,
            "n_mod_serie": n_mod_serie,
            "n_string_ch": m_cnt * s_low,
            "n_inv_mppt": m_cnt,
            "n_inverter": full_low_invs,
            "power_sharing_inverter_id": -1,
            "pnom_ac_in_mppt": p_uni,
            "label": f"{label_prefix}_UniformLow",
        })
        parts_desc.append(f"{full_low_invs} inv x {mppt_per_inverter} MPPT @ {s_low} str")

    if full_high_invs > 0:
        m_cnt = full_high_invs * mppt_per_inverter
        out.append({
            "orientation_id": orientation_id,
            "n_mod_serie": n_mod_serie,
            "n_string_ch": m_cnt * s_high,
            "n_inv_mppt": m_cnt,
            "n_inverter": full_high_invs,
            "power_sharing_inverter_id": -1,
            "pnom_ac_in_mppt": p_uni,
            "label": f"{label_prefix}_UniformHigh",
        })
        parts_desc.append(f"{full_high_invs} inv x {mppt_per_inverter} MPPT @ {s_high} str")

    if rem_mppts > 0:
        low_mppts = mppt_per_inverter - rem_mppts
        s_shared = rem_mppts * s_high + low_mppts * s_low
        p_high = round(ac_kw_per_inverter * (s_high / s_shared), 2)
        p_low = round(ac_kw_per_inverter * (s_low / s_shared), 2)
        if low_mppts == 1:
            p_low = round(ac_kw_per_inverter - rem_mppts * p_high, 2)
        elif rem_mppts == 1:
            p_high = round(ac_kw_per_inverter - low_mppts * p_low, 2)
        else:
            # Work in whole cents so the exact-sum test has no float tolerance.
            target = round(100 * round(ac_kw_per_inverter, 2))
            high, low = round(100 * p_high), round(100 * p_low)
            best = min(
                ((abs(dh) + abs(dl), high + dh, low + dl)
                 for dh in range(-3, 4) for dl in range(-3, 4)
                 if high + dh > 0 and low + dl > 0
                 and rem_mppts * (high + dh) + low_mppts * (low + dl) == target),
                default=None,
            )
            if best is not None:
                _, high, low = best
                p_high, p_low = high / 100, low / 100
            else:
                # The channel counts may have no exact solution in cents.
                p_high = round(ac_kw_per_inverter * (s_high / s_shared), 4)
                p_low = round((ac_kw_per_inverter - rem_mppts * p_high) / low_mppts, 4)
                if abs(rem_mppts * p_high + low_mppts * p_low - ac_kw_per_inverter) >= 1e-3:
                    raise ValueError("Shared MPPT nominal AC allocation cannot conserve inverter power")
        if p_high <= 0 or p_low <= 0:
            raise ValueError("Shared MPPT nominal AC allocation must remain positive")
        out.append({
            "orientation_id": orientation_id,
            "n_mod_serie": n_mod_serie,
            "n_string_ch": rem_mppts * s_high,
            "n_inv_mppt": rem_mppts,
            "n_inverter": 1,
            "power_sharing_inverter_id": next_ps_id,
            "pnom_ac_in_mppt": p_high,
            "label": f"{label_prefix}_SharedHigh",
        })
        out.append({
            "orientation_id": orientation_id,
            "n_mod_serie": n_mod_serie,
            "n_string_ch": low_mppts * s_low,
            "n_inv_mppt": low_mppts,
            "n_inverter": 1,
            "power_sharing_inverter_id": next_ps_id,
            "pnom_ac_in_mppt": p_low,
            "label": f"{label_prefix}_SharedLow",
        })
        parts_desc.append(f"1 shared inv ({rem_mppts} MPPT @ {s_high} str + {low_mppts} MPPT @ {s_low} str)")

    suffix = (
        " (assumes uniform per-MPPT input capacity; specify explicit power-sharing subarrays if hardware MPPT input counts are asymmetric)"
        if mppt_per_inverter >= 2
        else ""
    )
    note = (
        f"Auto-split {n_string_ch} strings across {n_inverter} physical inverter(s) ({total_mppt} MPPTs): "
        + " + ".join(parts_desc)
        + suffix
    )
    return out, note

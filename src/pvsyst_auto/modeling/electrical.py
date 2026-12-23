"""Physical inverter accounting, per-orientation reconciliation, and regular fixed-array co-solver."""
from __future__ import annotations

from collections import defaultdict
import math
from typing import Any

from pvsyst_auto.modeling.contracts import OrientationReconciliation, PhysicalInverter


def _subarray_orientations(sub: dict[str, Any]) -> tuple[int, ...]:
    raw = sub.get("orientation_ids")
    if isinstance(raw, (list, tuple)) and raw:
        return tuple(sorted({int(x) for x in raw}))
    return (int(sub.get("orientation_id", 1)),)


def build_physical_inverters(
    subarrays: list[dict[str, Any]],
    *,
    ond_name: str,
    pnom_ac_kw: float,
    mppt_per_inv: int,
    pnom_w: float,
) -> list[PhysicalInverter]:
    """Group subarrays into physical inverter ledger entries so shared inverters count AC power exactly once."""
    inverters: list[PhysicalInverter] = []
    shared_groups: dict[int, list[tuple[int, dict[str, Any]]]] = defaultdict(list)

    for idx, sub in enumerate(subarrays, start=1):
        ps_id = int(sub.get("power_sharing_inverter_id", -1))
        if ps_id >= 0:
            shared_groups[ps_id].append((idx, sub))
            continue
        n_inv = int(sub.get("n_inverter") or 1)
        n_str = int(sub["n_string_ch"])
        avail_mppt = n_inv * mppt_per_inv
        raw_mppt = sub.get("n_inv_mppt")
        used_mppt = min(int(raw_mppt), n_str) if (raw_mppt is not None and int(raw_mppt) > 0) else None
        mods = int(sub["n_mod_serie"]) * n_str
        dc_kw = round(mods * pnom_w / 1000.0, 3)
        ac_kw = round(n_inv * pnom_ac_kw, 4)
        inverters.append(
            PhysicalInverter(
                inverter_id=f"inv_ded_{idx}",
                ond_name=ond_name,
                unit_count=n_inv,
                unit_pnom_ac_kw=round(pnom_ac_kw, 4),
                total_pnom_ac_kw=ac_kw,
                mppt_per_unit=mppt_per_inv,
                available_mppt_total=avail_mppt,
                used_mppt_total=used_mppt,
                used_mppt_per_unit=(used_mppt // n_inv) if (used_mppt is not None and n_inv > 0 and used_mppt % n_inv == 0) else None,
                shared_across_subarrays=False,
                power_sharing_group_id=-1,
                subarray_indices=(idx,),
                orientations=_subarray_orientations(sub),
                wired_modules=mods,
                wired_dc_kw=dc_kw,
                dc_ac_ratio=round(dc_kw / max(0.001, ac_kw), 4),
            )
        )

    for ps_id in sorted(shared_groups):
        members = shared_groups[ps_id]
        unit_count = max(int(s.get("n_inverter") or 1) for _, s in members)
        avail_mppt = unit_count * mppt_per_inv
        raw_mppts = [s.get("n_inv_mppt") for _, s in members]
        if all(m is not None and int(m) > 0 for m in raw_mppts):
            used_mppt_total: int | None = sum(min(int(s["n_inv_mppt"]), int(s["n_string_ch"])) for _, s in members)
        else:
            used_mppt_total = None
        mods = sum(int(s["n_mod_serie"]) * int(s["n_string_ch"]) for _, s in members)
        dc_kw = round(mods * pnom_w / 1000.0, 3)
        ac_kw = round(unit_count * pnom_ac_kw, 4)
        orients = tuple(sorted({oid for _, s in members for oid in _subarray_orientations(s)}))
        inverters.append(
            PhysicalInverter(
                inverter_id=f"inv_shared_{ps_id}",
                ond_name=ond_name,
                unit_count=unit_count,
                unit_pnom_ac_kw=round(pnom_ac_kw, 4),
                total_pnom_ac_kw=ac_kw,
                mppt_per_unit=mppt_per_inv,
                available_mppt_total=avail_mppt,
                used_mppt_total=used_mppt_total,
                used_mppt_per_unit=(used_mppt_total // unit_count) if (used_mppt_total is not None and unit_count > 0 and used_mppt_total % unit_count == 0) else None,
                shared_across_subarrays=True,
                power_sharing_group_id=ps_id,
                subarray_indices=tuple(i for i, _ in members),
                orientations=orients,
                wired_modules=mods,
                wired_dc_kw=dc_kw,
                dc_ac_ratio=round(dc_kw / max(0.001, ac_kw), 4),
            )
        )

    return inverters


def build_orientation_reconciliation(
    clusters: list[dict[str, Any]],
    subarrays: list[dict[str, Any]],
    *,
    module_area_m2: float,
    pnom_w: float,
    source: str,
) -> list[OrientationReconciliation]:
    """Reconcile per-orientation available slots, installed modules, wired modules, and areas."""
    by_oid_subs: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for sub in subarrays:
        by_oid_subs[int(sub.get("orientation_id", 1))].append(sub)

    reconciled: list[OrientationReconciliation] = []
    for cl in sorted(clusters, key=lambda x: int(x["orientation_id"])):
        oid = int(cl["orientation_id"])
        subs = by_oid_subs.get(oid, [])
        avail_slots = int(cl["available_slots"])
        installed = int(cl["installed_modules"])
        wired = sum(int(s["n_mod_serie"]) * int(s["n_string_ch"]) for s in subs)
        n_str = sum(int(s["n_string_ch"]) for s in subs)
        s_len = int(subs[0]["n_mod_serie"]) if subs and len({int(s["n_mod_serie"]) for s in subs}) == 1 else (
            int(subs[0]["n_mod_serie"]) if subs else None
        )
        unwired = max(0, avail_slots - wired)
        reason: str | None = None
        if unwired > 0:
            if wired == 0:
                reason = "orientation capacity is below the minimum valid string length"
            elif source == "pvc":
                reason = (
                    f"{unwired} spare slot(s) in imported .pvc geometry cannot form another full "
                    f"{s_len}-module string (3D tables kept intact)"
                )
            else:
                reason = f"{unwired} empty slot(s) left unwired to keep uniform {s_len}-module strings"
        collector_area = round(float(cl.get("collector_area_m2") or (installed * module_area_m2)), 2)
        elec_area = round(wired * module_area_m2, 2)
        reconciled.append(
            OrientationReconciliation(
                orientation_id=oid,
                label=str(cl.get("label") or f"Orient_{oid}"),
                tilt_deg=round(float(cl.get("tilt_deg", 0.0)), 2),
                azimuth_deg=round(float(cl.get("azimuth_deg", 0.0)), 2),
                table_count=int(cl.get("table_count", 0)),
                available_slots=avail_slots,
                installed_modules=installed,
                wired_modules=wired,
                unwired_slots=unwired,
                unwired_reason=reason,
                recommended_string_length=s_len,
                recommended_strings=n_str,
                collector_area_m2=collector_area,
                electrical_area_m2=elec_area,
                max_dc_kw=round(avail_slots * pnom_w / 1000.0, 3),
                wired_dc_kw=round(wired * pnom_w / 1000.0, 3),
            )
        )
    return reconciled


def solve_regular_fixed_dimensions(
    wired_modules: int,
    *,
    locked_shed_count: int | None,
    locked_rows: int | None,
    locked_cols: int | None,
    series_modules: int,
    slot_policy: str,
) -> tuple[dict[str, int] | None, int, str | None]:
    """Resolve (shed_count, module_rows, module_columns) matching wired_modules without altering locked dims.

    Returns (dims_dict_or_none, available_slots, error_message_or_none).
    """
    if wired_modules < 1:
        return None, 0, "Resolved design has 0 wired modules."

    # Case 1: All three dimensions explicitly locked by caller.
    if locked_shed_count is not None and locked_rows is not None and locked_cols is not None:
        avail = locked_shed_count * locked_rows * locked_cols
        dims = {"shed_count": locked_shed_count, "module_rows": locked_rows, "module_columns": locked_cols}
        if wired_modules > avail:
            return None, avail, (
                f"Locked 3D grid ({locked_shed_count}x{locked_rows}x{locked_cols} = {avail} slots) "
                f"is smaller than required electrical modules ({wired_modules})."
            )
        if wired_modules < avail and slot_policy == "locked":
            return None, avail, (
                f"{avail} locked module slots ({locked_shed_count}x{locked_rows}x{locked_cols}) "
                f"cannot be fully wired with {series_modules}-module strings ({wired_modules} wired, "
                f"{avail - wired_modules} leftover); unlock one dimension or set slot_policy='allow_empty_slots'."
            )
        return dims, avail, None

    # Case 2: At least one dimension unlocked -> enforce every non-None lock simultaneously.
    row_candidates = [locked_rows] if locked_rows is not None else [2, 3, 4, 1, 5, 6]
    best_exact: tuple[tuple[int, int, int, int], dict[str, int]] | None = None

    def _check_and_score_exact(sheds: int, rows: int, cols: int) -> None:
        nonlocal best_exact
        if not (1 <= sheds <= 1000 and 1 <= rows <= 20 and 1 <= cols <= 500):
            return
        if locked_shed_count is not None and sheds != locked_shed_count:
            return
        if locked_rows is not None and rows != locked_rows:
            return
        if locked_cols is not None and cols != locked_cols:
            return
        if sheds * rows * cols != wired_modules:
            return
        str_aligned = 1 if (rows * cols) % series_modules == 0 or cols % series_modules == 0 else 0
        aspect_pen = abs(cols - max(12, min(40, series_modules)))
        shed_pen = abs(sheds - max(2, min(30, round(math.sqrt(max(1, wired_modules // max(1, rows)))))))
        score = (str_aligned, -abs(rows - 2) * 10 - aspect_pen - shed_pen, -abs(cols - 24), -sheds)
        cand = {"shed_count": sheds, "module_rows": rows, "module_columns": cols}
        if best_exact is None or score > best_exact[0]:
            best_exact = (score, cand)

    if locked_shed_count is not None and locked_cols is not None:
        denom = locked_shed_count * locked_cols
        if denom > 0 and wired_modules % denom == 0:
            _check_and_score_exact(locked_shed_count, wired_modules // denom, locked_cols)
    else:
        for rows in row_candidates:
            if rows < 1 or rows > 20 or wired_modules % rows != 0:
                continue
            rem = wired_modules // rows
            if locked_shed_count is not None:
                if rem % locked_shed_count == 0:
                    _check_and_score_exact(locked_shed_count, rows, rem // locked_shed_count)
            elif locked_cols is not None:
                if rem % locked_cols == 0:
                    _check_and_score_exact(rem // locked_cols, rows, locked_cols)
            else:
                limit = int(math.isqrt(rem))
                for d in range(1, limit + 1):
                    if rem % d != 0:
                        continue
                    _check_and_score_exact(d, rows, rem // d)
                    _check_and_score_exact(rem // d, rows, d)

    if best_exact is not None:
        dims = best_exact[1]
        return dims, dims["shed_count"] * dims["module_rows"] * dims["module_columns"], None

    # Under allow_empty_slots/auto, if locked dims prevent an exact divisor, choose minimum-waste avail >= wired_modules.
    if slot_policy != "locked":
        best_spare: tuple[tuple[int, int, int, int], dict[str, int], int] | None = None
        if locked_shed_count is not None and locked_cols is not None:
            denom = locked_shed_count * locked_cols
            rows = math.ceil(wired_modules / max(1, denom))
            if 1 <= rows <= 20:
                avail = locked_shed_count * rows * locked_cols
                best_spare = ((-(avail - wired_modules), -abs(rows - 2), -rows, 0), {"shed_count": locked_shed_count, "module_rows": rows, "module_columns": locked_cols}, avail)
        else:
            for rows in row_candidates:
                if not (1 <= rows <= 20):
                    continue
                if locked_shed_count is not None:
                    cols = math.ceil(wired_modules / max(1, locked_shed_count * rows))
                    if 1 <= cols <= 500:
                        avail = locked_shed_count * rows * cols
                        sc = (-(avail - wired_modules), -abs(rows - 2), -abs(cols - 24), -locked_shed_count)
                        if best_spare is None or sc > best_spare[0]:
                            best_spare = (sc, {"shed_count": locked_shed_count, "module_rows": rows, "module_columns": cols}, avail)
                elif locked_cols is not None:
                    sheds = math.ceil(wired_modules / max(1, rows * locked_cols))
                    if 1 <= sheds <= 1000:
                        avail = sheds * rows * locked_cols
                        sc = (-(avail - wired_modules), -abs(rows - 2), -sheds, 0)
                        if best_spare is None or sc > best_spare[0]:
                            best_spare = (sc, {"shed_count": sheds, "module_rows": rows, "module_columns": locked_cols}, avail)
                else:
                    # Both shed_count and module_columns unlocked (e.g., odd wired_modules with locked_rows=2).
                    max_s = min(1000, max(1, math.ceil(wired_modules / max(1, rows))))
                    for sheds in range(1, max_s + 1):
                        cols = math.ceil(wired_modules / max(1, sheds * rows))
                        if not (1 <= cols <= 500):
                            continue
                        avail = sheds * rows * cols
                        aspect_pen = abs(cols - max(12, min(40, series_modules)))
                        sc = (-(avail - wired_modules), -abs(rows - 2) * 10 - aspect_pen, -abs(cols - 24), -sheds)
                        if best_spare is None or sc > best_spare[0]:
                            best_spare = (sc, {"shed_count": sheds, "module_rows": rows, "module_columns": cols}, avail)
        if best_spare is not None:
            return best_spare[1], best_spare[2], None

    return None, 0, (
        f"Cannot factor {wired_modules} wired modules into valid regular 3D shed dimensions "
        f"while preserving locked values (shed_count={locked_shed_count}, module_rows={locked_rows}, "
        f"module_columns={locked_cols})."
    )

"""Workflow adapter hydrating run_house_task requests that supply auto_layout."""
from __future__ import annotations
import copy
import math
from typing import Any
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.sizing import inspect_pan_ond_envelope, suggest_sizing
from pvsyst_auto.scene.author import caller_geometry, module_profile
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.pvobject import objects, pan_validation_fields
from pvsyst_auto.project.synthesize import DEFAULT_OND_NAME, DEFAULT_PAN_NAME
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._house_capacity import inverter_capacity, physical_inverters
def read_ond_electrical_limits(components, ond_name: str, *, common_dc_bus: bool = False) -> dict[str, Any] | None:
    """Read PNomConv, NbMPPT, and max parallel strings/MPPT via electrical_inventory."""
    for library in ("workspace", "builtin"):
        if library == "builtin" and components.builtin is None:
            continue
        ond_path = components._path("OND", ond_name, library)
        if not ond_path.is_file():
            continue
        raw = components._read(ond_path)
        inspected = components._inspect("OND", raw)
        if inspected["format"] != "text" or inspected["structural_errors"]:
            raise ValueError(f"OND {ond_name!r} is binary or structurally invalid")
        _, ond_text = components._text("OND", raw)
        fields = electrical_inventory("OND", ond_text).get("fields") or {}
        pnom_e = fields.get("PNomConv") or {}
        if pnom_e.get("status") != "declared" or float(pnom_e["value"]) <= 0:
            raise ValueError(f"OND {ond_name!r} does not declare a valid positive PNomConv")
        p_ac_kw = float(pnom_e["value"])
        mppt_e = fields.get("NbMPPT") or {}
        if mppt_e.get("status") == "invalid":
            raise ValueError(f"OND {ond_name!r} declares invalid NbMPPT")
        nb_mppt_declared = mppt_e.get("status") == "declared"
        if nb_mppt_declared:
            nb_mppt = int(float(mppt_e["value"]))
            if nb_mppt < 1:
                raise ValueError(f"OND {ond_name!r} declares invalid NbMPPT={mppt_e['value']!r}; must be >= 1")
        else:
            nb_mppt = 1
        in_e = fields.get("NbInputs") or {}
        if in_e.get("status") == "invalid":
            raise ValueError(f"OND {ond_name!r} declares invalid NbInputs")
        nb_inputs_declared = in_e.get("status") == "declared"
        if nb_inputs_declared:
            nb_inputs = int(float(in_e["value"]))
            if nb_inputs < 1 or nb_inputs < nb_mppt:
                raise ValueError(f"OND {ond_name!r} declares invalid NbInputs={in_e['value']!r} (must be >= NbMPPT={nb_mppt})")
        else:
            nb_inputs = nb_mppt
        idc_e = fields.get("IDCMax") or {}
        if idc_e.get("status") == "invalid":
            raise ValueError(f"OND {ond_name!r} declares invalid IDCMax")
        idc_max_declared = idc_e.get("status") == "declared"
        if idc_max_declared:
            idc_max_a = float(idc_e["value"])
            if idc_max_a <= 0:
                raise ValueError(f"OND {ond_name!r} declares non-positive IDCMax={idc_e['value']!r}")
        else:
            idc_max_a = None
        external_combiner_capable = bool(
            idc_max_declared and ((nb_mppt_declared and nb_mppt == 1) or common_dc_bus is True)
        )
        return {
            "pnom_ac_kw": p_ac_kw,
            "nb_mppt": nb_mppt,
            "nb_inputs": nb_inputs,
            "max_parallel_per_mppt": max(1, nb_inputs // nb_mppt),
            "nb_mppt_declared": nb_mppt_declared,
            "nb_inputs_declared": nb_inputs_declared,
            "idc_max_declared": idc_max_declared,
            "idc_max_a": idc_max_a,
            "external_combiner_capable": external_combiner_capable,
        }
    return None
def _pick_mppt_allocation(
    n_str: int,
    *,
    n_inv: int,
    nb_mppt: int,
    max_parallel: int,
    ond_ac_kw: float,
    max_mppt_per_inv: int | None = None,
) -> dict[str, Any] | None:
    m_cap = min(nb_mppt, max_mppt_per_inv) if max_mppt_per_inv is not None else nb_mppt
    pnom_per_mppt = round(ond_ac_kw / max(1, nb_mppt), 4)
    if nb_mppt > 1 and m_cap >= 1:
        for m in range(m_cap, 0, -1):
            tot_m = n_inv * m
            if n_str % tot_m == 0 and 1 <= (n_str // tot_m) <= max_parallel:
                return {
                    "n_inverter": n_inv,
                    "n_inv_mppt": tot_m,
                    "independent_mppt": True,
                    "pnom_ac_in_mppt": pnom_per_mppt,
                }
    if max_mppt_per_inv is None and n_str % n_inv == 0 and 1 <= (n_str // n_inv) <= nb_mppt * max_parallel:
        return {
            "n_inverter": n_inv,
            "n_inv_mppt": 1,
            "independent_mppt": False,
            "pnom_ac_in_mppt": round(ond_ac_kw, 4),
        }
    return None
def _validate_circuit_counts(s: dict[str, Any], *, allow_missing: bool = False) -> None:
    for key in ("n_inverter", "n_string_ch", "n_inv_mppt"):
        if allow_missing and (key not in s or s.get(key) is None):
            continue
        value = s.get(key)
        if type(value) is not int or value <= 0:
            raise ValueError(f"Subarray {s.get('subarray_id')} requires positive n_inverter, n_string_ch, and n_inv_mppt")


def verify_roof_circuit(
    subarrays: list[dict[str, Any]],
    *,
    expected_inv_count: int | None = None,
    expected_ac_kw: float | None = None,
    ond_ac_kw: float,
    nb_mppt: int,
    max_parallel: int,
    grid_ac_limit: float | None = None,
) -> tuple[int, float]:
    """Count physical inverters/MPPT utilization and reject inconsistent circuits."""
    shared_groups: dict[int, list[dict[str, Any]]] = {}
    phys_inv = 0
    for s in subarrays:
        _validate_circuit_counts(s)
        gid = int(s.get("power_sharing_inverter_id", -1))
        n_inv = int(s["n_inverter"])
        n_str = int(s["n_string_ch"])
        n_mppt = int(s["n_inv_mppt"])
        indep = bool(s.get("independent_mppt"))
        if gid >= 0:
            shared_groups.setdefault(gid, []).append(s)
        else:
            phys_inv += n_inv
            if indep:
                if n_mppt % n_inv != 0 or n_mppt // n_inv > nb_mppt or n_str % n_mppt != 0 or n_str // n_mppt > max_parallel:
                    raise ValueError(f"Subarray {s['subarray_id']} exceeds inverter MPPT/input capacity")
            elif n_mppt != 1 or n_str % n_inv != 0 or n_str // n_inv > nb_mppt * max_parallel:
                raise ValueError(f"Subarray {s['subarray_id']} exceeds ordinary inverter string limit ({n_str // n_inv} strings/inverter; capacity {nb_mppt * max_parallel})")
    for gid, members in shared_groups.items():
        if len(members) < 2 or len({int(m["n_inverter"]) for m in members}) != 1:
            raise ValueError(f"Shared inverter group {gid} must have >= 2 members with identical n_inverter")
        group_inv = int(members[0]["n_inverter"])
        phys_inv += group_inv
        used_mppt_per_inv = 0
        for m in members:
            n_mppt = int(m["n_inv_mppt"])
            n_str = int(m["n_string_ch"])
            if not m.get("independent_mppt") or n_mppt % group_inv != 0 or n_str % n_mppt != 0 or n_str // n_mppt > max_parallel:
                raise ValueError(f"Shared group {gid} subarray {m['subarray_id']} has invalid MPPT string mapping")
            used_mppt_per_inv += n_mppt // group_inv
        if used_mppt_per_inv > nb_mppt:
            raise ValueError(f"Shared group {gid} uses {used_mppt_per_inv} MPPTs > inverter NbMPPT={nb_mppt}")
    phys_ac_kw = round(phys_inv * ond_ac_kw, 4)
    if expected_inv_count is not None and phys_inv != expected_inv_count:
        raise ValueError(f"Physical circuit inverter count ({phys_inv}) != sized count ({expected_inv_count})")
    if expected_ac_kw is not None and abs(phys_ac_kw - expected_ac_kw) > 1e-2:
        raise ValueError(f"Physical circuit AC rating ({phys_ac_kw} kW) != sized AC ({expected_ac_kw} kW)")
    if grid_ac_limit is not None and phys_ac_kw > grid_ac_limit + 1e-6:
        raise ValueError(f"EXCEEDS_GRID_AC_LIMIT: Physical circuit AC ({phys_ac_kw} kW) exceeds grid limit ({grid_ac_limit} kW)")
    return phys_inv, phys_ac_kw
def _physical_inverter_count(subarrays: list[dict[str, Any]]) -> int:
    """Count physical inverters across subarrays, counting each shared power-sharing group once."""
    return sum(int(row["n_inverter"]) for row in physical_inverters(subarrays))
def _divisors(n):
    for d in range(1, math.isqrt(n)+1):
        if n % d == 0:
            yield d
            if d != n//d:
                yield n//d
def _allocate_unequal(subs, pan, ond, wp, ac, mppt, parallel, sizing, lo, hi, extras):
    """Compare feasible physical circuits, not per-subarray inverter totals."""
    counts = [int(s["n_string_ch"]) for s in subs]
    if min(counts) < 1:
        raise ValueError("Both gable orientations require strings")
    dc = sum(n*int(s["n_mod_serie"])*wp/1000 for n, s in zip(counts, subs))
    wanted = int(sizing["inverter_count"]) if sizing is not None else None
    best = None
    def consider(physical, gid, allocations):
        nonlocal best
        ratio = dc/(physical*ac)
        if (wanted is not None and physical != wanted) or not lo <= ratio <= hi:
            return
        key = (abs(ratio-1.15), physical, gid < 0, -sum(a["n_inv_mppt"] for a in allocations))
        if best is None or key < best[0]:
            best = key, [{**s, "pan_name": pan, "ond_name": ond, "power_sharing_inverter_id": gid,
                          **a, **extras} for s, a in zip(subs, allocations)]
    if mppt >= 2:
        for n in sorted(_divisors(math.gcd(*counts))):
            options = [sorted((m for m in _divisors(k//n) if m < mppt and k//(n*m) <= parallel), reverse=True)
                       for k in counts]
            for m in options[0]:
                other = next((v for v in options[1] if m+v <= mppt), None)
                if other is not None:
                    consider(n, 0, [dict(n_inverter=n, n_inv_mppt=n*v, independent_mppt=True,
                                         pnom_ac_in_mppt=round(ac/mppt, 4)) for v in (m, other)])
    dedicated = [[a for n in sorted(_divisors(k))
                  if (a := _pick_mppt_allocation(k, n_inv=n, nb_mppt=mppt, max_parallel=parallel, ond_ac_kw=ac))]
                 for k in counts]
    for a in dedicated[0]:
        for b in dedicated[1]:
            consider(a["n_inverter"]+b["n_inverter"], -1, [a, b])
    if best is None:
        raise ValueError(f"Cannot allocate unequal roof strings {counts} within DC/AC band [{lo}, {hi}] on {ond}")
    return best[1]
def _group_allocations(counts, indices, *, nb_mppt, max_parallel, ond_ac_kw, group_id):
    from itertools import product
    if len(indices) < 2:
        return
    common = math.gcd(*(counts[i] for i in indices))
    for n_inv in sorted(_divisors(common)):
        opts = [[m for m in range(1, nb_mppt + 1)
                 if counts[i] % (n_inv*m) == 0 and counts[i]//(n_inv*m) <= max_parallel]
                for i in indices]
        if any(not x for x in opts):
            continue
        for picked in product(*opts):
            if sum(picked) > nb_mppt:
                continue
            yield [
                {"index": i, "power_sharing_inverter_id": group_id, "n_inverter": n_inv,
                 "n_inv_mppt": n_inv*m, "independent_mppt": True,
                 "pnom_ac_in_mppt": round(ond_ac_kw/max(1, nb_mppt), 4)}
                for i, m in zip(indices, picked)
            ]
def _multi_orientation_allocations(subs, *, pan_name, ond_name, mod_wp, ond_ac_kw,
                                   nb_mppt, max_parallel, sizing_rec,
                                   min_dc_ac_ratio, max_dc_ac_ratio, extras):
    counts = [int(s["n_string_ch"]) for s in subs]
    if any(k < 1 for k in counts):
        raise ValueError("Every roof orientation requires at least one string")
    dc = sum(int(s["n_mod_serie"])*k*mod_wp/1000 for s, k in zip(subs, counts))
    wanted = int(sizing_rec["inverter_count"]) if sizing_rec else None
    best = None
    def evaluate(rows):
        physical = _physical_inverter_count(rows)
        ratio = dc/(physical*ond_ac_kw) if physical else 0
        if not min_dc_ac_ratio <= ratio <= max_dc_ac_ratio or wanted is not None and physical != wanted:
            return
        try:
            verify_roof_circuit(rows, expected_inv_count=wanted,
                expected_ac_kw=float(sizing_rec["installed_ac_kw"]) if sizing_rec else None,
                ond_ac_kw=ond_ac_kw, nb_mppt=nb_mppt, max_parallel=max_parallel)
        except ValueError:
            return
        key = (abs(ratio-1.15), physical,
               sum(int(r.get("power_sharing_inverter_id", -1)) < 0 for r in rows),
               -sum(int(r["n_inv_mppt"]) for r in rows))
        nonlocal best
        if best is None or key < best[0]:
            best = key, rows
    def decorate(raw):
        by_idx = {a.pop("index"): a for a in raw}
        return [{**s, "pan_name": pan_name, "ond_name": ond_name, **by_idx[i], **extras}
                for i, s in enumerate(subs)]
    def parts(left, gid=0, chosen=()):
        if not left:
            yield chosen
            return
        first, rest = left[0], left[1:]
        for n in _divisors(counts[first]):
            alloc = _pick_mppt_allocation(counts[first], n_inv=n, nb_mppt=nb_mppt,
                                          max_parallel=max_parallel, ond_ac_kw=ond_ac_kw)
            if alloc:
                yield from parts(rest, gid, (*chosen,
                    (first, [dict(index=first, power_sharing_inverter_id=-1, **alloc)])))
        if rest:
            from itertools import combinations
            for size in range(1, len(rest)+1):
                for extra in combinations(rest, size):
                    group = (first, *extra)
                    for alloc in _group_allocations(
                        counts, group, nb_mppt=nb_mppt, max_parallel=max_parallel,
                        ond_ac_kw=ond_ac_kw, group_id=gid):
                        yield from parts([i for i in left if i not in group], gid+1,
                                         (*chosen, (group, alloc)))
    # Evaluate the pure all-shared circuit first so a valid 3..8 face
    # solution is never hidden behind the bounded hybrid enumeration.
    all_indices = tuple(range(len(subs)))
    for alloc in _group_allocations(
        counts, all_indices, nb_mppt=nb_mppt, max_parallel=max_parallel,
        ond_ac_kw=ond_ac_kw, group_id=0,
    ):
        evaluate(decorate([*alloc]))
    for num, groups in enumerate(parts(list(range(len(subs))))):
        if num >= 20000:
            break
        raw = []
        for group, allocs in groups:
            idxs = (group,) if isinstance(group, int) else tuple(group)
            raw.extend({**a, "index": i} for i, a in zip(idxs, allocs))
        evaluate(decorate(raw))
    if best is None:
        raise ValueError(
            f"Cannot allocate {len(subs)} roof orientations {counts} within DC/AC band "
            f"[{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}] on {ond_name}"
        )
    return best[1]
def _bounded_trim_candidates(counts):
    counts = [int(k) for k in counts]
    if not 0 < len(counts) <= 8:
        return
    if len(counts) <= 2:
        limits = [15*k//100 for k in counts]
        if len(set(counts)) == 1:
            for drop in range(1, limits[0]+1):
                yield [k-drop for k in counts]
        else:
            for total in range(1, sum(limits)+1):
                for i in range(max(0, total-limits[1]), min(limits[0], total)+1):
                    yield [counts[0]-i, counts[1]-(total-i)]
        return
    limits = [min(k-1, 15*k//100) for k in counts]
    made = 0
    def distribute(pos, left, drops):
        nonlocal made
        if pos == len(counts):
            if left == 0:
                made += 1
                yield [k-d for k, d in zip(counts, drops)]
            return
        for d in range(min(limits[pos], left)+1):
            if made >= 200:
                return
            yield from distribute(pos+1, left-d, (*drops, d))
    for total in range(1, sum(limits)+1):
        for candidate in distribute(0, total, ()):
            yield candidate
            if made >= 200:
                return
def allocate_roof_subarrays(
    plan_subs: list[dict[str, Any]],
    *,
    pan_name: str,
    ond_name: str,
    mod_wp: float,
    ond_ac_kw: float,
    nb_mppt: int,
    max_parallel: int,
    sizing_rec: dict[str, Any] | None = None,
    loss_overrides: dict[str, Any] | None = None,
    min_dc_ac_ratio: float = 0.5,
    max_dc_ac_ratio: float = 2.2,
) -> list[dict[str, Any]]:
    """Build electrically consistent house subarray specs (shared inverter for odd-inverter domes)."""
    extras = dict(loss_overrides or {})
    if len(plan_subs) == 1:
        s0 = plan_subs[0]
        n_str, n_mod_serie = int(s0["n_string_ch"]), int(s0["n_mod_serie"])
        sub_dc_kw = n_mod_serie * n_str * mod_wp / 1000.0
        if sizing_rec is not None:
            n_inv = int(sizing_rec["inverter_count"])
            ratio = sub_dc_kw / (n_inv * ond_ac_kw)
            if not (min_dc_ac_ratio <= ratio <= max_dc_ac_ratio):
                raise ValueError(
                    f"Planned roof array ({n_str} strings, {sub_dc_kw:.2f} kWp) on {n_inv} x {ond_name} "
                    f"({n_inv * ond_ac_kw:.2f} kW AC) gives DC/AC={ratio:.3f}, outside [{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}]"
                )
            rec_m = int(sizing_rec.get("mppt_per_inverter") or nb_mppt)
            pnom_per_mppt = round(ond_ac_kw / max(1, nb_mppt), 4)
            if rec_m > 1 and n_str % (n_inv * rec_m) == 0 and 1 <= (n_str // (n_inv * rec_m)) <= max_parallel:
                alloc = {"n_inverter": n_inv, "n_inv_mppt": n_inv * rec_m, "independent_mppt": True, "pnom_ac_in_mppt": pnom_per_mppt}
            else:
                alloc = _pick_mppt_allocation(n_str, n_inv=n_inv, nb_mppt=nb_mppt, max_parallel=max_parallel, ond_ac_kw=ond_ac_kw)
            if alloc is None:
                raise ValueError(f"Cannot map {n_str} strings onto {n_inv} x {ond_name}")
        else:
            desired = max(1, round(sub_dc_kw / (ond_ac_kw * 1.15)))
            cands = []
            for d in range(1, max(n_str, desired * 2) + 1):
                a = _pick_mppt_allocation(n_str, n_inv=d, nb_mppt=nb_mppt, max_parallel=max_parallel, ond_ac_kw=ond_ac_kw)
                if a is not None:
                    ratio = sub_dc_kw / (d * ond_ac_kw)
                    if not (min_dc_ac_ratio <= ratio <= max_dc_ac_ratio):
                        continue
                    cands.append((abs(ratio - 1.15), abs(d - desired), not a["independent_mppt"], a))
            if not cands:
                min_inv_ratio = sub_dc_kw / ond_ac_kw
                raise ValueError(
                    f"Cannot allocate planned roof array ({n_str} strings, {sub_dc_kw:.2f} kWp) onto {ond_name} "
                    f"({ond_ac_kw:g} kW AC, {nb_mppt} MPPT x {max_parallel} max parallel strings/MPPT; "
                    f"1-inverter DC/AC={min_inv_ratio:.3f}, required band [{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}])"
                )
            alloc = min(cands, key=lambda x: x[:3])[3]
        built = [{
            "subarray_id": s0["subarray_id"], "orientation_id": s0["orientation_id"],
            "pan_name": pan_name, "ond_name": ond_name, "n_mod_serie": n_mod_serie,
            "n_string_ch": n_str, **alloc, **extras,
        }]
    elif len(plan_subs) == 2 and int(plan_subs[0]["n_string_ch"]) != int(plan_subs[1]["n_string_ch"]):
        built = _allocate_unequal(plan_subs, pan_name, ond_name, mod_wp, ond_ac_kw, nb_mppt, max_parallel,
                                  sizing_rec, min_dc_ac_ratio, max_dc_ac_ratio, extras)
    elif len(plan_subs) == 2:
        n_str_0 = int(plan_subs[0]["n_string_ch"])
        n_str_1 = int(plan_subs[1]["n_string_ch"])
        total_dc_kw = sum(int(s["n_mod_serie"]) * int(s["n_string_ch"]) * mod_wp / 1000.0 for s in plan_subs)
        desired = max(1, round(total_dc_kw / (ond_ac_kw * 1.15)))
        def _try_dome_count(n_inv_total: int) -> list[dict[str, Any]] | None:
            if n_inv_total % 2 == 0:
                n_per_side = n_inv_total // 2
                alloc = _pick_mppt_allocation(n_str_0, n_inv=n_per_side, nb_mppt=nb_mppt, max_parallel=max_parallel, ond_ac_kw=ond_ac_kw)
                if alloc is not None:
                    return [{
                        "subarray_id": s["subarray_id"], "orientation_id": s["orientation_id"],
                        "pan_name": pan_name, "ond_name": ond_name, "n_mod_serie": s["n_mod_serie"],
                        "n_string_ch": int(s["n_string_ch"]), "power_sharing_inverter_id": -1, **alloc, **extras,
                    } for s in plan_subs]
            if nb_mppt >= 2:
                alloc = _pick_mppt_allocation(
                    n_str_0, n_inv=n_inv_total, nb_mppt=nb_mppt, max_parallel=max_parallel,
                    ond_ac_kw=ond_ac_kw, max_mppt_per_inv=nb_mppt // 2,
                )
                if alloc is not None and alloc["independent_mppt"]:
                    return [{
                        "subarray_id": s["subarray_id"], "orientation_id": s["orientation_id"],
                        "pan_name": pan_name, "ond_name": ond_name, "n_mod_serie": s["n_mod_serie"],
                        "n_string_ch": int(s["n_string_ch"]), "power_sharing_inverter_id": 0, **alloc, **extras,
                    } for s in plan_subs]
            return None
        if sizing_rec is not None:
            built = _try_dome_count(int(sizing_rec["inverter_count"]))
            if built is None:
                raise ValueError(f"Cannot build balanced E-W dome circuit on {sizing_rec['inverter_count']} x {ond_name}")
            phys_inv = _physical_inverter_count(built)
            ratio = total_dc_kw / (phys_inv * ond_ac_kw)
            if not (min_dc_ac_ratio <= ratio <= max_dc_ac_ratio):
                raise ValueError(
                    f"Planned E-W dome ({n_str_0}+{n_str_1} strings, {total_dc_kw:.2f} kWp) on {phys_inv} x {ond_name} "
                    f"({phys_inv * ond_ac_kw:.2f} kW AC) gives DC/AC={ratio:.3f}, outside [{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}]"
                )
        else:
            dome_cands = []
            for n_tot in range(1, max(n_str_0 * 2, desired * 2) + 1):
                res = _try_dome_count(n_tot)
                if res is not None:
                    phys_inv = _physical_inverter_count(res)
                    ratio = total_dc_kw / (phys_inv * ond_ac_kw)
                    if not (min_dc_ac_ratio <= ratio <= max_dc_ac_ratio):
                        continue
                    dome_cands.append((abs(ratio - 1.15), abs(phys_inv - desired), res))
            if not dome_cands:
                raise ValueError(
                    f"Cannot allocate planned E-W dome ({n_str_0}+{n_str_1} strings, {total_dc_kw:.2f} kWp) onto {ond_name} "
                    f"({ond_ac_kw:g} kW AC, {nb_mppt} MPPT x {max_parallel} max parallel strings/MPPT; "
                    f"required DC/AC band [{min_dc_ac_ratio:.2f}, {max_dc_ac_ratio:.2f}])"
                )
            built = min(dome_cands, key=lambda x: x[:2])[2]
    elif 3 <= len(plan_subs) <= 8:
        built = _multi_orientation_allocations(
            plan_subs,
            pan_name=pan_name,
            ond_name=ond_name,
            mod_wp=mod_wp,
            ond_ac_kw=ond_ac_kw,
            nb_mppt=nb_mppt,
            max_parallel=max_parallel,
            sizing_rec=sizing_rec,
            min_dc_ac_ratio=min_dc_ac_ratio,
            max_dc_ac_ratio=max_dc_ac_ratio,
            extras=extras,
        )
    else:
        raise ValueError(f"Unsupported roof subarray count ({len(plan_subs)}); expected 1..8")
    verify_roof_circuit(
        built,
        expected_inv_count=(int(sizing_rec["inverter_count"]) if sizing_rec is not None else None),
        expected_ac_kw=(float(sizing_rec["installed_ac_kw"]) if sizing_rec is not None else None),
        ond_ac_kw=ond_ac_kw, nb_mppt=nb_mppt, max_parallel=max_parallel,
    )
    return built
def electrical_max_parallel_per_mppt(
    sizing: dict[str, Any] | None,
    fallback: int,
    *,
    external_combiner_capable: bool = False,
) -> int:
    """Cap parallel strings/MPPT by electrical MPPT operating & Isc limits (respecting the connector count unless the OND supports a combiner bus)."""
    cap = (sizing or {}).get("capacity") or {}
    mod_op = float(cap.get("module_max_operating_current_a") or 0.0)
    mod_sc = float(cap.get("module_max_short_circuit_current_a") or 0.0)
    mppt_op = float(cap.get("mppt_max_operating_current_a") or 0.0)
    mppt_sc = float(cap.get("mppt_max_short_circuit_current_a") or 0.0)
    if mod_op > 0.0 and mod_sc > 0.0 and mppt_op > 0.0 and mppt_sc > 0.0:
        elec_cap = int(min(100, mppt_op / mod_op, mppt_sc / mod_sc))
        return elec_cap if external_combiner_capable else min(fallback, elec_cap)
    return fallback
def _is_readable_pan(components, pan_name: str) -> bool:
    for library in ("workspace", "builtin"):
        if library == "builtin" and components.builtin is None:
            continue
        p = components._path("PAN", pan_name, library)
        if p.is_file():
            raw_pan = components._read(p)
            inspected = components._inspect("PAN", raw_pan)
            return inspected["format"] == "text" and not inspected["structural_errors"] and not inspected["known_value_errors"]
    return False
def _validate_pan_ond_envelope(
    store: VariantStore, components, *, pan_name: str, ond_name: str, n_mod_serie: int | None,
    target_dc_kw: float | None = None, electrical_basis=None, common_dc_bus=False, max_dc_ac_ratio=None, check_series=True,
) -> tuple[dict[str, Any] | None, int | None, int | None]:
    """Validate voltage/MPPT envelope via suggest_sizing and return (inv_limits, series_modules, eff_max_parallel)."""
    inv_limits = read_ond_electrical_limits(components, ond_name, common_dc_bus=common_dc_bus)
    if inv_limits is None or not _is_readable_pan(components, pan_name):
        return inv_limits, n_mod_serie, (inv_limits["max_parallel_per_mppt"] if inv_limits else None)
    if n_mod_serie is not None:
        env = inspect_pan_ond_envelope(store, pan_name=pan_name, ond_name=ond_name, electrical_basis=electrical_basis,
                                       **({"max_dc_ac_ratio": max_dc_ac_ratio} if max_dc_ac_ratio is not None else {}))
        if env.get("status") != "ready":
            if not check_series: return inv_limits, int(n_mod_serie), inv_limits["max_parallel_per_mppt"]
            raise ValueError("Roof auto_layout electrical validation failed: " + ("; ".join(str(i.get("message") or "") for i in (env.get("issues") or ())) or "blocked"))
        min_s, max_s = env["feasible_series_range"]
        if check_series and not (int(min_s) <= int(n_mod_serie) <= int(max_s)):
            raise ValueError(f"auto_layout.modules_per_string ({int(n_mod_serie)}) violates {pan_name}/{ond_name} voltage envelope [{int(min_s)}, {int(max_s)}]")
        eff_parallel = int(env["max_parallel_per_mppt"]) if inv_limits.get("external_combiner_capable") else min(inv_limits["max_parallel_per_mppt"], int(env["max_parallel_per_mppt"]))
        return inv_limits, int(n_mod_serie), eff_parallel
    eff_target = target_dc_kw if target_dc_kw is not None else round(max(1.0, inv_limits["pnom_ac_kw"] * 1.05), 2)
    sizing = suggest_sizing(
        store, pan_name=pan_name, ond_name=ond_name, target_dc_kw=eff_target, electrical_basis=electrical_basis,
        min_dc_ac_ratio=0.5, max_dc_ac_ratio=1.6 if max_dc_ac_ratio is None else max_dc_ac_ratio,
        capacity_tolerance_pct=20.0, allow_asymmetric_mppt=False)
    if sizing.get("status") != "ready":
        msgs = [str(i.get("message") or "") for i in (sizing.get("issues") or ())]
        raise ValueError("Roof auto_layout electrical validation failed: " + ("; ".join(msgs) or "blocked"))
    min_s, max_s = sizing["recommended"]["feasible_series_range"]
    resolved_s = int(sizing["recommended"]["series_modules"])
    if not (int(min_s) <= resolved_s <= int(max_s)):
        raise ValueError(
            f"auto_layout.modules_per_string ({resolved_s}) violates {pan_name}/{ond_name} voltage envelope [{int(min_s)}, {int(max_s)}]"
        )
    eff_parallel = electrical_max_parallel_per_mppt(
        sizing,
        inv_limits["max_parallel_per_mppt"],
        external_combiner_capable=bool(inv_limits.get("external_combiner_capable")),
    )
    return inv_limits, resolved_s, eff_parallel
def _roof_electrical_options(request):
    cfg = request.get("auto_layout") or {}
    ratio = cfg.get("max_dc_ac_ratio")
    if ratio is None:
        ratio = (request.get("electrical_basis") or {}).get("max_dc_ac_ratio")
    if ratio is not None and (type(ratio) not in (int, float) or not 0.5 < ratio <= 2.5):
        raise ValueError("Roof max_dc_ac_ratio must be a finite number in (0.5, 2.5]")
    combiner = (request.get("roof_evidence") or {}).get("dc_combiners") or {}
    return {"max_dc_ac_ratio": ratio, "common_dc_bus": combiner.get("common_dc_bus") is True}


def _note_external_combiner(summary, limits, rows, ond_name):
    if not limits.get("external_combiner_capable"):
        return
    inputs = limits["nb_inputs"]
    grouped = {}
    for i, row in enumerate(rows):
        gid = int(row.get("power_sharing_inverter_id", -1))
        group = ("shared", gid) if gid >= 0 else ("dedicated", i)
        grouped[group] = grouped.get(group, 0) + row["n_string_ch"] // row["n_inverter"]
    if any(n > inputs for n in grouped.values()):
        summary["external_dc_combiner_required"] = True
        summary.setdefault("warnings", []).append(
            f"External DC combiner required: {ond_name} has {inputs} DC input terminal(s) per inverter "
            f"for up to {max(grouped.values())} strings per inverter (declared IDCMax={limits['idc_max_a']:g} A). "
            "Verify external combining and terminal ratings; branch wiring is not modeled."
        )


def verify_explicit_roof_subarrays(store, components, req, rows, n_mod_serie, summary, elec_opts, *, check_series=True):
    ond_groups: dict[str, tuple[dict[str, Any], int, list[dict[str, Any]]]] = {}
    for idx_sub, sub in enumerate(rows, start=1):
        if not isinstance(sub, dict):
            continue
        raw_sid = sub.get("subarray_id")
        sub_pan = sub.get("pan_name") or req.get("pan_name") or DEFAULT_PAN_NAME
        sub_ond = sub.get("ond_name") or req.get("ond_name") or DEFAULT_OND_NAME
        sub_series = int(sub.get("n_mod_serie") or n_mod_serie)
        sub_limits, _, sub_max_par = _validate_pan_ond_envelope(
            store, components, pan_name=sub_pan, ond_name=sub_ond, n_mod_serie=sub_series,
            electrical_basis=req.get("electrical_basis"), **elec_opts, check_series=check_series,
        )
        if sub_limits is not None and sub_max_par is not None:
            n_inv = sub["n_inverter"] if sub.get("n_inverter") is not None else 1
            n_str = sub["n_string_ch"] if sub.get("n_string_ch") is not None else 1
            ps_id = int(sub.get("power_sharing_inverter_id", -1))
            indep = sub.get("independent_mppt")
            if indep is None:
                indep = (ps_id >= 0) or (sub.get("n_inv_mppt") is not None)
            default_mppt = (n_str if n_str % n_inv == 0 else n_inv) if indep else 1
            n_mppt = sub["n_inv_mppt"] if sub.get("n_inv_mppt") is not None else default_mppt
            norm_sub = {
                "subarray_id": raw_sid if raw_sid is not None else idx_sub, "n_inverter": n_inv, "n_inv_mppt": n_mppt,
                "n_string_ch": n_str, "independent_mppt": bool(indep), "power_sharing_inverter_id": ps_id,
            }
            prev = ond_groups.get(sub_ond)
            if prev is None:
                ond_groups[sub_ond] = (sub_limits, sub_max_par, [norm_sub])
            else:
                ond_groups[sub_ond] = (prev[0], min(prev[1], sub_max_par), [*prev[2], norm_sub])
    for grp_ond, (grp_limits, grp_par, grp_subs) in ond_groups.items():
        verify_roof_circuit(
            grp_subs, ond_ac_kw=grp_limits["pnom_ac_kw"], nb_mppt=grp_limits["nb_mppt"], max_parallel=grp_par,
        )
        _note_external_combiner(summary, grp_limits, grp_subs, grp_ond)

def _resolve_auto_layout_inputs(store: VariantStore, components, request: dict[str, Any]) -> tuple[dict[str, Any], int, dict[int, int] | None, int | None]:
    """Resolve physical module dimensions, modules_per_string, and optional fixed source totals."""
    auto_cfg = request["auto_layout"]
    if auto_cfg.get("auto_optimize_azimuth") and (
        request.get("source_project") is not None
        or request.get("source_variant") is not None
        or request.get("orientations") is not None
    ):
        raise ValueError(
            "auto_layout.auto_optimize_azimuth=True cannot be combined with source_project/source_variant or explicit orientations; "
            "omit them for zero-template synthesis so the optimized azimuth governs both 3D geometry and electrical orientation"
        )
    explicit_geom = caller_geometry(request.get("module_geometry"))
    source_proj = request.get("source_project")
    source_var = request.get("source_variant")
    exact_by_orient: dict[int, int] | None = None
    inferred_series: int | None = auto_cfg.get("modules_per_string")
    pan_name = request.get("pan_name") or DEFAULT_PAN_NAME
    ond_name = request.get("ond_name") or DEFAULT_OND_NAME
    if source_proj is not None and source_var is not None:
        raw_vc = store._read(store._path(source_proj, source_var))
        blocks = objects(raw_vc.decode("utf-8-sig"))
        subs = [b for b in blocks if b.object_type == "pvSubArray"]
        if not subs:
            raise ValueError("Source variant lacks pvSubArray for auto_layout")
        pan_name = subs[0].one("PVModule")[1]
        ond_name = subs[0].one("GInverter")[1]
        exact_by_orient = {}
        series_set = set()
        for b in subs:
            oid = int(b.one("NoOrientation")[1])
            ns = int(float(b.one("NModSerie")[1]))
            nstr = int(float(b.one("NStringCh")[1]))
            series_set.add(ns)
            exact_by_orient[oid] = exact_by_orient.get(oid, 0) + ns * nstr
        if inferred_series is None:
            if len(series_set) != 1:
                raise ValueError("Source subarrays use mixed NModSerie; specify auto_layout.modules_per_string")
            inferred_series = next(iter(series_set))
    pan_readable = False
    mod_geom = None
    for library in ("workspace", "builtin"):
        if library == "builtin" and components.builtin is None:
            continue
        p = components._path("PAN", pan_name, library)
        if p.is_file():
            raw_pan = components._read(p)
            inspected = components._inspect("PAN", raw_pan)
            if inspected["format"] == "text" and not inspected["structural_errors"] and not inspected["known_value_errors"]:
                pan_readable = True
                checked_geom = {**explicit_geom, "pan_filename": p.name} if explicit_geom else None
                mod_geom = module_profile(pan_validation_fields(components._text("PAN", raw_pan)[1]), checked_geom)
            break
    if mod_geom is None:
        if explicit_geom is None:
            if not source_proj:
                mod_geom = {
                    "name": "Standard 440Wp Roof Module",
                    "nom_power": 440.0,
                    "width_m": 1.134,
                    "length_m": 1.722,
                    "depth_m": 0.030,
                }
            else:
                raise ValueError(
                    f"PAN {pan_name!r} is binary or missing; provide module_geometry for roof auto_layout"
                )
        else:
            mod_geom = dict(explicit_geom)
    eff_max_parallel: int | None = None
    if not source_proj:
        raw_target = float(auto_cfg["target_dc_kw"]) if auto_cfg.get("target_dc_kw") is not None else None
        inv_limits, inferred_series, eff_max_parallel = _validate_pan_ond_envelope(
            store, components, pan_name=pan_name, ond_name=ond_name,
            n_mod_serie=inferred_series, target_dc_kw=raw_target,
            electrical_basis=request.get("electrical_basis"), **_roof_electrical_options(request),
        )
        if inferred_series is None:
            raise ValueError(
                "Specify auto_layout.modules_per_string when PAN or OND electrical specs are binary or unavailable"
            )
    elif inferred_series is None:
        raise ValueError(
            "Specify auto_layout.modules_per_string when PAN or OND electrical specs are binary or unavailable"
        )
    return mod_geom, inferred_series, exact_by_orient, eff_max_parallel
def _plan_auto_layout_dispatch(*, workspace, auto_layout, module_geometry, modules_per_string, existing_house, existing_obstacles, shading_mode, exact_modules_by_orient):
    if isinstance(auto_layout, dict) and auto_layout.get("planes"):
        from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout
        return plan_multiplane_roof_auto_layout(
            workspace=workspace, auto_layout=auto_layout, module_geometry=module_geometry,
            modules_per_string=modules_per_string, existing_house=existing_house,
            existing_obstacles=existing_obstacles, shading_mode=shading_mode,
            exact_modules_by_orient=exact_modules_by_orient,
        )
    return plan_roof_auto_layout(
        workspace=workspace, auto_layout=auto_layout, module_geometry=module_geometry,
        modules_per_string=modules_per_string, existing_house=existing_house,
        existing_obstacles=existing_obstacles, shading_mode=shading_mode,
        exact_modules_by_orient=exact_modules_by_orient,
    )
def hydrate_house_auto_layout(store: VariantStore, components, request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Expand `auto_layout` into complete `house`, `layout`, `obstacles`, `string_layout`, and synthesis specs."""
    if not isinstance(request, dict) or request.get("auto_layout") is None:
        return request, None
    if request.get("layout") is not None:
        raise ValueError("Provide either auto_layout or explicit layout, not both")
    if request.get("string_layout") is not None:
        raise ValueError("Do not combine auto_layout with explicit string_layout")
    req = copy.deepcopy(request)
    auto_cfg = req["auto_layout"]
    for sub in req.get("subarrays") or ():
        if isinstance(sub, dict):
            _validate_circuit_counts(sub, allow_missing=True)
    if req.get("source_project") is None and req.get("electrical_basis") is not None:
        from dataclasses import asdict
        from pvsyst_auto.engineering._sizing_basis import resolve_electrical_basis
        req["electrical_basis"] = asdict(resolve_electrical_basis(req.get("electrical_basis")))
    orig_house = copy.deepcopy(req.get("house"))
    orig_obstacles = copy.deepcopy(req.get("obstacles"))
    orig_shading = req.get("shading_mode")
    mod_geom, n_mod_serie, exact_by_orient, eff_max_parallel = _resolve_auto_layout_inputs(store, components, req)
    elec_opts = _roof_electrical_options(req) if req.get("source_project") is None else {}
    req.pop("auto_layout", None)
    planned = _plan_auto_layout_dispatch(
        workspace=store.workspace,
        auto_layout=auto_cfg,
        module_geometry=mod_geom,
        modules_per_string=n_mod_serie,
        existing_house=req.get("house"),
        existing_obstacles=req.get("obstacles"),
        shading_mode=req.get("shading_mode"),
        exact_modules_by_orient=exact_by_orient,
    )
    req["house"] = planned["house"]
    req["layout"] = planned["layout"]
    if planned["obstacles"] is not None:
        req["obstacles"] = planned["obstacles"]
    else:
        req.pop("obstacles", None)
    req["shading_mode"] = planned["shading_mode"]
    if planned["string_layout"] is not None:
        req["string_layout"] = planned["string_layout"]
    else:
        req.pop("string_layout", None)
    if req.get("source_project") is None and req.get("source_variant") is None:
        if req.get("subarrays") is None:
            pan_n = req.get("pan_name") or DEFAULT_PAN_NAME
            ond_n = req.get("ond_name") or DEFAULT_OND_NAME
            inv_limits = read_ond_electrical_limits(components, ond_n, common_dc_bus=elec_opts["common_dc_bus"]) or {
                "pnom_ac_kw": 50.0, "nb_mppt": 1, "nb_inputs": 1, "max_parallel_per_mppt": 1,
            }
            max_parallel = eff_max_parallel if eff_max_parallel is not None else inv_limits["max_parallel_per_mppt"]
            subarrays_built: list[dict[str, Any]] | None = None
            raw_alloc_exc: ValueError | None = None
            max_ratio = elec_opts["max_dc_ac_ratio"] or 2.2
            try:
                subarrays_built = allocate_roof_subarrays(
                    planned["subarrays"], pan_name=pan_n, ond_name=ond_n, mod_wp=mod_geom["nom_power"],
                    ond_ac_kw=inv_limits["pnom_ac_kw"], nb_mppt=inv_limits["nb_mppt"], max_parallel=max_parallel, max_dc_ac_ratio=max_ratio)
            except ValueError as alloc_exc:
                raw_alloc_exc = alloc_exc
            raw_inv = 0
            prefer_trim = False
            if subarrays_built and exact_by_orient is None and len(planned["subarrays"]) == 1:
                raw_inv = _physical_inverter_count(subarrays_built)
                raw_modules = sum(int(s["n_string_ch"]) * int(s["n_mod_serie"]) for s in subarrays_built)
                raw_dc = raw_modules * mod_geom["nom_power"] / 1000.0
                raw_ac = raw_inv * inv_limits["pnom_ac_kw"]
                prefer_trim = raw_inv > 1 and raw_ac > 0 and (raw_dc / raw_ac) < 0.65
            if subarrays_built is None or prefer_trim:
                if exact_by_orient is not None or auto_cfg.get("target_dc_kw") is not None:
                    if raw_alloc_exc is not None: raise raw_alloc_exc
                else:
                    p_subs = planned["subarrays"]
                    counts = [int(s["n_string_ch"]) for s in p_subs]
                    trimmed_ok = None
                    for ks in _bounded_trim_candidates(counts):
                        cand_subs = [{**s, "n_string_ch": k} for s, k in zip(p_subs, ks)]
                        try:
                            cand_built = allocate_roof_subarrays(
                                cand_subs, pan_name=pan_n, ond_name=ond_n, mod_wp=mod_geom["nom_power"],
                                ond_ac_kw=inv_limits["pnom_ac_kw"], nb_mppt=inv_limits["nb_mppt"], max_parallel=max_parallel, max_dc_ac_ratio=max_ratio)
                        except ValueError:
                            continue
                        if prefer_trim and _physical_inverter_count(cand_built) >= raw_inv:
                            continue
                        trimmed_exact = {s["orientation_id"]: k * int(s["n_mod_serie"]) for s, k in zip(p_subs, ks)}
                        try:
                            replanned = _plan_auto_layout_dispatch(
                                workspace=store.workspace, auto_layout=auto_cfg, module_geometry=mod_geom,
                                modules_per_string=n_mod_serie, existing_house=orig_house,
                                existing_obstacles=orig_obstacles, shading_mode=orig_shading, exact_modules_by_orient=trimmed_exact)
                        except ValueError:
                            if len(set(counts)) == 1 and not prefer_trim: raise
                            continue
                        planned, trimmed_ok = replanned, cand_built
                        req["house"], req["layout"] = planned["house"], planned["layout"]
                        if planned["obstacles"] is not None: req["obstacles"] = planned["obstacles"]
                        if planned["string_layout"] is not None: req["string_layout"] = planned["string_layout"]
                        else: req.pop("string_layout", None)
                        dropped = sum(counts) - sum(ks)
                        planned["summary"]["strings_trimmed_for_mppt_alignment"] = dropped
                        planned["summary"].setdefault("warnings", []).append(
                            f"Bounded MPPT-alignment trim removed {dropped} string(s) ({dropped / sum(counts) * 100:.1f}% of roof strings) to match {ond_n} MPPT channels.")
                        break
                    if trimmed_ok is not None: subarrays_built = trimmed_ok
                    elif subarrays_built is None and raw_alloc_exc is not None: raise raw_alloc_exc
            req["subarrays"] = subarrays_built
            _note_external_combiner(planned["summary"], inv_limits, subarrays_built, ond_n)
        else:
            verify_explicit_roof_subarrays(store, components, req, req["subarrays"], n_mod_serie, planned["summary"], elec_opts)
            orient_to_sid: dict[int, int] = {}
            ambig_orient: set[int] = set()
            for sub in req["subarrays"]:
                if not isinstance(sub, dict):
                    continue
                oid = int(sub.get("orientation_id") or 1)
                raw_sid = sub.get("subarray_id")
                sid_int = raw_sid if type(raw_sid) is int else (int(raw_sid) if isinstance(raw_sid, str) and raw_sid.isdigit() else None)
                if sid_int is not None:
                    if oid in orient_to_sid:
                        ambig_orient.add(oid)
                    else:
                        orient_to_sid[oid] = sid_int
            if isinstance(req.get("string_layout"), dict):
                plan_sub_to_orient = {int(ps["subarray_id"]): int(ps["orientation_id"]) for ps in planned.get("subarrays") or ()}
                sid_remap = {
                    ps_id: orient_to_sid[oid]
                    for ps_id, oid in plan_sub_to_orient.items()
                    if oid in orient_to_sid and oid not in ambig_orient
                }
                for tbl in req["string_layout"].get("tables") or ():
                    if tbl.get("subarray_id") in sid_remap:
                        tbl["subarray_id"] = sid_remap[tbl["subarray_id"]]
        # Populate explicit orientations matched to auto_layout unless caller supplied them
        if req.get("orientations") is None:
            req["orientations"] = [
                {"id": o["id"], "tilt_deg": o["tilt_deg"], "azimuth_deg": o["azimuth_deg"], "base_slope_deg": 0.0}
                for o in planned["orientations"]
            ]
    summary = copy.deepcopy(planned["summary"])
    if req.get("subarrays") and components is not None:
        summary.update(inverter_capacity(
            req["subarrays"], req.get("ond_name") or DEFAULT_OND_NAME, summary.get("installed_dc_kw"),
            lambda name: read_ond_electrical_limits(components, name, common_dc_bus=elec_opts.get("common_dc_bus", False)),
        ))
    bom_cfg = auto_cfg.get("electrical_bom") if isinstance(auto_cfg, dict) else None
    bom_requested = bool(bom_cfg is not None or any(k in auto_cfg for k in ("electrical", "electrical_options", "cable_options"))) if isinstance(auto_cfg, dict) else False
    if bom_cfg is not False:
        try:
            from pvsyst_auto.engineering._roof_electrical_bom import compute_roof_electrical_bom
            cfg = bom_cfg if isinstance(bom_cfg, dict) else {}
            recognized = ("options", "electrical_options", "electrical", "module_geometry")
            opts = dict(cfg.get("options") or cfg.get("electrical_options") or {})
            if not any(k in cfg for k in recognized): opts.update(cfg)
            opts.update(auto_cfg.get("electrical_options") or {}); opts.update(auto_cfg.get("cable_options") or {})
            summary["electrical_bom"] = compute_roof_electrical_bom(
                orientations=planned.get("orientations"), subarrays=planned.get("subarrays"),
                tables=(planned.get("layout") or {}).get("tables"), electrical=cfg.get("electrical", req.get("electrical")),
                module_geometry=cfg.get("module_geometry") or mod_geom, options=opts)
        except (ValueError, TypeError, KeyError):
            if bom_requested: raise
    omissions = []
    if aligned := summary.get("modules_removed_for_string_alignment"):
        omissions.append({"positions": aligned, "reason": "whole_string_table_alignment"})
    if trimmed := summary.get("strings_trimmed_for_mppt_alignment"):
        omissions.append({"positions": trimmed * summary["modules_per_string"], "reason": "inverter_mppt_alignment"})
    summary["slot_omissions"] = {"events": omissions, "counts_are_additive": False, "coverage": "planner_reported_trims_only; total_available_positions_not_enumerated"}
    return req, summary

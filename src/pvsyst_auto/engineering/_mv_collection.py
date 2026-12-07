"""Multi-transformer MV subfield zoning, exclusion-avoiding A* routing & 10kV/35kV collection sizing.

Powered by native Rust ``plan_mv_collection_network_rs``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

# Standard 10kV/35kV 3-core XLPE armored cable sections (mm2, Al ampacity A, Cu ampacity A)
_MV_CABLE_TABLE: tuple[tuple[int, float, float], ...] = (
    (70, 175.0, 225.0),
    (95, 210.0, 270.0),
    (120, 240.0, 310.0),
    (150, 270.0, 350.0),
    (185, 305.0, 395.0),
    (240, 355.0, 460.0),
    (300, 405.0, 520.0),
    (400, 465.0, 600.0),
)


def _mv_cable_candidates(metal: str) -> list[tuple[int, int, float]]:
    is_al = metal.lower().startswith("al")
    return [
        (mm2, par, (amp_al if is_al else amp_cu) * 0.85 * par)
        for par in (1, 2, 3)
        for mm2, amp_al, amp_cu in _MV_CABLE_TABLE
    ]


def _mv_hop_metrics(length_m: float, power_kw: float, mv_kv: float, metal: str, mm2: int, par: int) -> tuple[float, float, float]:
    is_al = metal.lower().startswith("al")
    rho = 0.0365 if is_al else 0.0225
    i_mv = (power_kw * 1000.0) / (math.sqrt(3.0) * mv_kv * 1000.0 * 0.98)
    r_ph = rho * length_m / (mm2 * par)
    vd_pct = (math.sqrt(3.0) * i_mv * r_ph) / (mv_kv * 1000.0) * 100.0
    loss_w = 3.0 * (i_mv ** 2) * r_ph
    return i_mv, loss_w, vd_pct


def plan_mv_collection_network(
    *,
    inverters: list[dict[str, Any]],
    inv_ac_kw: float,
    substation: tuple[float, float, float],
    exclusions: list[list[list[float]]] | None = None,
    mv_voltage_kv: float = 35.0,
    target_tx_ac_kw: float = 3125.0,
    n_subfields: int | None = None,
    topology_mode: str = "daisy_chain",
    max_tx_per_feeder: int = 4,
    mv_metal: str = "Aluminum",
    max_mv_vdrop_pct: float = 2.0,
    slack: float = 1.05,
) -> dict[str, Any]:
    """Plan capacity-balanced MV subfields, obstacle-free transformer pads, and A* 10kV/35kV collection feeders."""
    if not inverters:
        raise ValueError("inverters must be non-empty")
    for nm, val in (
        ("inv_ac_kw", inv_ac_kw), ("mv_voltage_kv", mv_voltage_kv),
        ("target_tx_ac_kw", target_tx_ac_kw), ("max_mv_vdrop_pct", max_mv_vdrop_pct),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError(f"{nm} must be finite and > 0")
    if isinstance(slack, bool) or not isinstance(slack, (int, float)) or not math.isfinite(float(slack)) or float(slack) < 1.0:
        raise ValueError("slack must be finite and >= 1.0")
    if isinstance(max_tx_per_feeder, bool) or int(max_tx_per_feeder) < 1:
        raise ValueError("max_tx_per_feeder must be >= 1")
    if n_subfields is not None and (isinstance(n_subfields, bool) or int(n_subfields) < 1):
        raise ValueError("n_subfields must be >= 1")
    if topology_mode not in ("daisy_chain", "radial"):
        raise ValueError("topology_mode must be 'daisy_chain' or 'radial'")

    inv_xyz = [(float(i["x"]), float(i["y"]), float(i.get("z") or 0.0)) for i in inverters]
    sub_xyz = (float(substation[0]), float(substation[1]), float(substation[2]) if len(substation) > 2 else 0.0)
    excl_2d = [[(float(p[0]), float(p[1])) for p in ex] for ex in (exclusions or ()) if len(ex) >= 3]
    rs = require_rust_core()
    inv_sf, raw_tx, raw_routes = rs.plan_mv_collection_network_rs(
        inv_xyz, float(inv_ac_kw), float(target_tx_ac_kw), n_subfields,
        sub_xyz, excl_2d, str(topology_mode), int(max_tx_per_feeder), 2.0,
    )
    backend = "rust_mv_collection"

    mv_transformers: list[dict[str, Any]] = []
    pad_conflicts: list[str] = []
    for tid, tx, ty, tz, ac_kw, n_inv_sf, pad_ok in raw_tx:
        kva = int(math.ceil(ac_kw * 1.08 / 50.0) * 50)
        tx_id = f"MV-TX-{tid + 1:02d}"
        if not pad_ok:
            pad_conflicts.append(tx_id)
        mv_transformers.append({
            "id": tx_id,
            "subfield_id": int(tid),
            "subfield_label": f"SF-{tid + 1:02d}",
            "x": round(float(tx), 3),
            "y": round(float(ty), 3),
            "z": round(float(tz), 3),
            "ac_kw": round(float(ac_kw), 2),
            "rated_kva": kva,
            "inverter_count": int(n_inv_sf),
            "mv_voltage_kv": float(mv_voltage_kv),
            "pad_clear": bool(pad_ok),
        })

    # Size cables with cumulative feeder voltage-drop compliance (daisy-chain path sum!)
    cands = _mv_cable_candidates(mv_metal)
    feeder_hops: dict[int, list[dict[str, Any]]] = {}
    unroutable_hops: list[str] = []
    for from_id, to_id, feeder_id, pts, g_len, cum_kw, routable in raw_routes:
        f_int = int(feeder_id)
        from_lbl = f"MV-TX-{int(from_id) + 1:02d}"
        to_lbl = "MV-SUB-POI" if int(to_id) < 0 else f"MV-TX-{int(to_id) + 1:02d}"
        if not routable:
            unroutable_hops.append(f"{from_lbl}->{to_lbl}")
            feeder_hops.setdefault(f_int, []).append({
                "feeder_id": f"MV-F{f_int + 1:02d}", "from": from_lbl, "to": to_lbl,
                "points": [], "length_m": 0.0, "power_kw": round(float(cum_kw), 2),
                "section_mm2": 0, "parallel": 0, "metal": mv_metal,
                "vdrop_pct": 0.0, "loss_w": 0.0, "ampacity_compliant": False,
                "vdrop_compliant": False, "routable": False, "cand_idx": len(cands) - 1,
            })
            continue
        l_m = max(10.0, float(g_len) * slack)
        i_mv_req = (float(cum_kw) * 1000.0) / (math.sqrt(3.0) * mv_voltage_kv * 1000.0 * 0.98)
        ci = next((k for k, (_, _, amp) in enumerate(cands) if amp >= i_mv_req * 1.05), len(cands) - 1)
        mm2, par, amp = cands[ci]
        amp_ok = amp >= i_mv_req * 1.05
        _, loss_w, vd_pct = _mv_hop_metrics(l_m, float(cum_kw), mv_voltage_kv, mv_metal, mm2, par)
        feeder_hops.setdefault(f_int, []).append({
            "feeder_id": f"MV-F{f_int + 1:02d}", "from": from_lbl, "to": to_lbl,
            "points": [[round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)] for p in pts],
            "length_m": l_m, "power_kw": float(cum_kw),
            "section_mm2": mm2, "parallel": par, "metal": mv_metal,
            "vdrop_pct": vd_pct, "loss_w": loss_w, "ampacity_compliant": amp_ok,
            "routable": True, "cand_idx": ci,
        })

    # Iteratively upsize hops along each feeder until cumulative end-to-end feeder Vdrop <= max_mv_vdrop_pct
    feeder_vdrop_pct: dict[str, float] = {}
    mv_routes: list[dict[str, Any]] = []
    mv_cable_by_mm2: dict[int, float] = {}
    tot_loss_w = 0.0
    amp_all_ok = True
    vd_all_ok = True
    for f_int in sorted(feeder_hops):
        hlist = feeder_hops[f_int]
        f_lbl = f"MV-F{f_int + 1:02d}"
        while True:
            tot_vd = sum(h["vdrop_pct"] for h in hlist if h["routable"])
            if tot_vd <= max_mv_vdrop_pct + 1e-9:
                break
            upgradable = [h for h in hlist if h["routable"] and h["cand_idx"] + 1 < len(cands)]
            if not upgradable:
                break
            pick = max(upgradable, key=lambda h: h["vdrop_pct"])
            pick["cand_idx"] += 1
            mm2, par, _ = cands[pick["cand_idx"]]
            _, lw, vd = _mv_hop_metrics(pick["length_m"], pick["power_kw"], mv_voltage_kv, mv_metal, mm2, par)
            pick["section_mm2"], pick["parallel"], pick["loss_w"], pick["vdrop_pct"] = mm2, par, lw, vd
        f_vd = sum(h["vdrop_pct"] for h in hlist if h["routable"])
        f_ok = all(h["routable"] for h in hlist) and (f_vd <= max_mv_vdrop_pct + 1e-9)
        feeder_vdrop_pct[f_lbl] = round(f_vd, 3)
        vd_all_ok = vd_all_ok and f_ok
        for h in hlist:
            amp_all_ok = amp_all_ok and bool(h["ampacity_compliant"])
            if h["routable"]:
                tot_loss_w += h["loss_w"]
                mv_cable_by_mm2[h["section_mm2"]] = mv_cable_by_mm2.get(h["section_mm2"], 0.0) + h["length_m"] * h["parallel"]
            mv_routes.append({
                "feeder_id": h["feeder_id"], "from": h["from"], "to": h["to"],
                "points": h["points"], "length_m": round(h["length_m"], 2),
                "power_kw": round(h["power_kw"], 2), "section_mm2": h["section_mm2"],
                "parallel": h["parallel"], "metal": h["metal"],
                "vdrop_pct": round(h["vdrop_pct"], 3),
                "feeder_cumulative_vdrop_pct": round(f_vd, 3),
                "ampacity_compliant": bool(h["ampacity_compliant"]),
                "vdrop_compliant": bool(f_ok and h["ampacity_compliant"]),
                "routable": bool(h["routable"]),
            })

    all_routable = (not unroutable_hops) and (not pad_conflicts)
    max_vd = max(feeder_vdrop_pct.values(), default=0.0)
    total_ac_kw = len(inverters) * inv_ac_kw
    mv_loss_pct = (tot_loss_w / (total_ac_kw * 1000.0)) * 100.0 if total_ac_kw > 1e-6 else 0.0
    return {
        "backend": backend,
        "topology_mode": topology_mode,
        "mv_voltage_kv": float(mv_voltage_kv),
        "mv_metal": mv_metal,
        "subfield_count": len(mv_transformers),
        "feeder_count": len(feeder_hops),
        "all_routable": all_routable,
        "unroutable_hops": unroutable_hops,
        "pad_conflicts": pad_conflicts,
        "total_mv_cable_m": round(sum(mv_cable_by_mm2.values()), 1),
        "mv_cable_by_section_m": {f"{k}mm2": round(v, 1) for k, v in sorted(mv_cable_by_mm2.items())},
        "mv_loss_pct": round(mv_loss_pct, 3),
        "max_mv_vdrop_pct": round(max_vd, 3),
        "feeder_vdrop_pct": feeder_vdrop_pct,
        "mv_ampacity_compliant": amp_all_ok,
        "mv_vdrop_compliant": bool(all_routable and amp_all_ok and vd_all_ok),
        "inverter_subfield_ids": [int(x) for x in inv_sf],
        "mv_transformers": mv_transformers,
        "mv_routes": mv_routes,
    }

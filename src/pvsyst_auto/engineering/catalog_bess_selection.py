"""Catalog-driven discrete BESS cabinet/container selection & dual-accounting engine.

Sizes integer counts of standard catalog BESS hardware against Year-1 net AC
deliverable energy (after DoD, PCS discharge efficiency, and HVAC/BMS auxiliary
load), always discloses Year-10 and EOL retained deliverable capacity, supports
contracted EOL capacity guarantees (`guarantee_eol_capacity=True`), strictly
validates coupling topology (DC hybrid battery voltage window vs AC cabinet/
container grid voltage), and constructs consistent dual-accounting payloads
separating PVsyst-native PV-only storage from extended grid-charge arbitrage.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import is_reparse_point

VALID_COUPLING_TYPES = ("ac_cabinet", "dc_hybrid", "central_container")


def _finite_float(val: Any, label: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite, got {val!r}")
    if minimum is not None and out < minimum:
        raise ValueError(f"{label} must be >= {minimum}, got {out}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{label} must be <= {maximum}, got {out}")
    return out


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def compute_bess_unit_deliverables(
    bess_specs: dict[str, Any],
    *,
    cycles_per_day: float = 1.5,
    disclosure_year: int = 10,
) -> dict[str, Any]:
    """Compute Year-1, Year-10, and EOL net AC deliverable energy & power for one BESS unit."""
    rated_kwh = _finite_float(bess_specs.get("rated_energy_kwh"), "rated_energy_kwh", minimum=0.1)
    rated_kw = _finite_float(bess_specs.get("rated_power_kw"), "rated_power_kw", minimum=0.1)
    dod_pct = _finite_float(bess_specs.get("dod_max_pct", 90.0), "dod_max_pct", minimum=10.0, maximum=100.0)
    rte_pct = _finite_float(bess_specs.get("round_trip_efficiency_pct", 88.0), "round_trip_efficiency_pct", minimum=50.0, maximum=99.5)
    pcs_pct = _opt_float(bess_specs.get("pcs_efficiency_pct"))
    soh_eol = _opt_float(bess_specs.get("soh_eol"))
    if soh_eol is None:
        soh_eol = 0.80
    elif soh_eol > 1.0:
        soh_eol = soh_eol / 100.0
    soh_eol = max(0.50, min(0.95, soh_eol))

    assumptions: list[str] = []
    if pcs_pct is not None and 50.0 <= pcs_pct <= 99.8:
        eta_pcs = pcs_pct / 100.0
    else:
        eta_pcs = math.sqrt(rte_pct / 100.0)
        pcs_pct = round(eta_pcs * 100.0, 2)
        assumptions.append(f"pcs_efficiency_pct derived as sqrt(RTE) = {pcs_pct:.2f}%.")

    aux_kw = _opt_float(bess_specs.get("aux_power_kw"))
    coupling = str(bess_specs.get("coupling_type") or "ac_cabinet")
    if aux_kw is None:
        aux_kw = 0.05 if coupling == "dc_hybrid" else round(0.015 * rated_kw, 3)
        assumptions.append(f"aux_power_kw not declared; estimated as {aux_kw:.3f} kW.")
    aux_kw = max(0.0, aux_kw)

    duration_h = rated_kwh / rated_kw
    usable_dc_raw = rated_kwh * (dod_pct / 100.0)
    declared_usable = _opt_float(bess_specs.get("usable_energy_kwh"))
    usable_dc_kwh = min(usable_dc_raw, declared_usable) if (declared_usable and declared_usable > 0) else usable_dc_raw
    aux_discharge_kwh = aux_kw * duration_h

    year1_net_ac_kwh = max(0.0, usable_dc_kwh * eta_pcs - aux_discharge_kwh)
    year1_net_ac_power_kw = max(0.0, rated_kw - aux_kw)

    cycle_life = int(_opt_float(bess_specs.get("cycle_life_80dod")) or 6000)
    cal_life_yr = _opt_float(bess_specs.get("lifetime_years_20c")) or (15.0 if bess_specs.get("chemistry") == "LFP" else 12.0)
    annual_cycles = max(1.0, float(cycles_per_day) * 365.0)
    cycle_life_yr = cycle_life / annual_cycles
    governing_eol_yr = min(cal_life_yr, cycle_life_yr)

    frac_yr = min(1.0, max(0.0, disclosure_year / max(1.0, governing_eol_yr)))
    soh_disclosure = max(soh_eol, 1.0 - (1.0 - soh_eol) * frac_yr)

    year_n_net_ac_kwh = max(0.0, usable_dc_kwh * soh_disclosure * eta_pcs - aux_discharge_kwh)
    eol_net_ac_kwh = max(0.0, usable_dc_kwh * soh_eol * eta_pcs - aux_discharge_kwh)

    return {
        "rated_energy_kwh": round(rated_kwh, 2),
        "rated_power_kw": round(rated_kw, 2),
        "duration_hours": round(duration_h, 2),
        "dod_max_pct": round(dod_pct, 2),
        "round_trip_efficiency_pct": round(rte_pct, 2),
        "pcs_efficiency_pct": round(pcs_pct, 2),
        "aux_power_kw": round(aux_kw, 3),
        "aux_discharge_kwh_per_cycle": round(aux_discharge_kwh, 3),
        "usable_dc_kwh": round(usable_dc_kwh, 2),
        "year1_net_ac_deliverable_kwh": round(year1_net_ac_kwh, 2),
        "year1_net_ac_power_kw": round(year1_net_ac_power_kw, 2),
        "disclosure_year": disclosure_year,
        "soh_at_disclosure_year": round(soh_disclosure, 4),
        "year10_net_ac_deliverable_kwh": round(year_n_net_ac_kwh, 2),
        "soh_eol": round(soh_eol, 4),
        "eol_net_ac_deliverable_kwh": round(eol_net_ac_kwh, 2),
        "estimated_eol_years": round(governing_eol_yr, 1),
        "cycle_life_80dod": cycle_life,
        "calendar_lifetime_years": round(cal_life_yr, 1),
        "assumptions": assumptions,
    }


def _validate_bess_coupling_gate(
    bess_specs: dict[str, Any],
    *,
    required_coupling_type: str | None,
    grid_ac_voltage_v: float | None,
    hybrid_battery_v_range: tuple[float, float] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    rejections: list[dict[str, Any]] = []
    assumptions: list[str] = []
    coupling = str(bess_specs.get("coupling_type") or "").strip()

    if required_coupling_type is not None and coupling != required_coupling_type:
        rejections.append({
            "code": "COUPLING_TYPE_MISMATCH",
            "message": f"BESS coupling_type={coupling!r} does not match required {required_coupling_type!r}",
            "observed": coupling,
            "limit": required_coupling_type,
        })
        return rejections, assumptions

    if coupling == "dc_hybrid":
        v_nom = _opt_float(bess_specs.get("nominal_voltage_v"))
        if hybrid_battery_v_range is not None:
            v_lo, v_hi = hybrid_battery_v_range
            if v_nom is None or not (v_lo <= v_nom <= v_hi):
                rejections.append({
                    "code": "DC_HYBRID_BATTERY_VOLTAGE_MISMATCH",
                    "message": (
                        f"DC hybrid battery nominal_voltage_v={v_nom} V lies outside hybrid inverter "
                        f"battery port window [{v_lo:.0f}, {v_hi:.0f}] V"
                    ),
                    "observed": v_nom,
                    "limit": [v_lo, v_hi],
                })
        else:
            assumptions.append(
                "dc_hybrid selected without explicit hybrid_battery_v_range; confirm inverter DC battery port voltage window."
            )
    elif coupling in ("ac_cabinet", "central_container"):
        if grid_ac_voltage_v is not None:
            b_vac = _opt_float(bess_specs.get("ac_voltage_v"))
            if b_vac is None:
                assumptions.append(
                    f"{coupling} entry lacks explicit ac_voltage_v; confirm compatibility with {grid_ac_voltage_v:.0f} V AC bus."
                )
            else:
                tol = max(15.0, 0.05 * grid_ac_voltage_v)
                if abs(b_vac - grid_ac_voltage_v) > tol:
                    rejections.append({
                        "code": "AC_BUS_VOLTAGE_MISMATCH",
                        "message": f"BESS ac_voltage_v={b_vac:.0f} V does not match grid AC bus {grid_ac_voltage_v:.0f} V (±{tol:.0f} V)",
                        "observed": b_vac,
                        "limit": grid_ac_voltage_v,
                    })

    return rejections, assumptions


def _safe_contained_dir(root: Path, *parts: str) -> Path | None:
    """Walk root/parts checking every segment for symlinks/junctions and strict containment."""
    if not root.is_dir() or is_reparse_point(root):
        return None
    root_res = root.resolve()
    cur = root
    for seg in parts:
        cur = cur / seg
        if not cur.is_dir() or is_reparse_point(cur):
            return None
        cur_res = cur.resolve()
        if cur_res != root_res and root_res not in cur_res.parents:
            return None
    return cur


def _load_workspace_bess_entries(
    store: Any, *, manufacturer: str | None = None, verified_only: bool = False,
) -> list[dict[str, Any]]:
    """Scan workspace ComposPV/Batteries/*.bess.json and legacy UserData/BessCatalog/*.bess.json."""
    comp = store.components if hasattr(store, "components") else store
    scan_dirs: list[tuple[Path, Path]] = []
    if isinstance(comp, ComponentStore):
        ws_root = comp.workspace
        for rel in (("ComposPV", "Batteries"), ("UserData", "BessCatalog")):
            if (d := _safe_contained_dir(ws_root, *rel)) is not None:
                scan_dirs.append((ws_root.resolve(), d))
    elif isinstance(comp, (str, Path)):
        p = Path(comp)
        if not is_reparse_point(p) and p.is_dir():
            p_res = p.resolve()
            found_sub = False
            for rel in (("ComposPV", "Batteries"), ("UserData", "BessCatalog")):
                if (d := _safe_contained_dir(p, *rel)) is not None:
                    scan_dirs.append((p_res, d))
                    found_sub = True
            if not found_sub:
                scan_dirs.append((p_res, p))
    else:
        raise ValueError("Expected a ComponentStore, VariantStore, or workspace Path")
    if not scan_dirs:
        return []
    mfg_filter = manufacturer.strip().casefold() if manufacturer else None
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for root_res, batt_dir in scan_dirs:
        for path in sorted(batt_dir.glob("*.bess.json"), key=lambda p: p.name.casefold()):
            if not path.is_file() or is_reparse_point(path):
                continue
            p_res = path.resolve()
            if root_res not in p_res.parents:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            stem = path.name[:-len(".bess.json")]
            cid = str(raw.get("component_id") or stem)
            if cid.casefold() in seen_ids:
                continue
            mfg = str(raw.get("manufacturer") or "Workspace")
            if mfg_filter and mfg_filter not in mfg.casefold():
                continue
            trust_tier = str(raw.get("trust_tier") or "workspace_local")
            native_verified = bool(raw.get("native_verified", False))
            if verified_only and not (trust_tier == "datasheet_verified" and native_verified):
                continue
            btr_name = str(raw.get("native_filename") or raw.get("btr_file_name") or raw.get("btr_filename") or f"{stem}.BTR")
            specs = dict(raw.get("specs") or {})
            merged = {
                k: v for k, v in raw.items()
                if k not in ("specs", "component_id", "manufacturer", "model", "native_filename", "btr_file_name", "btr_filename", "trust_tier", "native_verified", "assumption_fields")
            }
            merged.update(specs)
            seen_ids.add(cid.casefold())
            out.append({
                "component_id": cid,
                "manufacturer": mfg,
                "model": str(raw.get("model") or stem),
                "native_filename": btr_name,
                "trust_tier": trust_tier,
                "native_verified": native_verified,
                "assumption_fields": list(raw.get("assumption_fields") or ()),
                "specs": merged,
            })
    return out


def select_bess_from_catalog(
    store: Any,
    *,
    target_net_ac_kwh: float,
    target_ac_power_kw: float | None = None,
    coupling_type: str | None = None,
    grid_ac_voltage_v: float | None = None,
    hybrid_battery_v_range: tuple[float, float] | None = None,
    guarantee_eol_capacity: bool = False,
    cycles_per_day: float = 1.5,
    max_units: int = 50,
    manufacturer: str | None = None,
    verified_only: bool = False,
    top_k: int = 3,
) -> dict[str, Any]:
    """Select Top-K discrete integer counts of workspace BESS cabinets/containers (*.bess.json)."""
    req_kwh = _finite_float(target_net_ac_kwh, "target_net_ac_kwh", minimum=1.0, maximum=10_000_000.0)
    req_kw = (
        _finite_float(target_ac_power_kw, "target_ac_power_kw", minimum=0.5, maximum=5_000_000.0)
        if target_ac_power_kw is not None
        else 0.0
    )
    if coupling_type is not None and coupling_type not in VALID_COUPLING_TYPES:
        raise ValueError(f"coupling_type must be one of {VALID_COUPLING_TYPES}")
    if grid_ac_voltage_v is not None:
        grid_ac_voltage_v = _finite_float(grid_ac_voltage_v, "grid_ac_voltage_v", minimum=50.0, maximum=100_000.0)
    if hybrid_battery_v_range is not None:
        if not isinstance(hybrid_battery_v_range, (list, tuple)) or len(hybrid_battery_v_range) != 2:
            raise ValueError("hybrid_battery_v_range must be a (v_min, v_max) pair")
        v_lo = _finite_float(hybrid_battery_v_range[0], "hybrid_battery_v_range[0]", minimum=12.0, maximum=2000.0)
        v_hi = _finite_float(hybrid_battery_v_range[1], "hybrid_battery_v_range[1]", minimum=v_lo, maximum=2000.0)
        hybrid_battery_v_range = (v_lo, v_hi)
    if type(guarantee_eol_capacity) is not bool or type(verified_only) is not bool:
        raise ValueError("guarantee_eol_capacity and verified_only must be strict booleans")
    if type(max_units) is not int or not 1 <= max_units <= 500:
        raise ValueError("max_units must be an integer in 1..500")
    if type(top_k) is not int or not 1 <= top_k <= 10:
        raise ValueError("top_k must be an integer in 1..10")

    entries = _load_workspace_bess_entries(
        store,
        manufacturer=manufacturer,
        verified_only=verified_only,
    )

    passing: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in entries:
        cid = item["component_id"]
        merged_specs = dict(item.get("specs") or {})
        rej, coup_assumptions = _validate_bess_coupling_gate(
            merged_specs,
            required_coupling_type=coupling_type,
            grid_ac_voltage_v=grid_ac_voltage_v,
            hybrid_battery_v_range=hybrid_battery_v_range,
        )
        if rej:
            rejected.append({
                "component_id": cid,
                "manufacturer": item.get("manufacturer", ""),
                "model": item.get("model", ""),
                "coupling_type": merged_specs.get("coupling_type"),
                "rejected_reasons": rej,
            })
            continue

        try:
            unit = compute_bess_unit_deliverables(merged_specs, cycles_per_day=cycles_per_day)
        except ValueError as exc:
            rejected.append({
                "component_id": cid,
                "manufacturer": item.get("manufacturer", ""),
                "model": item.get("model", ""),
                "coupling_type": merged_specs.get("coupling_type"),
                "rejected_reasons": [{"code": "INVALID_BESS_SPECS", "message": str(exc)}],
            })
            continue

        basis_unit_kwh = unit["eol_net_ac_deliverable_kwh"] if guarantee_eol_capacity else unit["year1_net_ac_deliverable_kwh"]
        unit_net_kw = unit["year1_net_ac_power_kw"]
        if basis_unit_kwh <= 0 or unit_net_kw <= 0:
            rejected.append({
                "component_id": cid,
                "manufacturer": item.get("manufacturer", ""),
                "model": item.get("model", ""),
                "coupling_type": merged_specs.get("coupling_type"),
                "rejected_reasons": [{
                    "code": "NON_POSITIVE_NET_DELIVERABLE",
                    "message": "Net AC deliverable energy or power after auxiliary consumption is <= 0",
                }],
            })
            continue

        units_e = int(math.ceil(req_kwh / basis_unit_kwh))
        units_p = int(math.ceil(req_kw / unit_net_kw)) if req_kw > 0 else 1
        unit_count = max(1, units_e, units_p)

        if unit_count > max_units:
            rejected.append({
                "component_id": cid,
                "manufacturer": item.get("manufacturer", ""),
                "model": item.get("model", ""),
                "coupling_type": merged_specs.get("coupling_type"),
                "rejected_reasons": [{
                    "code": "MAX_UNITS_EXCEEDED",
                    "message": f"Requires {unit_count} discrete units, exceeding max_units={max_units}",
                    "observed": unit_count,
                    "limit": max_units,
                }],
            })
            continue

        tot_rated_kwh = round(unit_count * unit["rated_energy_kwh"], 2)
        tot_rated_kw = round(unit_count * unit["rated_power_kw"], 2)
        tot_y1_ac_kwh = round(unit_count * unit["year1_net_ac_deliverable_kwh"], 2)
        tot_y10_ac_kwh = round(unit_count * unit["year10_net_ac_deliverable_kwh"], 2)
        tot_eol_ac_kwh = round(unit_count * unit["eol_net_ac_deliverable_kwh"], 2)
        tot_net_kw = round(unit_count * unit_net_kw, 2)
        tot_aux_kw = round(unit_count * unit["aux_power_kw"], 3)

        basis_delivered = tot_eol_ac_kwh if guarantee_eol_capacity else tot_y1_ac_kwh
        oversize_pct = round(((basis_delivered - req_kwh) / req_kwh) * 100.0, 2)

        # Scoring: tight discrete fit (35%), RTE (25%), granularity (20%), cycle/calendar durability (10%), trust (10%)
        fit_score = max(0.0, min(100.0, 100.0 - 1.2 * max(0.0, oversize_pct)))
        rte_score = max(0.0, min(100.0, ((unit["round_trip_efficiency_pct"] - 78.0) / 16.0) * 100.0))
        gran_score = max(20.0, min(100.0, 100.0 - 2.5 * max(0, unit_count - 4)))
        life_score = max(0.0, min(100.0, (unit["estimated_eol_years"] / 15.0) * 100.0))
        trust_tier = str(item.get("trust_tier") or "datasheet_verified")
        trust_score = (90.0 if trust_tier == "datasheet_verified" else 72.0) + (10.0 if item.get("native_verified") else 0.0)
        score = round(
            0.35 * fit_score + 0.25 * rte_score + 0.20 * gran_score + 0.10 * life_score + 0.10 * trust_score,
            2,
        )

        assumptions = list(dict.fromkeys([
            *coup_assumptions,
            *unit["assumptions"],
            *(f"BESS {cid} carries Tier-3 catalog assumption on field '{af}'." for af in (item.get("assumption_fields") or ())),
        ]))

        passing.append({
            "component_id": cid,
            "manufacturer": item.get("manufacturer", ""),
            "model": item.get("model", ""),
            "native_filename": item.get("native_filename", ""),
            "coupling_type": merged_specs.get("coupling_type"),
            "chemistry": merged_specs.get("chemistry"),
            "trust_tier": trust_tier,
            "native_verified": bool(item.get("native_verified")),
            "score": score,
            "unit_count": unit_count,
            "sizing_basis": "eol_net_ac_deliverable" if guarantee_eol_capacity else "year1_net_ac_deliverable",
            "oversize_pct": oversize_pct,
            "totals": {
                "rated_energy_kwh": tot_rated_kwh,
                "rated_power_kw": tot_rated_kw,
                "net_ac_power_kw": tot_net_kw,
                "aux_power_kw": tot_aux_kw,
                "year1_net_ac_deliverable_kwh": tot_y1_ac_kwh,
                "year10_net_ac_deliverable_kwh": tot_y10_ac_kwh,
                "eol_net_ac_deliverable_kwh": tot_eol_ac_kwh,
                "annual_aux_energy_kwh_estimate": round(tot_aux_kw * 8760.0 * 0.35, 1),
            },
            "unit_specs": unit,
            "assumptions": assumptions,
        })

    passing.sort(key=lambda c: (-c["score"], c["unit_count"], c["component_id"]))
    top_candidates = passing[:top_k]
    for rank, cand in enumerate(top_candidates, start=1):
        cand["rank"] = rank

    meta = {
        "target_net_ac_kwh": req_kwh,
        "target_ac_power_kw": req_kw if req_kw > 0 else None,
        "coupling_type": coupling_type,
        "guarantee_eol_capacity": guarantee_eol_capacity,
        "evaluated_catalog_count": len(entries),
        "passing_count": len(passing),
        "rejected_count": len(rejected),
    }

    if top_candidates:
        return {
            "status": "selected",
            **meta,
            "recommended": top_candidates[0],
            "top_candidates": top_candidates,
            "rejected_candidates": rejected,
        }

    return {
        "status": "blocked_no_match",
        **meta,
        "recommended": None,
        "top_candidates": [],
        "rejected_candidates": rejected,
        "gap_specification": {
            "required_net_ac_kwh": req_kwh,
            "required_ac_power_kw": req_kw if req_kw > 0 else None,
            "required_coupling_type": coupling_type,
            "required_grid_ac_voltage_v": grid_ac_voltage_v,
            "required_hybrid_battery_v_range": list(hybrid_battery_v_range) if hybrid_battery_v_range else None,
            "max_units": max_units,
            "action_required": (
                "No catalog BESS hardware satisfied topology, voltage, and discrete-unit gates. "
                "Add a compliant BESS cabinet/container/hybrid *.bess.json sidecar under ComposPV/Batteries."
            ),
        },
    }


def build_dual_bess_accounting(
    *,
    pvsyst_native_pv_only: dict[str, Any],
    extended_grid_charge_delta: dict[str, Any],
    pcs_efficiency_pct: float,
    aux_annual_kwh: float = 0.0,
    aux_tariff_rate: float = 0.0,
    coupling_type: str = "ac_cabinet",
) -> dict[str, Any]:
    """Construct strict dual-accounting breakdown isolating PVsyst native PV-only vs extended grid-charge."""
    aux_kwh = max(0.0, _finite_float(aux_annual_kwh, "aux_annual_kwh", minimum=0.0))
    aux_cost = round(aux_kwh * max(0.0, _finite_float(aux_tariff_rate, "aux_tariff_rate", minimum=0.0)), 2)

    native_clean = dict(pvsyst_native_pv_only)
    native_clean["aux_annual_kwh"] = round(aux_kwh, 2)
    native_clean["aux_annual_cost"] = aux_cost
    if "year1_gross_benefit" in native_clean and native_clean["year1_gross_benefit"] is not None:
        native_clean["year1_net_benefit_after_aux"] = round(float(native_clean["year1_gross_benefit"]) - aux_cost, 2)

    ext_clean = dict(extended_grid_charge_delta)
    ext_clean.setdefault("grid_to_bat_kwh", 0.0)
    ext_clean.setdefault("incremental_year1_benefit", 0.0)
    ext_clean.setdefault("incremental_npv", 0.0)

    return {
        "coupling_type": coupling_type,
        "pcs_efficiency_pct": round(_finite_float(pcs_efficiency_pct, "pcs_efficiency_pct", minimum=50.0, maximum=100.0), 2),
        "pvsyst_native_pv_only": native_clean,
        "extended_grid_charge_delta": ext_clean,
        "strict_isolation_enforced": True,
        "native_boundary_note": (
            "PVsyst-driven PV-only baseline and extended Python grid-charge arbitrage delta are strictly isolated; "
            "PCS efficiency and HVAC/BMS auxiliary load are deducted consistently."
        ),
    }

"""Cross-document conflict quantification, dual-interpretation impact matrix, and question ranking."""
from __future__ import annotations

from calendar import isleap
from decimal import Decimal
from typing import Any

_AMBIGUOUS_PHRASE = "module STC DC (MWp), inverter nameplate AC (MWac), or grid export limit"
_AC_CAPACITY_TOLERANCE_PCT = 1
_ROOF_KEYS = ("roof_length_m", "roof_width_m", "parapet_height_m")
_ROOF_TOKENS, _GROUND_TOKENS = ("roof", "屋面", "屋顶"), ("ground", "site", "场区", "地块", "地面")
_MISSING_DOCS = {
    "capacity": ["grid_approval (并网接入批复)", "module_schedule (组件与逆变器选型表)", "confirmed_roof_or_site_area (完整屋面/红线图纸)"],
    "area": ["confirmed_roof_or_site_area (完整屋面/红线图纸)", "site_boundary_cad (建筑/场区CAD总平图)"],
    "grid": ["grid_approval (并网接入批复)", "export_limit_control_agreement (防逆流/限功率控制协议)"],
    "meter": ["coincident_weather_or_meter_data", "outage_and_curtailment_log"],
    "wiring": ["as_built_sld (竣工一次系统图/组串接线图)", "string_schedule (组串配置明细表)"],
}
_PRIORITY_ORDER = {"blocker": 0, "input": 1, "review": 2}
_OPTIONAL_REVIEW = frozenset({
    "dc_wire_length_m", "losses.dc_wiring", "module.imp_a", "module.isc_a",
    "inverter.mppt_max_operating_current_a", "inverter.mppt_max_short_circuit_current_a",
})
_RANK1_FIELDS = frozenset({
    "ambiguous_capacity_kw", "available_area_m2", "gross_area_m2", "exclusion_area_m2",
    "ac_capacity_kw", "grid_export_limit_kw", "target_dc_kw", "capacity.target_dc_kw", "electrical_design.target_dc_kw",
})
_RANK2_EXACT = frozenset({"module", "inverter", "device_check", "design_min_temp_c"})
_RANK3_EXACT = frozenset({
    "module_count", "modules_per_string", "string_count", "inverter_count", "used_mppt_count",
    "strings_per_mppt", "string_connection", "feeder_summary", "subarrays", "wiring", "network", "routed_network",
    "placement", "losses.dc_wiring_loss_pct", "losses.dc_wiring", "dc_wiring_equivalent_mohm", "loss_model",
})
_DESIGN_EFFECTS = {
    "tilt": "Changes plane-of-array irradiance, row pitch, and inter-row shading loss.",
    "azimuth": "Changes diurnal generation profile and plane-of-array irradiance.",
    "target_dc_kw": "Changes installed STC DC capacity, module count, and annual energy yield.",
    "module_count": "Changes installed DC capacity, string topology, and required area.",
    "modules_per_string": "Changes string operating/open-circuit voltage and MPPT window compliance.",
    "string_count": "Changes DC parallel current, subarray balance, and total DC capacity.",
    "feeder_summary": "Changes the string count, DC capacity and current on the affected MPPT input.",
    "inverter.nominal_ac_kw": "Changes inverter AC capacity, DC/AC ratio, and clipping losses.",
    "inverter.max_dc_voltage_v": "Affects cold-weather string open-circuit voltage safety compliance.",
}


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, b * 0.01)


def _impact(rule: str, field: str, summary: str, scenarios: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"rule": rule, "field": field, "severity": "blocker", "summary": summary, "impact_scenarios": scenarios,
            **{k: v for k, v in extra.items() if v is not None}}


def _density_profile(spec: dict[str, Any], values: dict[str, dict[str, Any]]) -> tuple[str, float, float]:
    scope = str((spec or {}).get("scope") or "").strip().lower()
    if scope.startswith("roof_") or (spec or {}).get("house"):
        return "rooftop", 100.0, 190.0
    if scope.startswith("ground_") or (spec or {}).get("ground_layout"):
        return "ground", 70.0, 150.0
    if any(key in values for key in _ROOF_KEYS):
        return "rooftop", 100.0, 190.0
    label = str(((values.get("available_area_m2") or values.get("gross_area_m2") or {}).get("source") or {}).get("label") or "").lower()
    if any(tok in label for tok in _ROOF_TOKENS):
        return "rooftop", 100.0, 190.0
    if any(tok in label for tok in _GROUND_TOKENS):
        return "ground", 70.0, 150.0
    return "rooftop", 100.0, 190.0


def _append_conflict(report: dict[str, Any], field: str, message: str, fact_ids: list[str]) -> None:
    report.setdefault("issues", []).append({"field": field, "message": message})
    report.setdefault("conflicts", []).append({"field": field, "message": message, "facts": fact_ids})


def _grid_note(cap_kw: float, ac_range: list[float] | None, grid_kw: float) -> str:
    if ac_range is not None:
        lo, hi = ac_range
        if lo <= grid_kw <= hi:
            return f"Implied AC range ({lo:g}-{hi:g} kW) aligns with grid export limit ({grid_kw:g} kW)."
        if hi < grid_kw:
            return f"Implied AC maximum ({hi:g} kW) stays below grid export limit ({grid_kw:g} kW)."
        excess = f"Implied AC minimum ({lo:g} kW) exceeds grid export limit ({grid_kw:g} kW)"
        if grid_kw > 0 and cap_kw / grid_kw > 1.8:
            return (
                f"{excess} with DC/grid ratio {cap_kw / grid_kw:.2f}x (>1.8); requires substantial "
                "behind-the-meter self-consumption or BESS to avoid severe export curtailment."
            )
        return f"{excess}; export limiting or higher DC/AC required."
    if _close(cap_kw, grid_kw):
        return f"AC interpretation ({cap_kw:g} kWac) matches declared grid export limit ({grid_kw:g} kW)."
    return (f"AC interpretation ({cap_kw:g} kWac) exceeds grid export limit ({grid_kw:g} kW) by {cap_kw - grid_kw:g} kW."
            if cap_kw > grid_kw else f"AC interpretation ({cap_kw:g} kWac) is within grid export limit ({grid_kw:g} kW).")


def _rule_ambiguous_capacity(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    cap_fact = values.get("ambiguous_capacity_kw")
    if not cap_fact:
        return None
    cap_kw = float(cap_fact["value"])
    site_class, typ_wp, max_wp = _density_profile(spec, values)
    pnom_wp = float(values["module.pnom_wp"]["value"]) if "module.pnom_wp" in values else None
    area_m2 = float(values["available_area_m2"]["value"]) if "available_area_m2" in values else None
    grid_kw = float(values["grid_export_limit_kw"]["value"]) if "grid_export_limit_kw" in values else None
    wp_basis = f"{pnom_wp:g} Wp declared" if pnom_wp else "550-600 Wp reference"

    dc_area = [round(cap_kw * 1000.0 / max_wp), round(cap_kw * 1000.0 / typ_wp)]
    dc_mod = round(cap_kw * 1000.0 / pnom_wp) if pnom_wp else [round(cap_kw * 1000.0 / 600.0), round(cap_kw * 1000.0 / 550.0)]
    dc_sc: dict[str, Any] = {
        "interpretation": "dc_mwp", "dc_kwp": round(cap_kw, 3), "implied_ac_kw_range": [round(cap_kw / 1.25, 1), round(cap_kw / 1.10, 1)],
        "module_count_estimate": dc_mod, "module_wp_basis": wp_basis, "required_area_m2_range": dc_area, "site_class": site_class,
    }
    dc_lo, dc_hi = round(cap_kw * 1.10, 1), round(cap_kw * 1.25, 1)
    ac_area = [round(dc_lo * 1000.0 / max_wp), round(dc_hi * 1000.0 / typ_wp)]
    ac_mod = ([round(dc_lo * 1000.0 / pnom_wp), round(dc_hi * 1000.0 / pnom_wp)] if pnom_wp
              else [round(dc_lo * 1000.0 / 600.0), round(dc_hi * 1000.0 / 550.0)])
    ac_sc: dict[str, Any] = {
        "interpretation": "ac_mwac", "ac_kw": round(cap_kw, 3), "implied_dc_kwp_range": [dc_lo, dc_hi],
        "module_count_estimate": ac_mod, "module_wp_basis": wp_basis, "required_area_m2_range": ac_area, "site_class": site_class,
    }
    if area_m2 is not None:
        dc_sc.update(area_feasible=dc_area[0] <= area_m2, area_deficit_ratio=round(dc_area[0] / area_m2, 2))
        ac_sc.update(area_feasible=ac_area[0] <= area_m2, area_deficit_ratio=round(ac_area[0] / area_m2, 2))
    if grid_kw is not None:
        dc_sc["grid_match_note"] = _grid_note(cap_kw, dc_sc["implied_ac_kw_range"], grid_kw)
        ac_sc["grid_match_note"] = _grid_note(cap_kw, None, grid_kw)

    cross: dict[str, Any] = {}
    if grid_kw is not None:
        cross["grid_export_limit_kw"] = {"value_kw": grid_kw, "matches_ac_interpretation": _close(cap_kw, grid_kw), "note": ac_sc["grid_match_note"]}
    if "inverter.total_nominal_ac_kw" in values:
        inv_ac = float(values["inverter.total_nominal_ac_kw"]["value"])
        cross["inverter.total_nominal_ac_kw"] = {"value_kw": inv_ac, "matches_ac_interpretation": _close(cap_kw, inv_ac),
                                                 "implied_dc_ac_ratio_if_dc": round(cap_kw / inv_ac, 3) if inv_ac > 0 else None}
    if "target_dc_kw" in values:
        dc_val = float(values["target_dc_kw"]["value"])
        cross["target_dc_kw"] = {"value_kwp": dc_val, "matches_dc_interpretation": _close(cap_kw, dc_val), "delta_kw": round(cap_kw - dc_val, 3)}
    if area_m2 is not None:
        cross["available_area_m2"] = {"value_m2": area_m2, "site_class": site_class, "max_feasible_dc_kw": round(area_m2 * max_wp / 1000.0, 2),
                                      "feasible_under_dc": dc_sc["area_feasible"], "feasible_under_ac": ac_sc["area_feasible"]}

    msg = f"Ambiguous capacity ({cap_kw:g} kW): clarify whether this is {_AMBIGUOUS_PHRASE}."
    report.setdefault("issues", []).append({"field": "ambiguous_capacity_kw", "message": msg})
    return _impact("ambiguous_capacity", "ambiguous_capacity_kw", msg, [dc_sc, ac_sc],
                   metrics={"ambiguous_capacity_kw": cap_kw, "site_class": site_class},
                   cross_checks=cross, missing_documents=list(_MISSING_DOCS["capacity"]))


def _rule_capacity_vs_area(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    area_fact = values.get("available_area_m2")
    if not area_fact:
        return None
    area_m2 = float(area_fact["value"])
    site_class, typ_wp, max_wp = _density_profile(spec, values)
    max_feasible, typical_dc = round(area_m2 * max_wp / 1000.0, 2), round(area_m2 * typ_wp / 1000.0, 2)

    candidates: list[tuple[str, float, str | None]] = []
    if "target_dc_kw" in values:
        candidates.append(("target_dc_kw", float(values["target_dc_kw"]["value"]), values["target_dc_kw"].get("id")))
    elif isinstance(spec.get("target_dc_kw"), (int, float)) and not isinstance(spec.get("target_dc_kw"), bool):
        candidates.append(("target_dc_kw", float(spec["target_dc_kw"]), None))
    if "ambiguous_capacity_kw" in values:
        candidates.append(("ambiguous_capacity_kw", float(values["ambiguous_capacity_kw"]["value"]), values["ambiguous_capacity_kw"].get("id")))

    violating = next(((src, cap, fid) for src, cap, fid in candidates if cap > max_feasible * 1.05), None)
    if violating is None:
        return None
    cap_source, declared_dc, cap_fid = violating
    shortfall = round(declared_dc / max_feasible, 2)
    density = round(declared_dc * 1000.0 / area_m2, 1)
    add_min, add_typ = max(0, round(declared_dc * 1000.0 / max_wp - area_m2)), max(0, round(declared_dc * 1000.0 / typ_wp - area_m2))
    msg = (
        f"Declared capacity ({declared_dc:g} kW from {cap_source}) exceeds physical {site_class} ceiling "
        f"for {area_m2:g} m² ({typical_dc:g}-{max_feasible:g} kWp at {typ_wp:g}-{max_wp:g} Wp/m²; "
        f"shortfall ratio {shortfall:g}x, implied {density:g} Wp/m²)."
    )
    _append_conflict(report, "available_area_m2", msg, [fid for fid in (area_fact.get("id"), cap_fid) if fid])
    return _impact(
        "capacity_vs_area", "available_area_m2", msg,
        [
            {"scenario": "cap_to_available_area", "label": "Cap project capacity to available area",
             "dc_kwp_range": [typical_dc, max_feasible], "capacity_reduction_pct": round((1.0 - max_feasible / declared_dc) * 100.0, 1),
             "note": f"Within {area_m2:g} m² ({site_class}), feasible capacity is {typical_dc:g}-{max_feasible:g} kWp."},
            {"scenario": "supply_additional_area", "label": "Supply additional roof or site parcels", "target_dc_kwp": declared_dc,
             "required_total_area_m2_range": [round(declared_dc * 1000.0 / max_wp), round(declared_dc * 1000.0 / typ_wp)],
             "additional_area_m2_range": [add_min, add_typ],
             "note": f"Supporting {declared_dc:g} kWp requires {add_min:g}-{add_typ:g} m² of additional usable {site_class} area."},
        ],
        metrics={"available_area_m2": area_m2, "site_class": site_class, "typical_dc_kw": typical_dc,
                 "max_feasible_dc_kw": max_feasible, "declared_capacity_kw": declared_dc,
                 "capacity_source": cap_source, "implied_density_wp_m2": density, "shortfall_ratio": shortfall},
        missing_documents=list(_MISSING_DOCS["area"]),
    )


def _rule_inverter_vs_ac_capacity(report: dict[str, Any], values: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    declared = values.get("ac_capacity_kw")
    fleet = values.get("inverter.total_nominal_ac_kw")
    if not declared or not fleet:
        return None
    declared_kw = Decimal(str(declared["value"]))
    fleet_kw = Decimal(str(fleet["value"]))
    tolerance = declared_kw * _AC_CAPACITY_TOLERANCE_PCT / 100
    delta = fleet_kw - declared_kw
    if abs(delta) <= tolerance:
        return None
    msg = (
        f"Declared AC capacity ({declared_kw:g} kW) differs from total inverter nameplate ({fleet_kw:g} kW) "
        f"by {abs(delta):g} kW, exceeding the {_AC_CAPACITY_TOLERANCE_PCT}% tolerance on declared AC capacity. "
        "Confirm installed AC capacity, inverter count and nominal rating independently of the grid export limit."
    )
    _append_conflict(report, "ac_capacity_kw", msg, [fact["id"] for fact in (declared, fleet) if fact.get("id")])
    return _impact(
        "inverter_ac_vs_declared_capacity", "ac_capacity_kw", msg,
        [
            {"scenario": "verify_inverter_schedule", "declared_ac_kw": float(declared_kw), "fact_id": declared.get("id")},
            {"scenario": "verify_installed_capacity", "inverter_total_nominal_ac_kw": float(fleet_kw), "fact_id": fleet.get("id")},
        ],
        metrics={"ac_capacity_kw": float(declared_kw), "inverter_total_nominal_ac_kw": float(fleet_kw),
                 "delta_kw": float(delta), "tolerance_kw": float(tolerance), "tolerance_pct": _AC_CAPACITY_TOLERANCE_PCT},
        missing_documents=["inverter_schedule", "installed_ac_capacity_declaration"],
    )


def _rule_inverter_vs_grid(report: dict[str, Any], values: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if "grid_export_limit_kw" not in values or "inverter.total_nominal_ac_kw" not in values:
        return None
    grid_fact, ac_fact = values["grid_export_limit_kw"], values["inverter.total_nominal_ac_kw"]
    grid_kw, total_ac = float(grid_fact["value"]), float(ac_fact["value"])
    if total_ac <= grid_kw * 1.01:
        return None
    excess_kw, excess_pct = round(total_ac - grid_kw, 3), round((total_ac - grid_kw) / grid_kw * 100.0, 2)
    msg = (
        f"Total inverter nominal AC ({total_ac:g} kW) exceeds grid export limit ({grid_kw:g} kW) "
        f"by {excess_kw:g} kW ({excess_pct:g}%); downsize inverter AC capacity or confirm active export-limiting curtailment."
    )
    _append_conflict(report, "grid_export_limit_kw", msg, [fid for fid in (ac_fact.get("id"), grid_fact.get("id")) if fid])
    downsize: dict[str, Any] = {
        "scenario": "downsize_inverter_ac", "label": "Downsize inverter AC capacity to grid export limit",
        "target_max_ac_kw": grid_kw, "ac_reduction_kw": excess_kw,
        "ac_reduction_pct": round((total_ac - grid_kw) / total_ac * 100.0, 2),
        "note": f"Reduce total inverter AC nameplate from {total_ac:g} kW to <= {grid_kw:g} kW.",
    }
    if "inverter.nominal_ac_kw" in values and float(values["inverter.nominal_ac_kw"]["value"]) > 0:
        downsize["max_inverter_count"] = int(grid_kw // float(values["inverter.nominal_ac_kw"]["value"]))
    curtail = {
        "scenario": "confirm_export_limiting", "label": "Confirm active export-limiting curtailment",
        "installed_ac_kw": total_ac, "grid_injection_limit_kw": grid_kw, "curtailment_cap_kw": excess_kw,
        "note": f"Retain {total_ac:g} kW inverter AC and enforce an active {grid_kw:g} kW grid injection cap.",
    }
    return _impact(
        "inverter_ac_vs_grid_limit", "grid_export_limit_kw", msg, [downsize, curtail],
        metrics={"inverter_total_nominal_ac_kw": total_ac, "grid_export_limit_kw": grid_kw, "excess_kw": excess_kw, "excess_pct": excess_pct},
        missing_documents=list(_MISSING_DOCS["grid"]),
    )


def _rule_weather_vs_meter_year(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    meter_fact = values.get("meter_year")
    if not meter_fact:
        return None
    year_fact = values.get("year")
    sim_year = int(year_fact["value"]) if year_fact else (
        spec["year"] if isinstance(spec.get("year"), int) and not isinstance(spec.get("year"), bool) else None
    )
    if sim_year is None or sim_year == int(meter_fact["value"]):
        return None
    meter_year = int(meter_fact["value"])
    msg = (
        f"Weather year ({sim_year}) does not match meter year ({meter_year}); "
        "non-coincident weather and meter years cannot certify field-prediction accuracy."
    )
    _append_conflict(report, "meter_year", msg, [f["id"] for f in (year_fact, meter_fact) if f and f.get("id")])
    return _impact(
        "weather_vs_meter_year", "meter_year", msg,
        [
            {"scenario": "align_weather_to_meter_year", "target_year": meter_year,
             "note": f"Use {meter_year} meteorological series to match {meter_year} metered generation."},
            {"scenario": "align_meter_to_weather_year", "target_year": sim_year,
             "note": f"Supply {sim_year} metered energy and outage logs matching {sim_year} weather data."},
        ],
        metrics={"weather_year": sim_year, "meter_year": meter_year, "year_gap": abs(sim_year - meter_year)},
        missing_documents=list(_MISSING_DOCS["meter"]),
    )


def _settlement_effect(scenario):
    boundary = scenario["value"]
    if boundary == "gross upstream":
        return "Pay positive export before deductions"
    if boundary == "net downstream":
        return "Pay positive export after delivery fees and service consumption"
    effect = f"{boundary} only."
    if scenario.get("service_included"):
        return effect + " Station service is already included; no further deduction."
    if scenario.get("deduct_service"):
        return effect + " Station service must be deducted separately."
    if "service_kw" not in scenario:
        return effect
    effect += f" Station service deduction: {scenario['service_kw']:g} kW."
    period = scenario["period"]
    if scenario.get("continuous_service") and (len(period) == 4 or period.endswith("-01-01")):
        hours = 8784 if isleap(int(period[:4])) else 8760
        annual = round(scenario["service_kw"] * hours, 9)
        scenario.update(service_hours=hours, service_kwh_per_year=annual)
        effect += f" Service component alone: {annual:.12g} kWh/year."
    return effect


def _term_impact(field, message, cited, values):
    scenarios = [{"source_id": fact["source"]["source_id"], "line": fact["source"]["line"],
                  "fact_id": fact["id"], "value": fact["value"], **fact["scope"]}
                 for fact in cited if fact["field"] == field]
    metrics = {}
    if field == "settlement_boundary":
        for scenario in scenarios:
            scenario["design_effect"] = _settlement_effect(scenario)
        resolution = "Obtain signed confirmation of the controlling meter and deduction order before settlement."
        if any("service_kw" in scenario for scenario in scenarios):
            resolution += " The service component is not the annual net settlement difference; that requires verified hourly inputs."
    else:
        register = next((fact for fact in cited if fact["field"] == "feeder_summary"), None)
        installed = values.get("module_count")
        rating = values.get("module.pnom_wp")
        target = values.get("target_dc_kw")
        for scenario in scenarios:
            if register:
                row = register["source"]["register"]
                scenario.update(register_fact_id=register["id"], register_source_id=register["source"]["source_id"],
                                register_line=register["source"]["line"])
            if installed and "installed_modules" not in scenario:
                scenario.update(installed_modules=installed["value"], installed_fact_id=installed["id"])
            count = scenario.get("installed_modules")
            if not count:
                continue
            if register and scenarios[0].get("coverage") == "all" and "mppt_allocation" in values:
                removed = row["modules_per_string"] if scenario["value"] == "disconnected" else 0
                if scenario.get("modules_per_string", row["modules_per_string"]) == row["modules_per_string"]:
                    scenario["energized_modules"] = count - removed
            if rating or (target and (target["source"] or {}).get("lot_capacity") and "module.model" in values):
                power = rating["value"] / 1000 if rating else target["value"] / count
                scenario.update(installed_dc_kw=round(count * power, 9), power_fact_id=(rating or target)["id"])
                if "energized_modules" in scenario and "energized_dc_kw" not in scenario:
                    scenario["energized_dc_kw"] = round(scenario["energized_modules"] * power, 9)
        for unit in ("strings", "circuits", "terminals", "modules", "dc_kw"):
            key = "energized_" + unit
            readings = [item[key] for item in scenarios if key in item]
            if len(set(readings)) > 1:
                metrics["delta_" + unit] = round(max(readings) - min(readings), 9)
        resolution = "Confirm the signed acceptance-time terminal state and energized inventory before simulation."
    return _impact("cross_source_conflict", field, message, scenarios, resolution=resolution, metrics=metrics or None)


def _rule_enrich_conflicts(report: dict[str, Any], prior_conflicts: list[dict[str, Any]], values: dict) -> list[dict[str, Any]]:
    by_id = {fact["id"]: fact for fact in report.get("facts", ()) if isinstance(fact, dict) and "id" in fact}
    enriched: list[dict[str, Any]] = []
    for conflict in prior_conflicts:
        if conflict.get("selected") is not None:
            continue
        field = str(conflict.get("field") or "")
        cited = [by_id[fid] for fid in conflict.get("facts", ()) if fid in by_id]
        if field in {"wiring_status", "settlement_boundary"}:
            enriched.append(_term_impact(field, conflict["message"], cited, values))
            continue
        by_field = {fact.get("field"): fact for fact in cited}
        if field == "string_count" and "module_count" in by_field and "modules_per_string" in by_field:
            mc, mps = int(by_field["module_count"]["value"]), int(by_field["modules_per_string"]["value"])
            full_s, rem = divmod(mc, mps)
            enriched.append(_impact(
                "non_divisible_string_wiring", field,
                f"{mc} modules is not evenly divisible by {mps} modules/string ({full_s} full strings + {rem} remaining modules).",
                [
                    {"scenario": "confirm_asymmetric_subarrays", "module_count": mc, "full_strings": full_s,
                     "modules_per_full_string": mps, "remainder_modules": rem,
                     "note": f"Preserve {mc} total modules by confirming actual sub-string wiring (e.g., {full_s}x{mps} + 1x{rem})."},
                    {"scenario": "verify_drawing_counts", "floor_module_count": full_s * mps,
                     "ceil_module_count": (full_s + 1) * mps, "modules_per_string": mps,
                     "note": f"Verify whether as-built drawings actually total {full_s * mps} or {(full_s + 1) * mps} modules."},
                ],
                metrics={"module_count": mc, "modules_per_string": mps, "full_strings": full_s, "remainder_modules": rem},
                resolution="Confirm actual sub-string wiring / explicit subarrays without silently altering declared module_count.",
                missing_documents=list(_MISSING_DOCS["wiring"]),
            ))
            continue
        effect = _DESIGN_EFFECTS.get(field, f"Changes resolved '{field}' modeling input across downstream simulation.")
        source_ids = list(dict.fromkeys(sid for fact in cited if (sid := (fact.get("source") or {}).get("source_id"))))
        scenarios = [{
            "source_id": (f.get("source") or {}).get("source_id") or f.get("status") or f["id"], "fact_id": f["id"],
            "field": f.get("field"), "value": f.get("value"), "unit": f.get("unit", ""), "design_effect": effect,
        } for f in cited]
        rating = values.get("module.pnom_wp")
        if field == "module_count" and rating:
            for scenario in scenarios:
                if scenario["field"] == "module_count":
                    scenario.update(installed_dc_kw=round(scenario["value"] * rating["value"] / 1000, 9),
                                    rating_fact_id=rating["id"])
        resolution = (
            f"Choose the authoritative source via design_sources.select_sources['{field}'] (candidates: {', '.join(source_ids)})."
            if len(source_ids) >= 2 and field not in {"string_connection", "feeder_summary"}
            else f"Reconcile conflicting evidence for '{field}' or confirm actual wiring before simulation."
        )
        enriched.append(_impact(
            "cross_source_conflict", field, str(conflict.get("message") or f"Unresolved conflict on {field}."),
            scenarios, resolution=resolution,
        ))
    return enriched


def _declared_capacity_kw(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> float | None:
    """Compare against a declaration, never the DC capacity derived from the wiring itself."""
    target = values.get("target_dc_kw")
    if target and target["status"] != "derived":
        return target["value"]
    if not target:
        declared = {
            fact["value"] for fact in report["facts"]
            if fact["field"] == "target_dc_kw" and fact["status"] not in {"derived", "invalid", "unknown"}
        }
        if len(declared) == 1:
            return declared.pop()
    if "ambiguous_capacity_kw" in values:
        return values["ambiguous_capacity_kw"]["value"]
    explicit = spec.get("target_dc_kw")
    return explicit if type(explicit) in (int, float) else None


def _warn_sld_scale_mismatch(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> None:
    if not any(
        fact["status"] not in {"invalid", "unknown"} and (
            fact["field"] in {"string_connection", "feeder_summary"} or (
                (fact.get("source") or {}).get("kind") == "single_line"
                and fact["field"] in {"module_count", "string_count", "modules_per_string", "used_mppt_count"}
            )
        ) for fact in report.get("facts", ())
    ):
        return
    modules = values.get("module_count", {}).get("value")
    if modules is None and "string_count" in values and "modules_per_string" in values:
        modules = values["string_count"]["value"] * values["modules_per_string"]["value"]
    declared_kw = _declared_capacity_kw(spec, report, values)
    if not modules or not declared_kw or declared_kw <= 0:
        return
    pnom_wp = values.get("module.pnom_wp", {}).get("value")
    basis = f" at {pnom_wp:g} Wp" if pnom_wp else " at 550 Wp reference"
    sld_kw = modules * (pnom_wp or 550.0) / 1000.0
    factor = max(declared_kw, sld_kw) / min(declared_kw, sld_kw)
    if factor > 4.0:
        report.setdefault("warnings", []).append({
            "field": "string_connection", "rule": "sld_scale_mismatch",
            "message": (
                f"SLD/wiring excerpt totals {modules} modules (~{sld_kw:.1f} kWp{basis}), which differs by "
                f"{factor:.1f}x from declared capacity ({declared_kw:g} kW); verify whether the SLD covers only "
                "a partial block/typical feeder or the full plant."
            ),
        })


def scoped_dxf_sources(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Source summaries span the bundle, but only facts from the selected group are in scope."""
    active_ids = {(fact.get("source") or {}).get("source_id") for fact in report.get("facts", ())}
    return [
        source for source in report.get("sources", ())
        if source.get("format") == "dxf" and source.get("dxf_summary")
        and (not source.get("group") or source["id"] in active_ids)
    ]


def _warn_clean_dxf(report: dict[str, Any]) -> None:
    for source in scoped_dxf_sources(report):
        drawing = source["dxf_summary"]
        if (drawing.get("gross_area_m2", 0) > 0 and drawing.get("obstacle_count") == 0
                and drawing.get("exclusion_area_m2") == 0):
            report.setdefault("warnings", []).append({
                "field": "obstacle_count", "rule": "clean_dxf",
                "message": (
                    "DXF layout reports 0 obstacles and 0 m² exclusion zones; confirm whether HVAC units, "
                    "skylights, vents, parapets, or walkways are omitted from the CAD layers."
                ),
            })
            break


def analyze_conflict_impacts(spec: dict[str, Any], report: dict[str, Any], values: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Quantify cross-document conflicts, dual-interpretation impacts, and physical feasibility gates."""
    generated = {(item["field"], item["summary"]) for item in report.get("conflict_impacts", ())
                 if item["rule"] not in {"cross_source_conflict", "non_divisible_string_wiring"}}
    if generated:
        for key in ("issues", "conflicts"):
            report[key] = [item for item in report.get(key, ()) if (item["field"], item["message"]) not in generated]
    if report.get("warnings"):
        report["warnings"] = [item for item in report["warnings"] if item.get("rule") not in {"sld_scale_mismatch", "clean_dxf"}]
    prior_conflicts = list(report.get("conflicts") or ())
    impacts = [e for e in (
        _rule_ambiguous_capacity(spec, report, values), _rule_capacity_vs_area(spec, report, values),
        _rule_inverter_vs_ac_capacity(report, values),
        _rule_inverter_vs_grid(report, values), _rule_weather_vs_meter_year(spec, report, values),
    ) if e is not None]
    impacts.extend(_rule_enrich_conflicts(report, prior_conflicts, values))
    _warn_sld_scale_mismatch(spec, report, values)
    _warn_clean_dxf(report)
    report["conflict_impacts"] = impacts
    return impacts


def _impact_rank(question: dict[str, Any], blockers: set[str]) -> tuple[int, int, str]:
    field, message = str(question.get("field") or ""), str(question.get("message") or "")
    priority = str(question.get("priority") or (
        "blocker" if field in blockers else "review" if field in _OPTIONAL_REVIEW or field.endswith(".file_name") else "input"
    ))
    if priority == "review":
        rank = 6
    elif priority != "blocker":
        rank = 5
    elif field in ('wiring_status', 'settlement_boundary', 'account_mppt_allocation', 'row_spacing_clearance',
                   'string_voltage_window', 'row_beam_clearance'):
        return 1, -1, field
    elif field in _RANK1_FIELDS or _AMBIGUOUS_PHRASE in message:
        rank = 1
    elif field in _RANK2_EXACT or field.startswith(("module.", "inverter.")):
        rank = 2
    elif field in _RANK3_EXACT or field.startswith("subarrays."):
        rank = 3
    else:
        rank = 4
    return rank, _PRIORITY_ORDER.get(priority, 3), field


def prioritize_questions(report: dict[str, Any], questions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Assign decision-first impact ranks (1..6), sort questions, and build the top decision question."""
    blockers = {str(item.get("field") or "") for item in (report.get("issues") or ())}
    scored = sorted(((_impact_rank(item, blockers), item) for item in questions), key=lambda pair: pair[0])
    ranked = [{**item, "impact_rank": key[0]} for key, item in scored]
    if not ranked:
        return [], None
    top = dict(ranked[0])
    for impact in report.get("conflict_impacts") or ():
        if impact.get("field") == top.get("field"):
            for key in ("impact_scenarios", "missing_documents", "resolution"):
                if impact.get(key):
                    top[key] = impact[key]
            break
    return ranked, top

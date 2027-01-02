"""Compose constructible routes, native cable losses and USD lifecycle results."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from functools import cache
from itertools import pairwise
from math import dist, fsum, hypot, sqrt, ulp
from pathlib import Path

from ..domain import DetailedIntent, InputProvenance, require
from ..domain.values import finite_number
from .routing_lifecycle import DEFAULT_USD_COST_MODEL, evaluate_routing_lifecycle
from .routing_network import (
    CrossingPoint, KeepOutZone, RoutableNetwork3D, VerticalShaft, load_module_placements, shared_tray_summary,
)
from .routing_sizing import (
    AC_SECTIONS_MM2, DC_SECTIONS_MM2, aggregate_native_wiring, cluster_modules_to_strings,
    load_mppt_schedule, select_inverter_positions, size_circuit_cable,
)


_CANDIDATE_FIELDS = (
    "name", "mode", "siting_mode", "candidate_sites", "equipment_cost_usd", "cost_model", "ac_material",
    "pcc_point_m", "pcs_point_m", "ac_weight", "dc_slack_factor", "ac_slack_factor", "ambient_c",
    "bundling_factor", "min_dc_section_mm2", "min_ac_section_mm2", "dc_max_vdrop_pct", "ac_max_vdrop_pct",
    "energy_price_usd_kwh", "annual_equiv_hours", "cable_prices_usd_m", "module_lead_usable_m",
    "module_lead_reach_m", "module_lead",
)
_LEAD_FIELDS = (
    "usable_m", "nominal_pos_m", "nominal_neg_m", "nominal_pos_mm", "nominal_neg_mm",
    "nominal_m", "nominal_mm", "usable_deduction_m", "customizable", "source", "model", "reach_m",
)
_NETWORK_OPTIONS = ("clearance_m", "bend_allowance_m", "shared_tray_discount", "max_roof_step_m", "tray_anchors")
_SIZING_DEFAULTS = dict(ambient_c=40.0, bundling_factor=0.8, annual_equiv_hours=1300.0, dc_slack_factor=1.08,
                        ac_slack_factor=1.08, dc_max_vdrop_pct=2.0, ac_max_vdrop_pct=1.5, ac_material="copper",
                        module_lead_usable_m=1.2)


def _length_m(data, m_key, mm_key):
    raw_m, raw_mm = data.get(m_key), data.get(mm_key)
    val_m = finite_number(raw_m) if raw_m is not None else None
    val_mm = finite_number(raw_mm) / 1000.0 if raw_mm is not None else None
    if val_m is not None:
        require(val_m >= 0, f"expected non-negative {m_key}")
    if val_mm is not None:
        require(val_mm >= 0, f"expected non-negative {mm_key}")
    if val_m is not None and val_mm is not None:
        require(abs(val_m - val_mm) <= 1e-6, f"conflicting {m_key} and {mm_key}")
    return val_m if val_m is not None else val_mm


def _nominal_lead(lead):
    pos = _length_m(lead, "nominal_pos_m", "nominal_pos_mm")
    neg = _length_m(lead, "nominal_neg_m", "nominal_neg_mm")
    require((pos is None) == (neg is None), "supply both nominal_pos and nominal_neg lead lengths")
    total = _length_m(lead, "nominal_m", "nominal_mm")
    if pos is not None:
        pair = round(pos + neg, 6)
        require(total is None or abs(total - pair) <= 1e-6, "nominal_m conflicts with nominal_pos + nominal_neg")
        total = pair
    return pos, neg, total


def _explicit_pair(spec, lead, top_key, nested_key):
    top_val, nested_val = spec.get(top_key), lead.get(nested_key)
    if nested_val is not None:
        require(finite_number(nested_val) >= 0, f"expected non-negative module_lead.{nested_key}")
    if top_val is not None and nested_val is not None:
        require(abs(float(top_val) - float(nested_val)) <= 1e-9,
                f"conflicting {top_key} and module_lead.{nested_key}")
    value = top_val if top_val is not None else nested_val
    return None if value is None else float(value)


def _lead_source(raw):
    if raw is None:
        return None
    require(isinstance(raw, str) and raw.strip(), "expected text module_lead.source")
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith(("/", "~")) or ":" in cleaned or ".." in cleaned.split("/"):
        return Path(cleaned).name
    return cleaned


def _resolve_module_lead(spec, *, pan_model=None):
    raw = spec.get("module_lead")
    lead = {} if raw is None else dict(raw)
    if raw is not None:
        require(isinstance(raw, Mapping) and raw.keys() <= set(_LEAD_FIELDS), "expected known module_lead fields")
    declared_model = lead.get("model")
    if declared_model is not None:
        require(isinstance(declared_model, str) and declared_model.strip(), "expected text module_lead.model")
        if pan_model is not None:
            require(declared_model.strip().casefold() == pan_model.strip().casefold(),
                    "module_lead.model differs from project PAN model")
    model = pan_model or (declared_model.strip() if declared_model else None)
    pos, neg, nominal = _nominal_lead(lead)
    customizable = lead.get("customizable")
    require(customizable is None or type(customizable) is bool, "expected boolean module_lead.customizable")
    source_doc = _lead_source(lead.get("source"))
    explicit_usable = _explicit_pair(spec, lead, "module_lead_usable_m", "usable_m")
    reach = _explicit_pair(spec, lead, "module_lead_reach_m", "reach_m")
    deduction = lead.get("usable_deduction_m")
    if deduction is not None:
        require(finite_number(deduction) >= 0, "expected non-negative module_lead.usable_deduction_m")
        deduction = float(deduction)
    return _build_lead_record(model, pos, neg, nominal, explicit_usable, deduction, reach, customizable, source_doc)


def _build_lead_record(model, pos, neg, nominal, explicit_usable, deduction, reach, customizable, source_doc):
    if explicit_usable is not None:
        tier = "user_explicit"
        usable = explicit_usable
        source = "用户输入" if nominal is not None else (source_doc or "用户输入")
        basis = "用户明确实际可用长度"
    elif nominal is not None:
        tier = "model_datasheet"
        deduction = 0.0 if deduction is None else deduction
        usable = max(0.0, round(nominal - deduction, 6))
        source = source_doc or (f"组件型号资料（{model}）" if model else "组件型号资料")
        basis = "由型号资料标称引线扣除余量推导" if deduction > 0 else "由型号资料标称引线推导（未另扣弯折余量）"
    else:
        tier = "system_default"
        usable = _SIZING_DEFAULTS["module_lead_usable_m"]
        source = "三维布点与走线估算"
        basis = "未知型号引线，保留系统默认可用长度"
    return dict(
        model=model, nominal_pos_m=pos, nominal_neg_m=neg, nominal_total_m=nominal,
        usable_deduction_m=deduction, usable_m=usable, reach_m=reach, customizable=customizable,
        source_tier=tier, source=source, source_document=source_doc, basis=basis,
    )


def _settings(spec, candidate):
    merged = {k: v for k, v in spec.items() if k != "candidates"}
    if candidate is not None:
        require(isinstance(candidate, Mapping) and candidate.keys() <= set(_CANDIDATE_FIELDS),
                "expected routing candidate overrides")
        if isinstance(merged.get("module_lead"), Mapping) and isinstance(candidate.get("module_lead"), Mapping):
            lead_merged = {**merged["module_lead"], **candidate["module_lead"]}
            merged.update(candidate)
            merged["module_lead"] = lead_merged
        else:
            merged.update(candidate)
    sites = merged.get("candidate_sites")
    require(isinstance(sites, (list, tuple)) and sites and all(isinstance(s, Mapping) for s in sites),
            "supply routing.candidate_sites with IDs and XYZ points")
    require(all(type(site.get("verified", False)) is bool for site in sites), "expected a boolean site verification")
    costs = merged.get("cost_model", {})
    require(isinstance(costs, Mapping) and costs.keys() <= DEFAULT_USD_COST_MODEL.keys(),
            "expected known routing cost parameters")
    require(costs.get("currency", "USD") == "USD", "routing costs require USD")
    require(isinstance(merged.get("zone_orientation_map", {}), Mapping), "expected a zone_orientation_map object")
    for key in ("module_lead_usable_m", "module_lead_reach_m"):
        if merged.get(key) is None:
            merged.pop(key, None)
        else:
            require(finite_number(merged[key]) >= 0, f"expected non-negative {key}")
    return merged


def _strings(spec, modules_source, mppt_source, default_mppt_rows):
    source = modules_source if modules_source is not None else spec.get("modules")
    require(isinstance(source, (str, Path)) or
            isinstance(source, (tuple, list)) and all(isinstance(m, Mapping) for m in source),
            "supply routing.modules as placements or a CSV path")
    schedule = mppt_source if mppt_source is not None else spec.get("mppt_schedule") or default_mppt_rows
    require(schedule is not None, "supply routing.mppt_schedule")
    modules = load_module_placements(source)
    rows = load_mppt_schedule(schedule)
    strings = cluster_modules_to_strings(modules, rows, zone_orientation_map=spec.get("zone_orientation_map"))
    return modules, strings


def _network(spec, modules):
    for key in ("keep_outs", "crossings", "shafts"):
        for item in spec.get(key, ()):
            require(isinstance(item, Mapping) and isinstance(item.get("id"), str), f"expected {key} with text IDs")
    points = [module.center_m for module in modules]
    points.extend(site["point_m"] for site in spec["candidate_sites"])
    points.extend(spec[key] for key in ("pcc_point_m", "pcs_point_m") if spec.get(key) is not None)
    return RoutableNetwork3D(
        keep_outs=[KeepOutZone(**item) for item in spec.get("keep_outs", ())],
        crossings=[CrossingPoint(**item) for item in spec.get("crossings", ())],
        shafts=[VerticalShaft(**item) for item in spec.get("shafts", ())],
        extra_points=points, **{key: spec[key] for key in _NETWORK_OPTIONS if key in spec},
    )


def _site_inverters(network, spec, strings, mode):
    @cache
    def distance(a, b):
        return network.route_path(a, b, source_id="est", target_id="est", kind="est").one_way_m

    inverters = list(dict.fromkeys(s["inverter_id"] for s in strings))
    return select_inverter_positions(
        strings, spec["candidate_sites"], inverter_ids=inverters, mode=mode, route_distance_fn=distance,
        pcc_point_m=spec.get("pcc_point_m"), ac_weight=spec.get("ac_weight", 2.5),
    )


def _prices(spec, kind):
    prices = spec.get("cable_prices_usd_m", {})
    require(isinstance(prices, Mapping), "expected cable prices by section or by dc/ac and section")
    grouped = "dc" in prices or "ac" in prices
    if grouped:
        require(prices.keys() <= {"dc", "ac"}, "expected separate dc and ac cable price tables")
        prices = prices.get(kind, {})
        require(isinstance(prices, Mapping), "expected cable prices by section")
    sections = DC_SECTIONS_MM2 if kind == "dc" else AC_SECTIONS_MM2
    allowed = sections if grouped else DC_SECTIONS_MM2 + AC_SECTIONS_MM2
    result = {}
    for key, value in prices.items():
        require(str(key).isdecimal() and int(key) in allowed, "unsupported cable price section")
        if int(key) in sections:
            result[int(key)] = value
    return result


def _sizing(spec, kind):
    settings = {**_SIZING_DEFAULTS, **spec}
    model = spec.get("cost_model", {})
    return dict(kind=kind, material="copper" if kind == "dc" else settings["ac_material"],
                slack_factor=settings[kind + "_slack_factor"], max_vdrop_pct=settings[kind + "_max_vdrop_pct"],
                min_section_mm2=spec.get(f"min_{kind}_section_mm2"), ambient_c=settings["ambient_c"],
                bundling_factor=settings["bundling_factor"], annual_equiv_hours=settings["annual_equiv_hours"],
                energy_price_usd_kwh=spec.get("energy_price_usd_kwh", model.get("energy_price_usd_kwh", 0.10)),
                cable_prices_usd_m=_prices(spec, kind))


def _jumpers(network, used_edges, string, usable, reach):
    """Only extensions and physical detours occupy tray. Factory leads offset conductor length."""
    modules = zip(string["module_ids"], string["module_zones"], string["module_points"],
                  string["module_extents"], strict=True)
    for (source, zone_a, a, (w1, l1)), (target, zone_b, b, (w2, l2)) in pairwise(modules):
        center = dist(a, b)
        dx = max(0.0, abs(b[0] - a[0]) - (w1 + w2) / 2)
        dy = max(0.0, abs(b[1] - a[1]) - (l1 + l2) / 2)
        gap = hypot(dx, dy, b[2] - a[2])
        cross_zone = zone_a != zone_b
        # Allow for round-off when subtracting absolute coordinates at the lead limit.
        tolerance = 4 * max(map(ulp, a + b))
        over_reach = reach is not None and center > reach + tolerance
        blocked = network.segment_blocked(a, b)
        if not (cross_zone or gap > usable + tolerance or over_reach or blocked):
            continue
        path = network.route_path(a, b, source_id=source, target_id=target, kind="dc_jumper", used_edges=used_edges)
        extension = path.one_way_m - usable if path.one_way_m > usable + tolerance else 0.0
        if not blocked and extension == 0:
            continue
        yield path, dict(from_module_id=source, to_module_id=target, from_zone=zone_a, to_zone=zone_b,
                         cross_zone=cross_zone, center_distance_m=center, edge_gap_m=gap,
                         routed_m=path.one_way_m, usable_lead_m=usable, extension_m=extension,
                         uses_crossing_ids=list(path.uses_crossing_ids))


def _route_circuits(network, strings, siting, spec, vmp, imp, power, voltage, phases, lead):
    used_edges = set()

    def route(start, end, source, target, kind):
        path = network.route_path(start, end, source_id=source, target_id=target, kind=kind, used_edges=used_edges)
        used_edges.update(path.edge_keys)
        return path

    dc, ac = [], []
    options = _sizing(spec, "dc")
    usable = lead["usable_m"]
    for string in strings:
        sid, inv = string["string_id"], string["inverter_id"]
        end = siting[inv]["point_m"]
        plus = route(string["first_module_m"], end, f"{sid}+", inv, "dc_pos")
        minus = route(string["last_module_m"], end, f"{sid}-", inv, "dc_neg")
        paths, jumpers = [plus, minus], []
        for path, jumper in _jumpers(network, used_edges, string, usable, lead["reach_m"]):
            used_edges.update(path.edge_keys)
            paths.append(path)
            jumpers.append(jumper)
        extension = fsum(j["extension_m"] for j in jumpers)
        loop = plus.one_way_m + minus.one_way_m + extension
        cable = size_circuit_cable(**options, loop_m=loop, design_current_a=imp,
                                   system_voltage_v=string["module_count"] * vmp)
        dc.append(dict(cable, **string, paths=paths, pole_plus_m=plus.one_way_m, pole_minus_m=minus.one_way_m,
                       jumper_extension_m=extension, jumper_count=len(jumpers), jumpers=jumpers))

    pcc, pcs = spec.get("pcc_point_m"), spec.get("pcs_point_m")
    if pcc is None:
        return dc, ac
    require(voltage > 0, "expected positive AC voltage")
    current = power * 1000 / ((sqrt(3) if phases == 3 else 1) * voltage)
    options = _sizing(spec, "ac")
    for inv, site in siting.items():
        start = site["point_m"]
        if pcs is None:
            paths = [route(start, pcc, inv, "PCC", "ac")]
        else:
            paths = [route(start, pcs, inv, "PCS", "ac"), route(pcs, pcc, "PCS", "PCC", "ac")]
        cable = size_circuit_cable(**options, phases=phases, one_way_m=fsum(p.one_way_m for p in paths),
                                   design_current_a=current, system_voltage_v=voltage)
        ac.append(dict(cable, inverter_id=inv, paths=paths))
    return dc, ac


def _native_wiring(dc, ac, vmp, imp):
    native = aggregate_native_wiring(dc, ac, pan_vmp_v=vmp, pan_imp_a=imp)
    losses = native["dc_by_subarray_mohm"]
    total = sum(c["module_count"] for c in dc)
    weighted = fsum(c["module_count"] * losses[c["subarray_id"]][1] for c in dc)
    native["weighted_dc_loss_fraction"] = round(weighted / total, 6)
    native["dc_by_subarray_mohm"] = {str(k): list(v) for k, v in losses.items()}
    return native


def _polyline(path):
    return dict(source_id=path.source_id, target_id=path.target_id, kind=path.kind,
                waypoints_m=[list(p) for p in path.waypoints_m], one_way_m=path.one_way_m,
                horizontal_m=path.horizontal_m, vertical_m=path.vertical_m, bend_count=path.bend_count,
                uses_crossing_ids=list(path.uses_crossing_ids), uses_shaft_ids=list(path.uses_shaft_ids))


def _schedule_row(circuit):
    fields = ("string_id", "zone", "subarray_id", "module_count", "inverter_id", "mppt", "one_way_m",
              "loop_m", "section_mm2", "voltage_drop_pct", "resistance_mohm", "purchase_m",
              "pole_plus_m", "pole_minus_m", "jumper_extension_m", "jumper_count", "jumpers")
    plus, minus = circuit["paths"][:2]
    home = plus if circuit["home_run_start_m"] == circuit["first_module_m"] else minus
    return dict(start_m=list(home.waypoints_m[0]), end_m=list(home.waypoints_m[-1]),
                pole_plus_start_m=list(circuit["first_module_m"]), pole_minus_start_m=list(circuit["last_module_m"]),
                cable_spec=f"铜 {circuit['parallel_runs']} × 2 × {circuit['section_mm2']} mm²",
                **{key: circuit[key] for key in fields})


def _segments(circuits):
    groups = defaultdict(list)
    for c in circuits:
        groups[c["kind"].upper(), c["material"], c["section_mm2"], c["parallel_runs"]].append(c)
    for (kind, metal, section, runs), group in groups.items():
        tray = shared_tray_summary([p for c in group for p in c["paths"]])
        yield dict(kind=kind, material=metal, section_mm2=section, parallel_runs=runs,
                   conductor_count=group[0]["cores"], one_way_m=fsum(c["one_way_m"] for c in group),
                   shared_tray_m=tray["shared_tray_m"], purchase_m=fsum(c["purchase_m"] for c in group),
                   purchase_allowance_pct=round((group[0]["slack_factor"] - 1) * 100, 6),
                   cost_usd=fsum(c["cable_capex_usd"] for c in group))


def _quantities(dc, ac, tray, segments, inverter_count):
    return dict(
        routed_sync=True, module_count=sum(c["module_count"] for c in dc), inverter_count=inverter_count,
        string_count=len(dc), dc_one_way_m=fsum(c["one_way_m"] for c in dc),
        dc_pole_plus_m=fsum(c["pole_plus_m"] for c in dc), dc_pole_minus_m=fsum(c["pole_minus_m"] for c in dc),
        dc_jumper_extension_m=fsum(c["jumper_extension_m"] for c in dc),
        dc_jumper_count=sum(c["jumper_count"] for c in dc),
        dc_loop_m=fsum(c["loop_m"] for c in dc), dc_cable_purchase_m=fsum(c["purchase_m"] for c in dc),
        ac_one_way_m=fsum(c["one_way_m"] for c in ac), ac_cable_purchase_m=fsum(c["purchase_m"] for c in ac),
        ac_total_core_m=fsum(c["total_core_m"] for c in ac), shared_tray_m=tray["shared_tray_m"],
        vertical_riser_m=tray["vertical_riser_m"], crossing_count=len(tray["crossing_ids_used"]),
        cable_cost_usd=fsum(s["cost_usd"] for s in segments), tray_sharing_ratio=tray["tray_sharing_ratio"],
        max_circuits_in_tray=tray["max_circuits_in_tray"], segments=segments,
    )


def _lifecycle_inputs(spec, bom, ac, siting_mode):
    keys = ("inverter_count", "cable_cost_usd", "shared_tray_m", "vertical_riser_m", "crossing_count", "dc_one_way_m")
    inputs = {key: bom[key] for key in keys}
    inputs.update(siting_mode=siting_mode, equipment_cost_usd=spec.get("equipment_cost_usd"),
                  ac_one_way_m=fsum(c["one_way_m"] * c["parallel_runs"] for c in ac))
    if "energy_price_usd_kwh" in spec:
        inputs["energy_price_usd_kwh"] = spec["energy_price_usd_kwh"]
    return inputs


def _scope(spec, siting, mode, siting_mode):
    selected = list(dict.fromkeys(s["site_id"] for s in siting.values()))
    count = len(spec["candidate_sites"])
    obstacles, crossings, shafts = (len(spec.get(key, ())) for key in ("keep_outs", "crossings", "shafts"))
    summary = (f"{mode}，在 {count} 处候选位置中按布线路径选取 {', '.join(map(str, selected))}，"
               f"考虑 {obstacles} 处禁入区、{crossings} 个穿越点、{shafts} 个竖井。")
    return dict(summary=summary, mode=mode, siting_mode=siting_mode, candidate_site_count=count,
                selected_site_ids=selected, keep_out_count=obstacles, crossing_count=crossings, shaft_count=shafts)


def _lead_disclosures(lead, origins, checks, bom):
    nominal = lead["nominal_total_m"]
    if nominal is not None:
        if lead["nominal_pos_m"] is not None:
            text = f"{nominal:g} m (+{lead['nominal_pos_m']:g} m, -{lead['nominal_neg_m']:g} m)"
        else:
            text = f"{nominal:g} m"
        kind = "document_fact" if lead["source_document"] else "user_assumption"
        note_parts = [p for p in (lead["model"], "支持定制" if lead["customizable"] else None) if p]
        origins.append(asdict(InputProvenance("routing.module_lead.nominal_m", text, kind,
                                              lead["source_document"] or "用户输入",
                                              "；".join(note_parts) if note_parts else None)))
    tier = lead["source_tier"]
    if tier == "user_explicit":
        origins.append(asdict(InputProvenance("routing.module_lead_usable_m", str(lead["usable_m"]),
                                              "user_assumption", lead["source"], lead["basis"])))
    elif tier == "model_datasheet":
        deduction = lead["usable_deduction_m"] or 0.0
        kind = "document_fact" if (lead["source_document"] and deduction == 0.0) else "user_assumption"
        origins.append(asdict(InputProvenance("routing.module_lead_usable_m", str(lead["usable_m"]),
                                              kind, lead["source"], lead["basis"])))
        if deduction > 0:
            origins.append(asdict(InputProvenance("routing.module_lead.usable_deduction_m", str(deduction),
                                                  "user_assumption", "用户输入", "标称至可用引线扣减余量")))
        if lead["customizable"]:
            checks.append("组件资料标称出厂引线支持定制，当前按标准标称长度推算实际可用长度，"
                          "请核实本项目订货引线规格及接线盒与弯折余量。")
        else:
            checks.append("当前按组件资料标称引线长度推算实际可用长度，请结合接线盒位置与弯折余量现场核实。")
    else:
        origins.append(asdict(InputProvenance("routing.module_lead_usable_m", str(lead["usable_m"]),
                                              "system_default", lead["source"], lead["basis"])))
        if bom["dc_jumper_count"] or bom["module_count"] > bom["string_count"]:
            checks.append("组串跳线按默认出厂引线可用长度（1.2 m，未知型号引线）估算，"
                          "请现场核实组件出厂引线长度及跨区跳线路径。")
    if lead["reach_m"] is not None:
        origins.append(asdict(InputProvenance("routing.module_lead_reach_m", str(lead["reach_m"]),
                                              "user_assumption", "用户输入")))


def _disclosures(spec, scope, circuits, bom, supplied_schedule, lead):
    origins, checks = [], []

    def record(key, value, supplied):
        kind = "user_assumption" if supplied else "system_default"
        source = "用户输入" if supplied else "三维布点与走线估算"
        origins.append(asdict(InputProvenance("routing." + key, str(value), kind, source)))

    record("modules", bom["module_count"], True)
    record("mppt_schedule", "指定组串分配" if supplied_schedule else "模型组串分配", supplied_schedule)
    record("candidate_sites", scope["candidate_site_count"], True)
    record("mode", scope["mode"], "mode" in spec)
    record("siting_mode", scope["siting_mode"], "siting_mode" in spec)
    for key, default in _SIZING_DEFAULTS.items():
        if key != "module_lead_usable_m":
            record(key, spec.get(key, default), key in spec)
    _lead_disclosures(lead, origins, checks, bom)
    for key in ("pcc_point_m", "pcs_point_m", "equipment_cost_usd", "energy_price_usd_kwh", "min_dc_section_mm2",
                "min_ac_section_mm2", "ac_weight", "clearance_m", "bend_allowance_m", "shared_tray_discount"):
        if spec.get(key) is not None:
            record(key, spec[key], True)
    for site in spec["candidate_sites"]:
        if not site.get("verified", False):
            checks.append(f"候选位置 {site['id']} 未经现场核实，请确认可达性、通风和检修净距。")
    if spec.get("pcc_point_m") is None:
        checks.append("未提供并网点 PCC 坐标，未规划交流馈线或回写交流线缆，请核实并网路径。")
    model = spec.get("cost_model", {})
    record("cost_model.tray_usd_per_m", model.get("tray_usd_per_m", DEFAULT_USD_COST_MODEL["tray_usd_per_m"]),
           "tray_usd_per_m" in model)
    if "tray_usd_per_m" not in model:
        checks.append("桥架采用系统默认美元单价，请按当地报价复核。")
    rates = {(c["kind"], c["section_mm2"]): c["unit_price_usd_m"] for c in circuits}
    for (kind, section), price in rates.items():
        supplied = section in _prices(spec, kind)
        record(f"cable_prices_usd_m.{kind}.{section}", price, supplied)
        if not supplied:
            checks.append("部分线缆采用系统默认美元单价，请按当地报价复核。")
    return dict(provenance=origins, unverified_items=list(dict.fromkeys(checks)))


def plan_siting_candidate(
    routing_spec, *, candidate=None, modules_source=None, mppt_source=None, pan_vmp_v, pan_imp_a,
    ac_power_kw, ac_voltage_v=380.0, phases=3, default_mppt_rows=None, pan_model=None,
) -> dict[str, object]:
    """Plan one candidate on a fresh network. Search estimates never reserve tray edges."""
    spec = _settings(routing_spec, candidate)
    lead = _resolve_module_lead(spec, pan_model=pan_model)
    modules, strings = _strings(spec, modules_source, mppt_source, default_mppt_rows)
    network = _network(spec, modules)
    mode = spec.get("mode", "centralized")
    siting = _site_inverters(network, spec, strings, mode)
    default = "roof_distributed" if mode == "distributed" else "roof_room"
    siting_mode = spec.get("siting_mode") or next(iter(siting.values()))["site_type"] or default
    require(siting_mode in DEFAULT_USD_COST_MODEL["site_equip_install_usd_per_inverter"], "invalid siting_mode")
    dc, ac = _route_circuits(network, strings, siting, spec, pan_vmp_v, pan_imp_a, ac_power_kw, ac_voltage_v,
                             phases, lead)
    native = _native_wiring(dc, ac, pan_vmp_v, pan_imp_a)
    paths = [path for c in dc + ac for path in c["paths"]]
    tray = shared_tray_summary(paths)
    segments = list(_segments(dc + ac))
    bom = _quantities(dc, ac, tray, segments, len(siting))
    scope = _scope(spec, siting, mode, siting_mode)
    supplied = mppt_source is not None or bool(spec.get("mppt_schedule"))
    return dict(name=spec.get("name", mode), mode=mode, siting_mode=siting_mode, siting=siting,
                polylines=[_polyline(path) for path in paths], string_schedule=[_schedule_row(c) for c in dc],
                cable_segments=segments, shared_tray=tray, shared_tray_m=tray["shared_tray_m"], bom=bom,
                native_wiring=native, lifecycle_inputs=_lifecycle_inputs(spec, bom, ac, siting_mode),
                search_scope=scope, module_lead=lead, cost_model=dict(spec.get("cost_model", {})),
                **_disclosures(spec, scope, dc + ac, bom, supplied, lead))


def project_wiring_overrides(plan) -> dict[str, object]:
    """Translate the JSON representation to the native variant patcher's numeric identifiers."""
    native = plan["native_wiring"]
    dc = {int(key): (float(r), float(f)) for key, (r, f) in native["dc_by_subarray_mohm"].items()}
    result = dict(dc_by_subarray_mohm=dc)
    if native["ac_by_inverter"]:
        result["ac_by_inverter"] = [(c["length_m"], c["material"], c["section_mm2"], c["parallel_runs"])
                                    for c in native["ac_by_inverter"]]
    return result


def design_losses_patch(plan, *, subarray_ids: Sequence[str], inverter_ids: Sequence[str]) -> dict[str, object]:
    """Prefer declared logical IDs, falling back to native array numbers and ordered inverter slots."""
    native = plan["native_wiring"]
    dc = []
    for key, (resistance, fraction) in native["dc_by_subarray_mohm"].items():
        name = str(key)
        if name not in subarray_ids:
            require(name.isdecimal() and 1 <= int(name) <= len(subarray_ids), f"unknown routed subarray {name}")
            name = subarray_ids[int(name) - 1]
        dc.append(dict(subarray_id=name, resistance_mohm=resistance, stc_loss_fraction=fraction))
    result = dict(wiring_loss=native["weighted_dc_loss_fraction"], dc_wiring_mohm=dc)
    ac = []
    for index, cable in enumerate(native["ac_by_inverter"]):
        name = cable["inverter_id"]
        if name not in inverter_ids:
            require(index < len(inverter_ids), "too many routed inverter cables")
            name = inverter_ids[index]
        ac.append(dict(cable, inverter_id=name))
    if ac:
        result["ac_wiring"] = ac
    return result


def _lifecycle_row(row):
    plan = row["routing"]
    metrics, economics = row["diagnostics"], row.get("economics") or {}
    useful = metrics.get("useful_yield_kwh")
    export_only = (economics.get("assumptions") or {}).get("export_only_on_native_self_use")
    revenue = economics.get("year1_revenue") if economics.get("currency") == "USD" and not export_only else None
    return dict(plan["lifecycle_inputs"], name=row.get("name") or plan["name"], run_id=row["run_id"],
                useful_yield_kwh=metrics.get("grid_kwh") if useful is None else useful,
                grid_kwh=metrics.get("grid_kwh"), ac_ohmic_loss_kwh=metrics.get("ac_ohmic_loss_kwh"),
                year1_revenue_usd=revenue, site_ids=list(dict.fromkeys(s["site_id"] for s in plan["siting"].values())),
                unverified_items=plan.get("unverified_items", []))


def evaluate_candidates_lifecycle(
    run_rows: Sequence[Mapping[str, object]], *, cost_model=None,
) -> dict[str, object]:
    """Value measured net energy once, preserving zero yield and zero USD settlements."""
    if cost_model is None and run_rows:
        cost_model = run_rows[0]["routing"].get("cost_model")
    candidates = [_lifecycle_row(row) for row in run_rows]
    # Revisions in a saved study can have the same display name.
    counts = Counter(c["name"] for c in candidates)
    for candidate in candidates:
        if counts[candidate["name"]] > 1:
            candidate["name"] = candidate["run_id"]
    return evaluate_routing_lifecycle(candidates, cost_model=cost_model)


def routing_bom_view(routing_plan: Mapping[str, object]) -> dict[str, object]:
    keys = ("string_schedule", "shared_tray", "polylines", "search_scope", "module_lead")
    return {**routing_plan["bom"], **{key: routing_plan[key] for key in keys if key in routing_plan}}


def _mppt_rows(model, bindings):
    ids = dict.fromkeys(s.inverter_id for s in model.spec.wiring.topology.strings)
    inverters = {name: i for i, name in enumerate(ids, 1)}
    groups = Counter((inverters[s.inverter_id], s.mppt, *bindings[s.string_id], s.module_count)
                     for s in model.spec.wiring.topology.strings)
    rows = [dict(inverter_idx=inv, mppt=mppt, subarray_id=array, orientation_id=orientation,
                 modules_per_string=series, parallel_strings=count, module_count=series * count)
            for (inv, mppt, array, orientation, series), count in groups.items()]
    return rows, list(ids)


def _design_bindings(model):
    intent = model.spec.intent
    strings = model.spec.wiring.topology.strings
    if not isinstance(intent, DetailedIntent):
        planes = {p.plane_id: i for i, p in enumerate(model.spec.planes, 1)}
        return list(planes), {s.string_id: (planes[s.plane_id], planes[s.plane_id]) for s in strings}
    plant = intent.plant
    counts = Counter()
    for table in plant.tables:
        counts[table.array_id, table.orientation_id] += table.rows * table.columns
    sizes = {s.string_id: s.module_count for s in strings}
    bindings = {}
    for index, array in enumerate(plant.arrays, 1):
        for key in array.string_ids:
            face = next((o for o in array.orientation_ids if counts[array.id, o]), None)
            require(counts[array.id, face] >= sizes[key], "string crosses orientation boundary")
            counts[array.id, face] -= sizes[key]
            bindings[key] = index, face
    return [a.id for a in plant.arrays], bindings


def design_inputs(model, components):
    """Recover one electrical basis and the solved physical MPPT order from the design."""
    panel, inverter = set(), set()
    for component in components:
        if component.kind == "PAN":
            fields = {f.key.casefold(): f.raw for f in component.fields if len(f.path) <= 1}
            panel.add((component.model, float(fields["vmp"]), float(fields["imp"])))
        elif component.kind == "OND":
            fields = {f.key.casefold(): f.raw for f in component.fields
                      if f.path and f.path[-1].casefold() in ("converter", "tconverter")}
            inverter.add((float(fields["pnomconv"]), float(fields.get("voutconv", 380))))
    require(len(panel) == len(inverter) == 1, "routing requires common PAN and OND electrical ratings")
    (pan_model, vmp, imp), = panel
    (power, voltage), = inverter
    arrays, bindings = _design_bindings(model)
    rows, inverters = _mppt_rows(model, bindings)
    electrical = dict(pan_model=pan_model, pan_vmp_v=vmp, pan_imp_a=imp, ac_power_kw=power, ac_voltage_v=voltage,
                      default_mppt_rows=rows)
    return electrical, arrays, inverters


def project_mppt_rows(model, subarrays):
    """Bind imported trackers only when orientation and series length identify their native array."""
    owners = defaultdict(list)
    for array in subarrays:
        orientation = array["orientation_id"]
        owners[f"plane-{orientation}", array["modules_per_string"]].append((array["subarray_id"], orientation))
    bindings = {}
    for string in model.spec.wiring.topology.strings:
        matches = owners[string.plane_id, string.module_count]
        require(len(matches) == 1, "ambiguous imported subarray assignments, supply routing.mppt_schedule")
        bindings[string.string_id] = matches[0]
    rows, _ = _mppt_rows(model, bindings)
    return rows


def check_inventory(plan, subarrays, inverter_count):
    """A native resistance patch cannot change string lengths, quantities or inverter inventory."""
    expected = Counter()
    for row in subarrays:
        expected[row["subarray_id"], row["modules_per_string"]] += row["parallel_strings"]
    actual = Counter((row["subarray_id"], row["module_count"]) for row in plan["string_schedule"])
    require(actual == expected and len(plan["siting"]) == inverter_count,
            "routing MPPT schedule differs from the electrical inventory")


def project_candidates(spec):
    if "candidates" not in spec:
        return [None]
    candidates = spec["candidates"]
    require(isinstance(candidates, list) and candidates and all(isinstance(c, dict) for c in candidates),
            "expected a non-empty list of routing candidates")
    names = [candidate.get("name") for candidate in candidates]
    require(all(isinstance(name, str) and name.strip() and name.isprintable() for name in names)
            and len(set(names)) == len(names), "expected distinct routing candidate names")
    return candidates

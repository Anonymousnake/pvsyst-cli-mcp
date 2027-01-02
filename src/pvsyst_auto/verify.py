"""Offline reconstruction of a physical model, its measured output and its economics."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from math import fsum
from zipfile import ZipFile

from . import domain, intake
from .domain import require
from .intake.bundle import json_object
from .native.session import compile_native_plan


@dataclass
class Run:
    metadata: dict
    receipt: domain.NativeReceipt
    inputs: dict[str, bytes]
    result: bytes
    documents: dict[str, intake.Document]
    direct_input: bytes | None = None
    pdf: bytes | None = None

    def prepared(self, files):
        if self.direct_input is None:
            return None
        raw = self.metadata["spec"]
        require(type(raw) is dict, "invalid stored design")
        cls = domain.DetailedDesignSpec if raw.get("type") == "DetailedDesignSpec" else domain.DirectDesignSpec
        spec = domain.decode_value(cls, raw)
        packet = prepare(files, spec, self.documents)
        require(direct_input(packet) == self.direct_input, "saved design input mismatch")
        return packet

    def reconstruct(self, files):
        packet = self.prepared(files)
        if packet is None:
            return None, None
        plan = self.receipt.execution
        roles = {d.role: self.inputs[d.name] for d in plan.dependencies if d.role in ("MET", "SIT")}
        model, compiled, points = compile_design(files, packet, self.documents, roles["MET"], roles["SIT"])
        require(execution(model, compiled, plan.runtime) == plan and dict(compiled.inputs) == self.inputs,
                "independent native compilation mismatch")
        return packet, points


def prepare(files, spec, documents):
    docs = tuple(dict.fromkeys(documents.values()))
    if documents["weather"].extension != "met":
        return intake.prepare_design(spec, documents=docs)
    met, sit = documents["weather"], documents["site"]
    return intake.prepare_met_design(spec, tuple(d for d in docs if d not in (met, sit)), met, sit, files.met_inputs)


def component_inputs(packet, documents):
    """Recover each inspected component by content for ratings and compilation."""
    bodies = {(d.extension.upper(), sha256(d.data).hexdigest()): d.data
              for d in set(documents.values()) if d.extension in ("pan", "ond", "btr")}
    inputs = []
    for snapshot in packet.components or (packet.module, packet.inverter):
        key = snapshot.kind, snapshot.sha256
        require(key in bodies, f"{snapshot.model} changed after inspection")
        inputs.append((snapshot.kind, snapshot.model, bodies[key]))
    if isinstance(packet.design, domain.DetailedDesignSpec):
        return dict(components=tuple(inputs))
    return dict(panel=inputs[0][2], inverter=inputs[1][2])


def direct_input(packet):
    return domain.canonical_bytes(("pvsyst_auto", "direct-input", ("design", packet.design)))


def pricing_spec(data):
    terms = dict(data)
    terms.pop("sources", None)
    periods = []
    for period in terms.pop("periods", ()):
        values = dict(period)
        values["months"] = tuple(values.get("months", ()))
        periods.append(domain.TariffPeriodSpec(**values))
    return domain.PricingSpec(periods=tuple(periods), **terms)


def grid_energy(receipt):
    grid = next((s for s in receipt.readback.series if s.variable == "E_Grid"), None)
    require(grid is not None and grid.unit == "kWh", "missing signed E_Grid kWh")
    intent = receipt.execution.model.spec.intent
    limit = intent.export_limit_kw
    if isinstance(intent, domain.DetailedIntent) and intent.plant.storage and intent.plant.storage.grid_limit_kw is not None:
        limit = intent.plant.storage.grid_limit_kw
    if limit is not None:
        maximum = limit * receipt.execution.output.cadence_seconds / 3600
        require(max(grid.samples) <= maximum + 0.001, "interval exceeds the grid export limit")
    return fsum(grid.samples)


def _limited_components(packet):
    design = packet.design
    limits = {packet.inverter.model: design}
    if isinstance(design, domain.DetailedDesignSpec) and design.features.subarrays:
        limits = {a.inverter.source_id: a.inverter for a in design.features.subarrays}
    for snapshot in packet.components or (packet.module, packet.inverter):
        if snapshot.kind == "OND":
            ref = limits[snapshot.model]
            for field, limit in (("operating_current_a", ref.imax_mppt_a),
                                 ("short_circuit_current_a", ref.isc_max_mppt_a)):
                if limit is not None:
                    observed = getattr(snapshot, field)
                    require(observed is None or limit <= observed, f"{snapshot.model}: MPPT {field} exceeds OND limit")
                    snapshot = replace(snapshot, **{field: limit})
        yield snapshot


def solve(packet, weather_digest):
    from . import modeling

    weather = packet.weather
    station = packet.station
    require(len(weather.timestamps_utc) == 8760 and weather.cadence_seconds == 3600,
            "native compilation requires 8760 hourly weather intervals")
    start = datetime.fromtimestamp(weather.timestamps_utc[0] + station.offset * 60, timezone.utc)
    require((start.month, start.day, start.hour, start.minute, start.second) == (1, 1, 0, 0, 0)
            and datetime(start.year, 12, 31).timetuple().tm_yday == 365,
            "native compilation requires a full non-leap year of local hourly weather")
    if isinstance(weather, domain.WeatherSeries):
        require(min(weather.temperature_c) > -273.15 and (weather.dhi_w_m2 is None or all(
                d <= g for d, g in zip(weather.dhi_w_m2, weather.ghi_w_m2, strict=True))), "invalid weather observations")
    design = packet.design
    components = tuple(_limited_components(packet))
    if isinstance(design, domain.DetailedDesignSpec):
        topology, wiring = modeling.expand_wiring(design, components=components)
        _, geometry = modeling.resolve_fields(design, components=components, topology=topology)
    else:
        module, inverter = components
        topology, wiring = modeling.expand_wiring(design, module=module, inverter=inverter)
        _, geometry = modeling.resolve_fields(design, module=module, topology=topology)
    model, fields = modeling.solve(design, ledger=packet.ledger, components=components,
                                   topology=topology, weather_digest=weather_digest,
                                   mapped_wind=weather.wind_m_s is not None, load=packet.load)
    points = modeling.placement(model, fields)
    origins = {p.parameter: p for p in (*geometry, *wiring, *packet.provenance)}
    return model, fields[0] if len(fields) == 1 else fields, points, tuple(origins.values())


def compile_design(files, packet, documents, met, sit):
    site = files.inspect_site(sit)
    for field, expected, tolerance in (("latitude", packet.station.latitude, 0.01),
                                       ("longitude", packet.station.longitude, 0.01),
                                       ("elevation_m", packet.station.elevation_m, 2)):
        require(field in site and abs(site[field] - expected) <= tolerance, "compiled station coordinates differ")
    if documents["weather"].extension == "met":
        _, expected_met, expected_sit = files.met_inputs(documents["weather"].data, documents["site"].data,
                                                         packet.station)
        require((met, sit) == (expected_met, expected_sit), "changed native station inputs")
    model, field, points, _ = solve(packet, sha256(met).hexdigest())
    compiled = files.compile(model, field, points, packet.station, packet.weather, met, sit, parent_variant=None,
                             load=packet.load, **component_inputs(packet, documents))
    return model, compiled, points


def execution(model, compiled, runtime):
    return compile_native_plan(model, dependencies=compiled.dependencies, runtime=runtime, output=compiled.output,
                               materialization_sha256=compiled.materialization_sha256)


def metrics(receipt, dc_kwp, pricing, load):
    from . import decision

    diagnostics = decision.summarize_diagnostics(receipt, dc_kwp=dc_kwp)
    require(diagnostics["grid_kwh"] == grid_energy(receipt), "grid energy mismatch")
    economics = None
    if pricing is not None:
        economics = decision.calculate_economics(receipt, pricing_spec(pricing), dc_kwp=dc_kwp, load=load)
    return dict(diagnostics=diagnostics, economics=economics)


def _recompute(files, run):
    plan = run.receipt.execution
    packet, points = run.reconstruct(files)
    files.validate(run.receipt, run.inputs, run.result, packet.weather if packet else None, points)
    meta = run.metadata
    capacity = files.capacity(plan.model, run.inputs, plan.dependencies)
    require(all(meta[key] == value for key, value in capacity.items()), "capacity mismatch")
    values = metrics(run.receipt, capacity["dc_kwp"], meta["pricing"], packet.load if packet else None)
    for key, value in values.items():
        require(json.loads(json.dumps(value)) == meta[key], f"recomputed {key} mismatch")
    return values


def _read_run(data):
    from .delivery.integrity import verify_archive

    artifact = verify_archive(data)
    binding, = artifact.adjudication.receipts
    receipt = binding.receipt
    with ZipFile(BytesIO(data)) as archive:
        meta = json_object(archive.read("evidence/run.json"))
        inputs = {d.name: archive.read("runs/01/native/" + d.name) for d in receipt.execution.dependencies}
        result = archive.read("runs/01/native/UserHourly/Intervals.csv")
        report = "runs/01/native/UserReports/Report.pdf"
        pdf = archive.read(report) if report in archive.namelist() else None
        require(pdf is None or pdf.startswith(b"%PDF-"), "invalid official PDF report")
        documents = {}
        for key, record in meta["documents"].items():
            content = archive.read("evidence/source/" + record["id"])
            documents[key] = intake.Document(record["name"], record["kind"], "1", content)
        direct = archive.read("evidence/inputs.json") if meta.get("spec") else None
    require(meta["run_id"] == binding.candidate_id and isinstance(meta["provenance"], dict)
            and set(meta["provenance"]) == {"facts", "assumptions", "defaults"}, "run metadata mismatch")
    return Run(meta, receipt, inputs, result, documents, direct, pdf=pdf)


OBJECTIVES = ("energy", "year1_revenue", "npv", "incremental_npv", "routing_lifecycle_npv")
_TIE_RULES = {
    "energy": "按净有效发电量（useful_yield_kwh，无负荷/储能时取 E_Grid）降序；数值完全相同时并列",
    "year1_revenue": "按首年收益（year1_revenue）降序；数值完全相同时并列",
    "npv": "按净现值（npv）降序；数值完全相同时并列",
    "incremental_npv": "按相对参考方案的增量净现值（incremental_npv）降序；数值完全相同时并列",
    "routing_lifecycle_npv": "按全生命周期净现值（USD）降序；净现值相同时按全生命周期总成本（USD）升序，再按方案名称字典序",
}
_SOURCE_LABELS = {
    "explicit": "显式指定目标",
    "routing_default": "路由运行默认目标",
    "fallback_default": "默认回退目标",
}
_WINNER_KEYS = ("winner", "recommendation", "selected_id")
_SYNC_COST_KEYS = ("study_years", "discount_rate", "degradation", "tariff_escalation", "opex_escalation")


def _pricing_signature(row):
    pricing = row.get("pricing")
    if not isinstance(pricing, dict):
        return None
    clean = {k: v for k, v in pricing.items() if k != "sources"}
    return json.dumps(clean, sort_keys=True, ensure_ascii=False)


def effective_routing_cost_model(rows, base_cost_model=None):
    base = dict(base_cost_model or (rows[0]["routing"].get("cost_model") if rows and rows[0].get("routing") else {}) or {})
    if not rows:
        return base or None
    sigs = {_pricing_signature(row) for row in rows}
    if len(sigs) != 1 or None in sigs:
        return base or None
    if not all((row.get("economics") or {}).get("currency") == "USD"
               and not ((row.get("economics") or {}).get("assumptions") or {}).get("export_only_on_native_self_use")
               for row in rows):
        return base or None
    pricing = rows[0].get("pricing") or {}
    for key in _SYNC_COST_KEYS:
        if key in pricing:
            base[key] = pricing[key]
    return base or None


def _pricing_audit(rows, objective):
    warnings = []
    sigs = {_pricing_signature(row) for row in rows}
    if len(rows) > 1 and len(sigs) > 1 and objective != "energy":
        warnings.append("研究内各候选电价口径不一致（存在单独调价或币种差异），在统一按 study_id 调用 pv_price 对齐所有候选前不输出最终推荐方案。")
        return False, warnings
    if objective == "routing_lifecycle_npv":
        currencies = {row["economics"]["currency"] for row in rows if (row.get("economics") or {}).get("currency")}
        if currencies and currencies != {"USD"}:
            names = "/".join(sorted(currencies))
            warnings.append(
                f"当前研究主目标为美元口径 routing_lifecycle_npv，已配置的非美元电价（{names}）未并入三维走线美元净现值排序；"
                f"如需按 {names} 经济性排序，请在 pv_price 显式传入 objective=\"npv\" 或 \"year1_revenue\"。"
            )
        if any(((row.get("economics") or {}).get("assumptions") or {}).get("export_only_on_native_self_use") for row in rows):
            warnings.append("当前电价仅按余电上网 E_Grid 计费（未含厂内自发自用节省），三维走线美元净现值仍沿用统一电价折现，未代入局部余电收益；"
                            "如需按实际电价计入，请在 pv_price 提供 import_rate。")
    if any(row.get("bess") for row in rows):
        warnings.append("多方案主排序基于光伏侧指标；各方案后处理储能调度/初筛结果已按单方案独立记录。")
    return True, warnings


def resolve_objective(explicit=None, *, has_routing=False, fallback="energy"):
    if explicit is not None:
        require(explicit in OBJECTIVES, "unsupported objective")
        return explicit, "explicit"
    if has_routing:
        return "routing_lifecycle_npv", "routing_default"
    require(fallback in OBJECTIVES, "unsupported objective")
    return fallback, "fallback_default"


def tie_break_rule(objective):
    require(objective in _TIE_RULES, "unsupported objective")
    return _TIE_RULES[objective]


def failed_record(row):
    errors = row.get("errors") or ()
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    missing = list(row.get("missing_inputs") or ())
    status = row.get("status") or "error"
    reason = first.get("message") or (", ".join(missing) if missing else status)
    return dict(
        name=row.get("name"),
        status=status,
        stage=first.get("stage"),
        code=first.get("code") or ("needs_input" if status == "needs_input" else "error"),
        field=first.get("field"),
        message=reason,
        missing_inputs=missing,
    )


def sanitize_routing_comparison(routing_comparison, *, complete, objective, pricing_consistent=True):
    if not routing_comparison:
        return None
    result = dict(routing_comparison)
    candidates = result.get("candidates") or ()
    leader = result.get("winner") or (candidates[0]["name"] if candidates else None)
    if not complete or not pricing_consistent:
        for key in _WINNER_KEYS:
            result.pop(key, None)
        result["comparison_complete"] = bool(complete)
        if not pricing_consistent:
            result["pricing_consistent"] = False
        if leader is not None:
            result["provisional_leader"] = leader
        return result
    result["comparison_complete"] = True
    if leader is not None:
        result["economic_leader"] = leader
    if objective != "routing_lifecycle_npv":
        for key in _WINNER_KEYS:
            result.pop(key, None)
    return result


def _energy_value(row):
    diagnostics = row.get("diagnostics") or {}
    value = diagnostics.get("useful_yield_kwh")
    return diagnostics.get("grid_kwh") if value is None else value


def _routing_rank(routing_comparison, reference):
    require(routing_comparison is not None and routing_comparison.get("candidates"),
            "routing lifecycle ranking requires routed candidates")
    currency = routing_comparison["currency"]
    candidates = routing_comparison["candidates"]
    scores = [
        dict(rank=c["rank"], name=c["name"], run_id=c.get("run_id"), value=c["lifecycle_net_value_usd"],
             unit=currency, total_lifecycle_cost_usd=c["total_lifecycle_cost_usd"],
             useful_yield_kwh=c["useful_yield_kwh"])
        for c in candidates
    ]
    top = (candidates[0]["lifecycle_net_value_usd"], candidates[0]["total_lifecycle_cost_usd"])
    tied = [c["name"] for c in candidates if (c["lifecycle_net_value_usd"], c["total_lifecycle_cost_usd"]) == top]
    margin = routing_comparison.get("delta_vs_runner_up_usd")
    return dict(objective="routing_lifecycle_npv", reference=reference, ranking=scores,
                recommendation=scores[0]["name"], selected_id=scores[0]["name"],
                tied=tied if len(tied) > 1 else [], margin=margin, delta_vs_runner_up_usd=margin)


def _score_rows(rows, field):
    scores = []
    for row in rows:
        value = _energy_value(row) if field == "energy" else (row.get("economics") or {}).get(field)
        if value is not None:
            scores.append(dict(name=row["name"], run_id=row["run_id"], value=value))
    return scores


def rank(rows, objective, reference, *, routing_comparison=None):
    require(objective in OBJECTIVES, "unsupported objective")
    if objective == "routing_lifecycle_npv":
        return _routing_rank(routing_comparison, reference)
    field = "npv" if objective == "incremental_npv" else objective
    scores = _score_rows(rows, field)
    if field != "energy":
        currencies = {r["economics"]["currency"] for r in rows if r.get("economics")}
        require(len(currencies) <= 1, "comparison requires a common currency")
    baseline = next((r for r in scores if r["name"] == reference), None)
    if objective == "incremental_npv":
        require(baseline is not None, "incremental NPV needs a priced reference candidate")
        offset = baseline["value"]
        for row in scores:
            row["value"] -= offset
    elif baseline is not None:
        for row in scores:
            row["delta"] = row["value"] - baseline["value"]
    scores.sort(key=lambda row: -row["value"])
    if not scores:
        return dict(objective=objective, ranking=[], recommendation=None, warnings=["No comparable objective values"])
    best = [row["name"] for row in scores if row["value"] == scores[0]["value"]]
    return dict(objective=objective, reference=reference, ranking=scores, recommendation=best[0],
                selected_id=best[0], tied=best if len(best) > 1 else [])


def _energy_highlight(rows):
    scored = [(val, row) for row in rows if (val := _energy_value(row)) is not None]
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    top_val, top_row = scored[0]
    delta = top_val - scored[1][0] if len(scored) > 1 else None
    return dict(name=top_row["name"], run_id=top_row.get("run_id"), metric="useful_yield_kwh",
                value=top_val, unit="kWh", delta_vs_runner_up=delta)


def _economic_highlight(rows, routing_comparison):
    if routing_comparison and routing_comparison.get("candidates"):
        top = routing_comparison["candidates"][0]
        return dict(name=top["name"], run_id=top.get("run_id"), metric="lifecycle_net_value_usd",
                    value=top["lifecycle_net_value_usd"], unit=routing_comparison["currency"],
                    delta_vs_runner_up=routing_comparison.get("delta_vs_runner_up_usd"))
    currencies = {r["economics"]["currency"] for r in rows if r.get("economics")}
    if len(currencies) != 1:
        return None
    scored = [(r["economics"]["npv"], r) for r in rows if (r.get("economics") or {}).get("npv") is not None]
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    top_val, top_row = scored[0]
    delta = top_val - scored[1][0] if len(scored) > 1 else None
    return dict(name=top_row["name"], run_id=top_row.get("run_id"), metric="npv",
                value=top_val, unit=next(iter(currencies)), delta_vs_runner_up=delta)


def _objective_unit(objective, rows, routing_comparison):
    if objective == "energy":
        return "kWh"
    if objective == "routing_lifecycle_npv":
        return routing_comparison["currency"] if routing_comparison else "USD"
    currencies = [r["economics"]["currency"] for r in rows if r.get("economics")]
    return currencies[0] if currencies else ""


def _basis_text(objective, source, complete, scores, tied, margin, unit, failed_names, total, succeeded):
    if not complete:
        names = "、".join(map(str, failed_names))
        if not succeeded:
            return f"全部候选执行失败（0/{total}，失败候选：{names}），无法形成最终推荐。"
        return f"比选未完成（成功 {succeeded}/{total}，失败候选：{names}），不输出最终推荐，仅列出已完成候选暂排。"
    source_label = _SOURCE_LABELS.get(source, source)
    if not scores:
        return f"按生效目标 {objective}（{source_label}）缺少可比指标，未输出推荐方案。"
    if tied:
        return f"按生效目标 {objective}（{source_label}）排序，{'、'.join(tied)} 并列第 1。"
    leader = scores[0]["name"]
    if len(scores) > 1 and margin is not None:
        suffix = f" {unit}" if unit else ""
        return (f"按生效目标 {objective}（{source_label}）排序，{leader} 位列第 1，"
                f"领先第 2 名 {scores[1]['name']} {margin:,.2f}{suffix}。")
    return f"按生效目标 {objective}（{source_label}）排序，{leader} 位列第 1。"


def _complete_comparison(result, rows, objective, objective_source, ranked, routing_comparison, unit, margin):
    scores = ranked["ranking"]
    tied = ranked.get("tied", [])
    selected = ranked.get("selected_id")
    result.update(ranking=scores, recommendation=ranked.get("recommendation"), selected_id=selected, tied=tied)
    if selected is not None:
        result["winner"] = selected
    if margin is not None:
        result["margin"] = margin
    if objective == "routing_lifecycle_npv" and ranked.get("delta_vs_runner_up_usd") is not None:
        result["delta_vs_runner_up_usd"] = ranked["delta_vs_runner_up_usd"]
    highlights = dict(primary_objective=objective, primary_recommendation=selected)
    if economic := _economic_highlight(rows, routing_comparison):
        highlights["best_economic"] = economic
    if energy := _energy_highlight(rows):
        highlights["best_energy"] = energy
    result["highlights"] = highlights
    result["recommendation_basis"] = _basis_text(
        objective, objective_source, True, scores, tied, margin, unit, (), result["total_candidates"], len(rows))
    return result


def _inconsistent_pricing(result, rows, objective, reference, routing_comparison):
    result["pricing_consistent"] = False
    try:
        ranked = rank(rows, objective, reference, routing_comparison=routing_comparison)
        provisional = [dict(item, rank=i) for i, item in enumerate(ranked["ranking"], 1)]
    except ValueError:
        provisional = []
    result["provisional_ranking"] = provisional
    if provisional:
        result["provisional_leader"] = provisional[0]["name"]
    result["recommendation_basis"] = "研究内各候选电价口径不一致，暂不输出最终推荐方案，请按 study_id 统一调价后再比较。"
    return result


def build_comparison(rows, *, objective, objective_source, reference=None, failed_details=(),
                     total_candidates=None, routing_comparison=None, preview=False):
    failed = [dict(item) for item in failed_details]
    failed_names = [item.get("name") for item in failed]
    run_warnings = tuple(w for row in rows for w in (row.get("warnings") or ()))
    succeeded = len(rows)
    total = total_candidates if total_candidates is not None else succeeded + len(failed)
    complete = bool(rows) and not failed and succeeded == total
    if not rows:
        status = "needs_input" if failed and all(item.get("status") == "needs_input" for item in failed) else "error"
    else:
        status = "partial" if failed else ("preview" if preview else "ok")
    result = dict(
        status=status, study_status=status, comparison_complete=complete,
        objective=objective, objective_source=objective_source, reference=reference,
        tie_break_rule=tie_break_rule(objective), total_candidates=total,
        succeeded_count=succeeded, failed_count=len(failed),
        failed_candidates=failed_names, failed_details=failed, warnings=list(dict.fromkeys(run_warnings)),
    )
    if failed:
        names = "、".join(map(str, failed_names))
        result["warnings"].append(
            f"部分候选方案执行失败（{names}），在全部候选完成前不输出最终推荐方案。"
            if rows else f"全部候选方案执行失败（{names}），无法输出推荐方案。"
        )
    if preview or not rows:
        result["provisional_ranking"] = []
        result["recommendation_basis"] = _basis_text(
            objective, objective_source, complete, [], [], None, "", failed_names, total, succeeded)
        return result
    pricing_ok, pricing_warnings = _pricing_audit(rows, objective)
    result["warnings"] = list(dict.fromkeys((*result["warnings"], *pricing_warnings)))
    if not pricing_ok:
        return _inconsistent_pricing(result, rows, objective, reference, routing_comparison)
    ranked = rank(rows, objective, reference, routing_comparison=routing_comparison)
    scores = ranked["ranking"]
    unit = _objective_unit(objective, rows, routing_comparison)
    margin = ranked.get("margin") if ranked.get("margin") is not None else (
        scores[0]["value"] - scores[1]["value"] if len(scores) > 1 else None)
    result["warnings"] = list(dict.fromkeys((*result["warnings"], *(ranked.get("warnings") or ()))))
    if not complete:
        provisional = [dict(item, rank=i) for i, item in enumerate(scores, 1)]
        result["provisional_ranking"] = provisional
        if provisional:
            result["provisional_leader"] = provisional[0]["name"]
        result["recommendation_basis"] = _basis_text(
            objective, objective_source, False, scores, [], None, unit, failed_names, total, succeeded)
        return result
    return _complete_comparison(result, rows, objective, objective_source, ranked, routing_comparison, unit, margin)


def _verify_unified_comparison(comparison, runs, routing_ext):
    rows = [r.metadata for r in runs]
    ids = [r.metadata["run_id"] for r in runs]
    require(comparison.get("run_ids") == ids, "comparison run identity mismatch")
    objective = comparison.get("objective")
    source = comparison.get("objective_source")
    require(objective in OBJECTIVES and source in _SOURCE_LABELS, "invalid comparison objective")
    failed = comparison.get("failed_details")
    failed_names = comparison.get("failed_candidates")
    require(isinstance(failed, list) and isinstance(failed_names, list), "invalid failed candidate records")
    require([item.get("name") for item in failed] == failed_names, "failed candidate list mismatch")
    require(comparison.get("succeeded_count") == len(runs)
            and comparison.get("failed_count") == len(failed)
            and comparison.get("total_candidates") == len(runs) + len(failed), "comparison count mismatch")
    routing_comp = None
    if runs and all(row.get("routing") for row in rows):
        if objective == "routing_lifecycle_npv":
            require(routing_ext is not None, "routing extension required to verify routing lifecycle comparison")
        if routing_ext is not None:
            model = effective_routing_cost_model(rows, comparison.get("cost_model") or None)
            routing_comp = routing_ext.evaluate_candidates_lifecycle(rows, cost_model=model)
    expected = build_comparison(rows, objective=objective, objective_source=source,
                                reference=comparison.get("reference"), failed_details=failed,
                                total_candidates=comparison["total_candidates"], routing_comparison=routing_comp)
    if not expected["comparison_complete"] or expected.get("pricing_consistent") is False:
        require(not (set(_WINNER_KEYS) & comparison.keys()), "incomplete or inconsistent comparison must not contain a final recommendation")
    checked = ("status", "study_status", "comparison_complete", "pricing_consistent", "objective", "objective_source",
               "reference", "tie_break_rule", "ranking", "recommendation", "selected_id", "winner", "tied", "margin",
               "delta_vs_runner_up_usd", "highlights", "provisional_ranking", "provisional_leader")
    for key in checked:
        require(comparison.get(key) == expected.get(key), "comparison differs from verified metrics")


def _read_comparison_archive(archive, data, routing_ext):
    require(data[-22:-18] == b"PK\x05\x06" and not archive.comment, "invalid comparison ZIP ending")
    members = archive.infolist()
    require(len(members) <= 10000 and sum(m.file_size for m in members) <= 512 * 1024**2,
            "oversized comparison")
    manifest = json_object(archive.read("manifest.json"))["files"]
    require(type(manifest) is dict, "invalid comparison manifest")
    names = set(manifest) | {"manifest.json"}
    require(len(names) == len(members) and set(archive.namelist()) == names, "comparison inventory mismatch")
    for name, digest in manifest.items():
        require(sha256(archive.read(name)).hexdigest() == digest, "comparison member changed")
    comparison = json_object(archive.read("comparison.json"))
    ids = comparison["run_ids"]
    require(type(ids) is list and all(type(i) is str and "/" not in i and "\\" not in i for i in ids)
            and len(ids) == len(set(ids)), "invalid run selection")
    require(bool(ids) or comparison.get("comparison_complete") is False, "invalid run selection")
    require(set(manifest) == {"comparison.json", "report.md", "summary.csv", *[f"runs/{i}.zip" for i in ids]},
            "missing or unbound comparison member")
    runs = [_read_run(archive.read(f"runs/{key}.zip")) for key in ids]
    require([r.metadata["run_id"] for r in runs] == ids, "comparison run identity mismatch")
    if "comparison_complete" in comparison:
        _verify_unified_comparison(comparison, runs, routing_ext)
    else:
        rows = [r.metadata for r in runs]
        ranking = rank(rows, rows[0].get("objective") or "energy", rows[0].get("reference"))
        require(comparison == dict(run_ids=ids, **ranking), "comparison differs from verified metrics")
    return runs, comparison


def read_runs(data, *, routing_ext=None):
    """A comparison groups independently sealed runs, each with its own ledger and request."""
    with ZipFile(BytesIO(data)) as archive:
        if "comparison.json" not in archive.namelist():
            return [_read_run(data)]
        runs, _ = _read_comparison_archive(archive, data, routing_ext)
        return runs


def verify_study(files, data, mode, *, routing_ext=None):
    require(mode in ("integrity", "recompute"), "unsupported verification mode")
    with ZipFile(BytesIO(data)) as archive:
        if "comparison.json" in archive.namelist():
            runs, comparison = _read_comparison_archive(archive, data, routing_ext)
        else:
            runs, comparison = [_read_run(data)], None
    results = []
    for run in runs:
        row = {"run_id": run.metadata["run_id"], "provenance": run.metadata["provenance"],
               "unverified_items": run.metadata["unverified_items"]}
        if mode == "recompute":
            row.update(_recompute(files, run))
        results.append(row)
    summary = dict(status="ok", mode=mode, archive_integrity="passed", runs=results,
                   engineering_recomputation="passed" if mode == "recompute" else "not_requested")
    if comparison and "comparison_complete" in comparison:
        for key in ("study_status", "comparison_complete", "objective", "total_candidates",
                    "succeeded_count", "failed_count", "failed_candidates"):
            if key in comparison:
                summary[key] = comparison[key]
    return summary

"""Read evidence and actionable items from a verbose single-project design response."""
from __future__ import annotations

import re

_ALIASES = {
    "pan": "module", "ond": "inverter", "fieldtilt": "tilt", "fieldazim": "azimuth",
    "field_tilt": "tilt", "field_azimuth": "azimuth", "tilt_deg": "tilt", "azimuth_deg": "azimuth",
    "dc_wire_length_m": "losses.dc_wiring", "dc_wiring": "losses.dc_wiring",
    "losses.dc_wiring_loss_pct": "losses.dc_wiring", "dc_wiring_loss_pct": "losses.dc_wiring",
    "dc_wiring_resistance_mohm": "losses.dc_wiring", "loss_model.string_routes": "losses.dc_wiring",
    "u_factor": "losses.UFactor", "ufactor": "losses.UFactor", "losses.ufactor": "losses.UFactor",
    "loss_model.u_factor": "losses.UFactor", "thermal": "losses.UFactor",
    "soiling": "losses.soiling", "soiling_pct": "losses.soiling", "loss_model.soiling_pct": "losses.soiling",
    "unavailability": "losses.unavailability", "ac_cabling": "losses.ac_cabling", "iam": "losses.iam",
    "ground_albedo": "bifacial.ground_albedo", "dc_mismatch_pct": "losses.PMismMPP",
    "mismatch_pct": "losses.PMismMPP", "loss_model.mismatch_pct": "losses.PMismMPP",
    "losses.pmismmpp": "losses.PMismMPP", "losses.string_mismatch_pct": "losses.PMismMPP",
    "module_quality_pct": "losses.ModuleQualityLoss", "loss_model.module_quality_pct": "losses.ModuleQualityLoss",
    "losses.modulequalityloss": "losses.ModuleQualityLoss", "losses.module_quality_loss_pct": "losses.ModuleQualityLoss",
    "lid_pct": "losses.LIDLoss", "loss_model.lid_pct": "losses.LIDLoss", "losses.lidloss": "losses.LIDLoss",
    "losses.lid_loss_pct": "losses.LIDLoss", "backtracking": "ground_layout.backtracking",
    "designtempmin": "design_temperature", "tempopermin": "design_temperature",
    "tempopermax": "design_temperature", "min_ambient_c": "design_temperature",
}
for _field in ("UFactor", "soiling", "iam", "ac_cabling", "unavailability", "PMismMPP", "LIDLoss", "ModuleQualityLoss"):
    _ALIASES[f"losses.{_field.casefold()}"] = f"losses.{_field}"


def field_key(value: str) -> str:
    value = value.strip()
    return _ALIASES.get(value.casefold(), value)


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def sequence(value) -> list | tuple:
    return value if isinstance(value, (list, tuple)) else ()


def label(value, default="") -> str:
    return value.strip() if isinstance(value, str) and value.strip() else default


def source(path, **values):
    return {"path": path, **{key: value for key, value in values.items() if value is not None}}


# Source documents and applicability are indexed by engineering field, not by prose severity.
_MATERIAL = {
    "weather": ("该项目逐时原始气象 CSV、配套 SIT/MET 与转换清单，含站点坐标、时区、时标、列单位、观测或模型来源及补点标记。",
                "仅适用于所绑定的站点、天气序列、时区和运行年度。"),
    "horizon": ("带坐标、方位约定和采样日期的实测地平线方位/高度角数据，或可定位的地形来源和提取参数。",
                 "远遮挡地平线与近场障碍模型分别核验。"),
    "module": ("准确型号和版本的厂家数据表、对应 PAN 原始文件，以及涉及参数的页码或原始测试记录。",
               "限同厂家、型号、规格和组件版本。"),
    "inverter": ("准确型号和版本的厂家手册及 OND 原始文件，含 MPPT 数、每路并联输入、直流电压与工作/短路电流额定值。",
                 "限该逆变器型号、温度条件、MPPT 配置和并联方式。"),
    "subarrays": ("同一修订的单线图、逐子阵串并联表、逆变器/MPPT 端口表和组件铭牌，标明模块/串/台数与图号。",
                  "须和本项目设备、子阵及端口拓扑一致。"),
    "layout": ("带坐标基准、方位约定、尺寸及测量日期的竣工排布图或测绘文件，含倾角、方位、行距、每面组件数和障碍物尺寸/高程。",
               "限所列屋面或场区及核验的行、面、障碍覆盖。"),
    "design_temperature": ("项目设计温度文件及当地设计气象统计，含最低环境温度、组件运行温度上/下限、站点和取值依据。",
                           "用于当前站点的温度包络与该组 PAN/OND 电压校核。"),
    "losses.UFactor": ("阵列背部净空、安装方式和通风记录，或同期组件背板温度、环境温度、辐照与风速原始时序，用于拟合热传递参数。",
                       "适用于同安装方式、通风条件及温度模型，需记录常数项与风速项。"),
    "losses.soiling": ("按月清洁/污染参考组件或传感器对比数据、清洗/降雨日志、采样期和缺测标记。",
                        "限当前站点、季节及清洗制度。"),
    "losses.dc_wiring": ("逐串正负极实测路径、线缆单/双程长度、材质、截面、温度/电阻依据及汇流/MPPT 接线图。",
                           "按本项目支路、汇流箱和电流/温度条件核验。"),
    "losses.ac_cabling": ("逐段交流接线图、单程长度、材质、截面、并联根数和逆变器/变压器端点记录。",
                            "区分低压、中压及并网计量边界。"),
    "losses.iam": ("同组件玻璃和技术版本的入射角—透射率原始曲线，附试验条件和来源页码。",
                    "适用于相同模组表面、光学条件和 IAM 模型。"),
    "losses.unavailability": ("带起止时间、时区、影响子阵或逆变器及事件类型的停机、工单或监控日志。",
                               "适用于所观察时段、事件覆盖和计量边界。"),
    "losses.PMismMPP": ("同批组件闪测分布、串成员清单及同工况逐串 I–V 或现场电流记录。", "区分组件失配、不同朝向及电气遮挡。"),
    "losses.LIDLoss": ("该型号组件的光致衰减或稳定化测试报告，附前后闪测记录、辐照剂量、温度及批次。", "适用于相同技术、批次和光照稳定化条件。"),
    "losses.ModuleQualityLoss": ("采购规格、交付批次组件闪测原表、额定功率与公差声明及标定记录。", "适用于同批次、同标定和功率容差条件。"),
    "equipment": ("逐设备铭牌、厂家型号和版本、原始数据表以及对应 PAN/OND 文件与可追溯来源。", "限当前工作区设备文件和项目现场型号。"),
    "losses": ("项目损耗依据原件，含设备、测量或模型版本、原始数值、单位、条件和适用区间。", "限该损耗项及对应模型条件。"),
    "bifacial": ("组件双面率试验、安装离地高度和现场地表反照率原始记录，附测点、月份和地表状态。",
                 "限同地表状态、温湿条件和双面布置。"),
    "expected_design_digest": ("签核的设计摘要、生成该摘要的原始请求与 PAN/OND、场区、气象等工件哈希。", "适用于本次已锁定的项目设计输入。"),
    "design_sources": ("核对当前修订的原始 PDF、表格、图纸或 PRJ/VCx，并提供原文件哈希、图页/单元格位置及用于采信的字段。",
                       "限引用的文档修订、分组与设备型号。"),
    "target_dc_kw": ("签核的安装容量批文或设计基准，附组件名牌功率、串表及直流容量边界。", "区分铭牌 kWp、交流 kW 与年发电量 kWh。"),
    "simulation": ("预检或运行清单、PVsystCLI 原始诊断、对应 PRJ/VCx、SIT/MET 和实际输出 CSV，附运行标识及版本。", "仅对应本次原生运行和输出口径。"),
    "comparisons": ("基线与试验的原生运行清单、CSV 和工件哈希，固定同年度、天气、设备、布局、求解版本与计量边界，列出唯一改动及两个值。",
                    "仅同条件配对差值。须在清单中确认单变量变更与同一 kWh 口径。"),
}


def material(field, refs=()):
    field = field.rsplit("/", 1)[-1] if field.startswith("design_sources.group[") else field
    lower = field.casefold()
    if field in _MATERIAL:
        need, boundary = _MATERIAL[field]
    elif lower.startswith(("capacity.min_", "capacity.max_", "electrical_design.temperatures", "auto_sizing.min_", "auto_sizing.max_operating")):
        need, boundary = _MATERIAL["design_temperature"]
    elif lower.startswith(("tilt", "azimuth", "ground_layout", "fixed_planes", "orientation", "obstacle", "geometry")):
        need, boundary = _MATERIAL["layout"]
    elif lower.startswith(("wiring", "subarray", "topology", "network", "string_connection", "modules_per_string", "module_count", "string_count", "inverter_count", "combiner")):
        need, boundary = _MATERIAL["subarrays"]
    elif lower in {"acquisition", "weather_prepare", "prepare"}:
        need, boundary = _MATERIAL["weather"]
    elif lower.startswith(("diagnostics.", "simulate", "preflight", "execution", "template_seed", "discovery")):
        need, boundary = _MATERIAL["simulation"]
    else:
        need, boundary = _MATERIAL.get(field.split(".", 1)[0], (
            f"提供 {field} 的原始记录，标明字段值、单位、适用对象、记录版本及可定位的页码或项目字段。",
            "限本项目、本字段及其引用的资料版本。",
        ))
    docs = list(dict.fromkeys(ref.get("document") for ref in refs if label(ref.get("document"))))
    if docs:
        need += " 核对已引用原件 " + "、".join(docs) + "。"
    return need, boundary


def reports(result):
    evidence = mapping(result.get("design_evidence"))
    snapshot = mapping(result.get("design_facts"))
    bound = mapping(evidence.get("source_report"))
    if snapshot and (not bound or "facts" in snapshot):
        return snapshot, "result.design_facts", evidence
    if bound:
        return bound, "result.design_evidence.source_report", evidence
    return snapshot, "result.design_facts", evidence


def _fact_ref(fact, path, assets):
    meta = mapping(fact.get("source"))
    source_id = meta.get("source_id")
    document = assets.get(source_id, {}) if isinstance(source_id, str) else {}
    return source(path, fact_id=fact.get("id"), source_id=source_id, kind=meta.get("kind") or document.get("kind"),
                  document=meta.get("path") or document.get("path"), document_sha256=meta.get("sha256") or document.get("sha256"),
                  locator=meta.get("locator") or document.get("locator"), page=meta.get("page"), line=meta.get("line"),
                  sheet=meta.get("sheet"), cell=meta.get("cell"), column=meta.get("column"), region=meta.get("region"),
                  transcription_sha256=meta.get("transcription_sha256"), scope=fact.get("scope"), depends_on=fact.get("depends_on"))


def _declared(spec):
    def leaves(node, parts):
        if isinstance(node, dict):
            for name, val in node.items():
                yield from leaves(val, (*parts, name))
        elif node is not None and node != "":
            path = ".".join(parts)
            yield field_key(path), {"value": node, "basis": "request_declared", "source": source("spec." + path)}

    for key in ("target_dc_kw", "expected_design_digest", "tilt", "azimuth", "subarrays", "fixed_planes", "capacity", "electrical_design", "losses", "monthly_albedo"):
        if key in spec:
            yield from leaves(spec[key], (key,))
    for key in ("module", "inverter", "weather"):
        node = mapping(spec.get(key))
        names = ("file_name",) if key != "weather" else ("mode", "site_name", "met_name", "csv_name", "weather_manifest_name")
        for name in names:
            if name in node:
                yield from leaves(node[name], (key, name))
    for parent, keys in (("wiring", ("modules_per_string", "module_count", "string_count", "inverter_count", "combiner_boxes")),
                         ("network", ("zones", "inverters")), ("loss_model", ("u_factor", "soiling_pct", "mismatch_pct", "module_quality_pct", "lid_pct", "string_routes", "ac_cabling", "iam"))):
        for key in keys:
            if key in mapping(spec.get(parent)):
                yield from leaves(spec[parent][key], (parent, key))


def inspect_sources(spec, facts, prefix, add, *, source_assets=()):
    rows = {}
    for i, item in enumerate(sequence(facts.get("facts"))):
        f = mapping(item)
        if isinstance(f.get("id"), str):
            rows[f["id"]] = (f, i)
    assets = {item["id"]: item for item in (*source_assets, *sequence(facts.get("sources")))
              if isinstance(item, dict) and isinstance(item.get("id"), str)}
    refs_by_field, locks = {}, {}
    for field, claim in _declared(spec):
        locks.setdefault(field, []).append(claim)
    for fact, index in rows.values():
        name = label(fact.get("field"))
        if name and fact.get("status") in {"unknown", "invalid"}:
            refs_by_field.setdefault(field_key(name), []).append(_fact_ref(fact, f"{prefix}.facts[{index}]", assets))
    resolution = {**{key: {"fact": value} for key, value in mapping(facts.get("resolved")).items()},
                  **mapping(facts.get("decisions"))}
    for original, rec in resolution.items():
        field = field_key(original)
        info = mapping(rec)
        identifier = label(info.get("fact"))
        fact, index = rows.get(identifier, ({}, None))
        grade = label(info.get("level"), label(fact.get("grade")))
        if fact:
            ref = _fact_ref(fact, f"{prefix}.facts[{index}]", assets)
            facts_for_field = refs_by_field.setdefault(field, [])
            facts_for_field.append(ref)
            visited = {identifier}
            pending = list(sequence(fact.get("depends_on")))
            while pending:
                dependency = pending.pop()
                if not isinstance(dependency, str) or dependency in visited or dependency not in rows:
                    continue
                visited.add(dependency)
                item, item_index = rows[dependency]
                facts_for_field.append(_fact_ref(item, f"{prefix}.facts[{item_index}]", assets))
                pending.extend(sequence(item.get("depends_on")))
            status = label(fact.get("status"))
            claim = {"value": fact.get("value"), "unit": fact.get("unit"), "basis": "selected_fact", "source": ref,
                     "source_grade": grade or None, "source_status": status or None}
            locks.setdefault(field, []).append(claim)
            if grade in {"C", "D", "E"} or status in {"assumption", "transcribed", "derived", "invalid", "unknown"}:
                level = "missing" if grade == "E" or status in {"invalid", "unknown"} else "assumption"
                add(field, level, "已采信字段仍需复核其派生、转录或假设依据。", ref, grade=grade or None)
        elif identifier:
            refs_by_field.setdefault(field, []).append(source(f"{prefix}.decisions.{original}", fact_id=identifier))
    for original, value in mapping(facts.get("applied")).items():
        field = field_key(original)
        locks.setdefault(field, []).append({"value": value, "basis": "source_applied", "source": source(f"{prefix}.applied.{original}")})
    for original, value in mapping(facts.get("topology")).items():
        if original in {"module_count", "modules_per_string", "string_count", "inverter_count", "combiner_boxes"}:
            field = field_key(original)
            locks.setdefault(field, []).append({"value": value, "basis": "resolved_topology", "source": source(f"{prefix}.topology.{original}")})
    configuration = mapping(spec.get("design_sources"))
    for original, source_id in sorted(mapping(configuration.get("select_sources")).items()):
        field = field_key(original)
        locks.setdefault(field, []).append({"value": source_id, "basis": "request_source_selection",
                                            "source": source(f"spec.design_sources.select_sources.{original}", source_id=source_id)})
    if network := mapping(facts.get("network_summary")):
        for name in ("module_count", "string_count", "inverter_count", "projection", "meter_coverage"):
            if name in network:
                locks.setdefault("network." + name, []).append({"value": network[name], "basis": "resolved_network",
                                                                  "source": source(f"{prefix}.network_summary.{name}")})
    for i, item in enumerate(sequence(facts.get("conflicts"))):
        conflict = mapping(item)
        if field := label(conflict.get("field")):
            field = field_key(field)
            for ref in sequence(conflict.get("facts")):
                if isinstance(ref, str) and ref in rows:
                    f, index = rows[ref]
                    refs_by_field.setdefault(field, []).append(_fact_ref(f, f"{prefix}.facts[{index}]", assets))
            add(field, "conflict" if conflict.get("selected") is not None else "blocker",
                label(conflict.get("message"), "来源给出了相互冲突的字段值。"),
                source(f"{prefix}.conflicts[{i}]", fact_ids=conflict.get("facts"), selected_fact=conflict.get("selected")))
    for source_id, doc in assets.items():
        path = f"design_sources.sources.{source_id}"
        refs_by_field.setdefault(path, []).append(source(prefix + ".sources", source_id=source_id, document=doc.get("path"),
                                                        document_sha256=doc.get("sha256"), locator=doc.get("locator"), kind=doc.get("kind")))
    return locks, refs_by_field


def _warning_field(message, fallback):
    prefix, sep, _ = message.partition(":")
    if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\[\]-]{0,100}", prefix):
        return field_key(prefix)
    lower = message.casefold()
    for names, field in ((('weather', 'meteo', '.met file', '气象'), 'weather'),
                         (('reconstruct', 'component model', '泛型组件'), 'equipment'),
                         (('design temperature', 'ambient temperature', '温度'), 'design_temperature'),
                         (('near shading', 'obstacle coverage', '遮挡'), 'layout')):
        if any(name in lower for name in names):
            return field
    return fallback


def inspect_messages(container, prefix, stage, add, *, blocks=False):
    for key, severity in (("issues", "blocker" if blocks else "conflict"), ("questions", "missing"),
                          ("missing_items", "missing"), ("warnings", "warning")):
        for i, raw in enumerate(sequence(container.get(key))):
            row = mapping(raw)
            msg = label(row.get("message"), label(row.get("reason"), label(raw)))
            if not msg:
                continue
            raw_field = label(row.get("field"))
            if key == "warnings" and not raw_field:
                raw_field = _warning_field(msg, stage)
                raw_prefix, separator, text = msg.partition(":")
                if separator and field_key(raw_prefix) == raw_field and text.strip():
                    msg = text.strip()
            field = field_key(raw_field or stage)
            kind = "blocker" if key == "questions" and row.get("priority") == "blocker" else severity
            add(field, kind, msg, source(f"{prefix}.{key}[{i}]", code=row.get("code")), action=label(row.get("action")))


def inspect_runtime(spec, result, facts, prefix, evidence, add):
    stage = label(result.get("stage"), "simulation")
    stopped = result.get("status") in {"blocked", "failed", "error", "needs_attention"}
    inspect_messages(result, "result", stage, add, blocks=stopped)
    inspect_messages(facts, prefix, "design_sources", add, blocks=True)
    for key in ("simulation", "project_preparation", "weather_plan", "prepare", "discovery", "envelope"):
        data = mapping(mapping(result.get("preview")).get(key))
        if data:
            inspect_messages(data, f"result.preview.{key}", "weather" if key == "weather_plan" else key, add,
                             blocks=stopped and data.get("status") in {"blocked", "failed", "error"})
    if stopped:
        add(stage, "blocker", "当前运行停在该阶段，需核对停止原因和原始诊断。",
            source("result.status", stage=stage, status=result.get("status")), fallback=True)
    for i, item in enumerate(sequence(mapping(result.get("diagnostics")).get("top_findings"))):
        diagnostic = mapping(item)
        if message := label(diagnostic.get("message")):
            field = "diagnostics." + label(diagnostic.get("code"), label(diagnostic.get("metric"), "simulation"))
            add(field, "warning", message, source(f"result.diagnostics.top_findings[{i}]", severity=diagnostic.get("severity"),
                                                  metric=diagnostic.get("metric"), unit=diagnostic.get("unit")),
                action=" ".join(s for s in sequence(diagnostic.get("recommended_actions")) if isinstance(s, str)))

    loss = mapping(facts.get("loss_decisions")) or mapping(evidence.get("loss_decisions"))
    loss_path = prefix + ".loss_decisions" if facts.get("loss_decisions") else "result.design_evidence.loss_decisions"
    for i, name in enumerate(sequence(loss.get("missing_evidence"))):
        if label(name):
            field = field_key(name if "." in name else "losses." + name)
            add(field, "missing", "损耗模型记录了该参数的原始依据缺项。", source(f"{loss_path}.missing_evidence[{i}]", reference=loss.get("basis")))
    for key, row in mapping(loss.get("parameters")).items():
        if mapping(row).get("basis") == "mounting_estimate":
            add(field_key(f"losses.{key}"), "assumption", "热参数来自安装方式估算，现场适用性待确认。",
                source(f"{loss_path}.parameters.{key}", reference=loss.get("basis")))
    for i, item in enumerate(sequence(loss.get("assumptions"))):
        if label(item):
            low = item.casefold()
            subject = "losses.UFactor" if 'mounting and ventilation' in low else "losses.dc_wiring" if "current in each string" in low else "losses.ac_cabling" if "ac cable" in low else "losses"
            add(subject, "assumption", item, source(f"{loss_path}.assumptions[{i}]", reference=loss.get("basis")))
    for kind, raw in sorted(mapping(evidence.get("components")).items()):
        model = mapping(raw)
        role = field_key(kind)
        base = f"result.design_evidence.components.{kind}"
        ref_info = {"document": model.get("name"), "document_sha256": model.get("sha256"), "kind": model.get("artifact_origin"), "library": model.get("library")}
        if model.get("artifact_origin") in {"synthesis", "template_reconstruction"}:
            add(role, "assumption", "设备模型由合成或模板重构，需复核具体型号的原始依据。", source(base, **ref_info))
        elif model and model.get("classification") == "unverified":
            add(role, "missing", "设备文件的技术参数来源尚未核实。", source(base, **ref_info))
        defaulted = {item for item in sequence(model.get("defaulted_fields")) if isinstance(item, str)}
        for name, data in mapping(model.get("fields")).items():
            state = mapping(data)
            path = f"{base}.fields.{name}"
            field = f"{role}.{name}"
            if state.get("status") not in (None, "declared") or state.get("source") == "unverified":
                add(field, "missing", f"设备字段 {name} 的有效值或原始依据待核。", source(path, **ref_info, field_status=state.get("status"), field_source=state.get("source")))
            if state.get("source") == "defaulted":
                defaulted.add(name)
        for name in sorted(defaulted):
            add(f"{role}.{name}", "assumption", f"设备字段 {name} 使用了默认值。", source(base + ".defaulted_fields", **ref_info))
    origins = mapping(evidence.get("temperature_sources"))
    for key, origin in sorted(origins.items()):
        if origin == "sizing_default":
            add("design_temperature", "assumption", f"{key} 来自自动选型默认值。",
                source(f"result.design_evidence.temperature_sources.{key}", basis=origin))
    if origins and not evidence.get("temperature_basis"):
        add("design_temperature", "missing", "所用设计温度缺少站点取值依据。", source("result.design_evidence.temperature_basis"))
    weather = mapping(evidence.get("weather"))
    compare = mapping(result.get("weather_comparison"))
    weather_mode = label(weather.get("mode"), label(mapping(spec.get("weather")).get("mode")))
    if weather.get("manifest_verified") is False or (weather_mode == "existing" and weather.get("source") == "unverified" and not weather.get("manifest_verified")):
        add("weather", "missing", "绑定的天气输入缺少已核验的原始序列或转换清单。",
            source("result.design_evidence.weather", kind=weather.get("source"), document=weather.get("met_name")))
    if weather_mode in {"open_meteo", "nasa_power", "pvgis_tmy", "synthetic_from_site"}:
        add("weather", "assumption", "所用天气依据为模型、典型年或合成资料，现场实测适用性待核。",
            source("result.design_evidence.weather" if weather else "spec.weather.mode", kind=weather.get("source") or weather_mode))
    if compare.get("needs_review") is True:
        add("weather", "warning", "原生天气对照标记为待复核。", source("result.weather_comparison", status=compare.get("simulation_readback_status")))
    geometry = mapping(evidence.get("modeled_geometry"))
    declared = mapping(evidence.get("declared")) or mapping(spec.get("input_provenance"))
    if geometry.get("site_geometry_verified") is False or declared.get("geometry_basis") in {"equivalent", "unknown"}:
        add("layout", "missing", "场区物理几何缺少已验证的竣工或测绘依据。",
            source("result.design_evidence.modeled_geometry" if geometry else "spec.input_provenance.geometry_basis", basis=declared.get("geometry_basis")))
    for i, item in enumerate(sequence(geometry.get("unmodeled"))):
        if label(item):
            add("layout", "missing", item, source(f"result.design_evidence.modeled_geometry.unmodeled[{i}]"))
    for key in ("row_count_delta_vs_site", "plane_count_delta_vs_site"):
        if geometry.get(key) not in (None, 0):
            add("layout", "conflict", "模型行数或朝向面数与站点声明不同。", source(f"result.design_evidence.modeled_geometry.{key}", reported_delta=geometry[key]))
    disclosures = mapping(result.get("loss_baseline_disclosure"))
    disclosure_path = "result.loss_baseline_disclosure"
    if not disclosures:
        disclosures = mapping(mapping(mapping(result.get("preview")).get("simulation")).get("loss_baseline_disclosure"))
        disclosure_path = "result.preview.simulation.loss_baseline_disclosure"
    for key, name in (("unavailability", "unavailability"), ("soiling", "soiling"), ("dc_wiring", "dc_wiring"),
                      ("thermal", "UFactor"), ("ac_cabling", "ac_cabling")):
        value = mapping(disclosures.get(key))
        path = f"{disclosure_path}.{key}"
        if key == "unavailability" and evidence.get(key) and not value:
            value, path = mapping(evidence.get(key)), "result.design_evidence.unavailability"
        basis = label(value.get("source"))
        if basis in {"synthesized", "template", "inherited", "unknown"} and name not in mapping(loss.get("parameters")):
            add(f"losses.{name}", "missing" if basis == "unknown" else "assumption",
                "原生损耗基准记录了来源状态，需核实现场适用性。", source(path, basis=basis, mode=value.get("mode")))
        if key == "unavailability" and (value.get("mode") == "random" or value.get("event_coverage_verified") is False):
            add("losses.unavailability", "missing", "现场停机及故障事件的覆盖范围待核实。", source(path, basis=basis, mode=value.get("mode")))
    checks = mapping(evidence.get("electrical_checks"))
    for i, note in enumerate(sequence(checks.get("assumptions"))):
        if label(note):
            add("electrical_design", "assumption", note, source(f"result.design_evidence.electrical_checks.assumptions[{i}]"))
    effects = mapping(mapping(result.get("physical_effects")).get("effects"))
    for name, raw in sorted(effects.items()):
        effect = mapping(raw)
        if effect.get("status") == "suspect" or (effect.get("status") == "unobservable" and effect.get("configured") is True):
            add(f"simulation.effects.{name}", "warning", "原生运行的物理效应诊断需要核对可用列及运行工况。",
                source(f"result.physical_effects.effects.{name}", status=effect.get("status"),
                       reason=effect.get("reason"), missing_columns=effect.get("missing_columns")))

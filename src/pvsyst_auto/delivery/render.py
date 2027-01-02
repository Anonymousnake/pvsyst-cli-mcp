"""Markdown engineering brief and horizontal CSV tables."""

import csv
from html import escape
from io import StringIO

from ..domain import require
from .views import ROUTING_SITE_CHECK, display_text


_SUMMARY = {
    "study_id": "研究", "candidate_id": "方案编号", "name": "方案名", "status": "工程状态",
    "dc_kwp": "直流装机 (kWp)", "ac_kw": "交流装机 (kW)", "grid_kwh": "年发电量 (kWh)",
    "useful_yield_kwh": "有效发电量 (kWh)", "specific_yield": "等效小时 (h)", "pr": "PR",
    "currency": "币种", "capex": "投资额",
    "annual_opex": "年运维费", "year1_revenue": "首年收益", "year1_net_cashflow": "首年净现金流",
    "npv": "NPV", "irr_pct": "IRR (%)", "lcoe": "LCOE",
    "simple_payback_years": "简单回收期 (年)",
    "amount_minor": "首年收益 (最小货币单位)", "incremental_npv_minor": "增量 NPV (最小货币单位)",
}
_KINDS = {"document_fact": "资料事实", "user_assumption": "工程假设", "system_default": "系统默认"}
_LOSSES = {"clipping_kwh": "逆变器削峰", "current_limit_kwh": "逆变器限流",
           "inverter_loss_kwh": "逆变器总损耗", "curtailment_kwh": "电网限发",
           "shading_irradiance_kwh_m2": "遮挡辐照损失", "electrical_shading_kwh": "电气遮挡损失",
           "soiling_loss_kwh_m2": "污渍辐照损失", "bifacial_rear_kwh_m2": "背面辐照",
           "ac_ohmic_loss_kwh": "AC 线损", "mv_transformer_loss_kwh": "MV 变压器损耗",
           "hv_transformer_loss_kwh": "HV 变压器损耗", "mv_ohmic_loss_kwh": "MV 电缆损耗",
           "hv_ohmic_loss_kwh": "HV 电缆损耗"}
_LOSS_UNITS = {
    "shading_irradiance_kwh_m2": "kWh/m²",
    "soiling_loss_kwh_m2": "kWh/m²",
    "bifacial_rear_kwh_m2": "kWh/m²",
}
_STORAGE = {
    "name": "方案", "load_kwh": "负荷", "grid_import_kwh": "电网购电", "direct_solar_kwh": "光伏直供",
    "battery_charge_kwh": "电池充电", "battery_discharge_kwh": "电池放电", "charger_loss_kwh": "充电器损耗",
    "battery_inverter_loss_kwh": "电池逆变器损耗", "self_consumption_ratio": "自用率", "autarky_ratio": "自给率",
    "unmet_load_kwh": "缺供电量", "unmet_load_ratio": "缺供比例",
}
_DISPATCH = {
    "name": "方案", "coupling": "耦合", "strategy": "策略", "energy_kwh": "容量 (kWh)", "power_kw": "功率 (kW)",
    "charged_kwh": "充电 (kWh)", "discharged_kwh": "放电 (kWh)", "clipping_recovered_kwh": "回收削峰电量 (kWh)",
    "equivalent_full_cycles": "等效满循环次数", "currency": "币种", "year1_revenue": "光储首年收益",
    "incremental_npv": "增量 NPV",
}
_SITING = {"roof_room": "屋顶机房", "roof_distributed": "屋顶分散布置", "downstairs_room": "楼下机房"}
_METALS = {"copper": "铜", "aluminium": "铝"}
_STRINGS = {
    "string_id": "串号", "zone": "分区", "module_count": "块数", "inverter_id": "逆变器", "mppt": "MPPT",
    "start_m": "起点 (m)", "end_m": "终点 (m)", "one_way_m": "单程长 m", "loop_m": "回路长 m",
    "cable_spec": "线缆规格", "voltage_drop_pct": "压降 %",
}
_SEGMENTS = {
    "kind": "回路类型", "material": "材质", "section_mm2": "截面 mm²", "one_way_m": "单程长度 m",
    "conductor_count": "正负极根数/交流芯数", "parallel_runs": "并联根数", "shared_tray_m": "共用桥架净长 m",
    "purchase_allowance_pct": "采购余量 %", "purchase_m": "采购米数 m", "cost_usd": "估算造价 USD",
}
_FAILED_COLUMNS = {"name": "候选方案", "status": "状态", "stage": "阶段", "message": "失败原因"}
_PROVISIONAL_COLUMNS = {"rank": "暂排", "name": "方案", "value": "指标值"}
_CASH = ("revenue", "opex", "net_cashflow", "discounted_cashflow")


def _markdown(value):
    if value is None:
        return "—"
    if type(value) is float:
        value = f"{value:,.3f}".rstrip("0").rstrip(".")
    text = escape(" ".join(display_text(value).splitlines()), quote=False)
    for symbol in ("\\", "|", "\x60", "*", "[", "]", "~"):
        text = text.replace(symbol, "\\" + symbol)
    return text or "—"


def _table(lines, headers, rows):
    def line(row):
        return "| " + " | ".join(map(_markdown, row)) + " |"

    lines.extend((line(headers), "|---" * len(headers) + "|"))
    lines.extend(line(row) for row in rows)
    lines.append("")


def _series(rows, field, columns):
    """Pivot run series so the first column is the month or year."""
    multi = len(rows) > 1
    keys = ["month" if field == "monthly_kwh" else "year"]
    data = {}
    for row in rows:
        prefix = f"{row['candidate_id']}." if multi else ""
        keys.extend(prefix + column for column in columns)
        values = row.get(field) or ()
        if field == "monthly_kwh":
            require(len(values) in (0, 12), "expected twelve monthly energy values")
            values = [dict(month=i, grid_kwh=value) for i, value in enumerate(values, 1)]
        for item in values:
            point = data.setdefault(item[keys[0]], {})
            for column in columns:
                point[prefix + column] = item.get(column)
    return keys, [[key, *(data[key].get(column) for column in keys[1:])] for key in sorted(data)]


def _summary(views, *, brief):
    rows = list(views["runs"])
    failed = views.get("comparison", {}).get("failed_details") or ()
    columns = _SUMMARY.copy()
    if any(row.get("useful_yield_kwh") is not None and row["useful_yield_kwh"] != row["grid_kwh"] for row in rows):
        columns["grid_kwh"] = "净上网电量 (kWh)"
    else:
        del columns["useful_yield_kwh"]
    all_rows = list(rows)
    for item in failed:
        label = f"失败（{item.get('message') or item.get('status')}）" if not brief else "失败"
        all_rows.append(dict(candidate_id=item.get("name"), name=item.get("name"), status=label))
    if brief:
        required = ("study_id", "name", "dc_kwp", "ac_kw", "grid_kwh", "specific_yield", "pr")
        columns = {key: label for key, label in columns.items() if key in required
                   or key != "candidate_id" and any(row.get(key) is not None for row in all_rows)}
    values = []
    for row in all_rows:
        data = {**row, "study_id": views["study_id"]}
        if brief and row.get("pr") is not None:
            data["pr"] = f"{row['pr']:.2%}"
        values.append([data.get(key) for key in columns])
    return columns, values


def _finding(finding):
    if not isinstance(finding, dict):
        return str(finding)
    label = finding.get("code") or finding.get("message")
    detail = " ".join(str(finding[key]) for key in ("value", "unit") if key in finding)
    return f"{label} {detail}".strip()


def _diagnostics(lines, views):
    lines.extend(("## 工程警告与诊断", ""))
    messages = list(views["warnings"])
    for row in views["runs"]:
        for finding in row["findings"] or ():
            messages.append(f"{row['name']} · {_finding(finding)}")
    lines.extend(f"- {_markdown(message)}" for message in messages or ["暂无工程警告"])
    lines.append("")
    if any(row[key] is not None for row in views["runs"] for key in _LOSSES):
        _table(lines, ["方案", *(label + " (" + _LOSS_UNITS.get(key, "kWh") + ")"
                                  for key, label in _LOSSES.items())],
               ([row["name"], *(row[key] for key in _LOSSES)] for row in views["runs"]))


def _storage_table(lines, columns, rows):
    keys = [key for key in columns if any(row.get(key) is not None for row in rows)]
    values = []
    for row in rows:
        item = dict(row)
        for ratio in ("self_consumption_ratio", "autarky_ratio", "unmet_load_ratio"):
            if item.get(ratio) is not None:
                item[ratio] = f"{item[ratio]:.2%}"
        values.append([item.get(key) for key in keys])
    _table(lines, [columns[key] for key in keys], values)


def _dispatch_row(name, bess):
    strategy = {"self_consumption": "自发自用", "tou_peak_shaving": "分时削峰"}.get(bess.get("strategy"))
    metrics = {**bess.get("energy_accounting", {}), **(bess.get("economics") or {})}
    return dict(metrics, name=name, coupling=str(bess.get("coupling", "")).upper(), strategy=strategy,
                energy_kwh=bess.get("energy_kwh"), power_kw=bess.get("power_kw"))


def _screening(lines, name, candidates):
    lines.extend((f"### {_markdown(name)} · 储能初筛 {len(candidates)} 个方案", "",
                  "储能初筛参考（非 PVsyst 原生校验推荐）", ""))
    if not candidates:
        return
    rows = [_dispatch_row(name, case) for case in candidates]
    keys = ["energy_kwh", "power_kw", "strategy", "charged_kwh", "discharged_kwh"]
    if any(row.get("incremental_npv") is not None for row in rows):
        keys.append("incremental_npv")
    _table(lines, [_DISPATCH[key] for key in keys], ([row.get(key) for key in keys] for row in rows))


def _storage(lines, rows):
    native = [row for row in rows if row.get("battery_charge_kwh") is not None
              or row.get("battery_discharge_kwh") is not None or row.get("unmet_load_kwh") is not None]
    dispatch = [(row["name"], row["bess"]) for row in rows if "bess" in row]
    if not native and not dispatch:
        return
    lines.extend(("## 储能与光储平衡", ""))
    if native:
        lines.extend(("PVsyst 原生储能读数（电量单位为 kWh）", ""))
        _storage_table(lines, _STORAGE, native)
    singles = [_dispatch_row(name, bess) for name, bess in dispatch if bess.get("mode") != "sweep"]
    if singles:
        lines.extend(("基于光伏时序的储能调度估算", ""))
        _storage_table(lines, _DISPATCH, singles)
    for name, bess in dispatch:
        if bess.get("mode") == "sweep":
            _screening(lines, name, bess.get("candidates") or ())


def _equipment(bom, kind, count):
    models = "、".join(f"{item['model']} × {item['count']}" for item in bom.get(kind, ()))
    return f"{bom[count]}（{models}）" if models else bom.get(count)


def _bom(lines, rows):
    summaries = [(row["name"], row["bom"]) for row in rows if "bom" in row]
    if not summaries:
        return
    lines.extend(("## 电气设备与线缆清单 (BOM)", "",
                  "线缆按单程曼哈顿路径计量，未计预留长度及导体倍数。回路未全部布线时，相应总长留空。", ""))
    _table(lines, ["方案", "组件 (块)", "逆变器 (台)", "组串 (串)", "直流线缆 (m)", "交流线缆 (m)",
                   "未布线 DC 回路", "未布线 AC 回路"],
           ([name, _equipment(bom, "modules_by_model", "module_count"),
             _equipment(bom, "inverters_by_model", "inverter_count"), bom.get("string_count"),
             bom.get("dc_cable_m"), bom.get("ac_cable_m"),
             len(bom.get("missing_string_ids", ())) + len(bom.get("missing_home_run_ids", ())),
             len(bom.get("missing_ac_inverter_ids", ()))] for name, bom in summaries))


def _routing_table(lines, title, columns, rows):
    lines.extend((title, ""))
    if rows:
        _table(lines, columns.values(), ([row.get(key) for key in columns] for row in rows))
    else:
        lines.extend(("未提供明细。", ""))


def _routing_ranking(lines, comparison):
    years = comparison.get("study_years", 25)
    incomplete = comparison.get("comparison_complete") is False
    columns = {
        "name": "方案", "siting_mode": "布置方式", "useful_yield_kwh": "PVsyst 净有效发电量 kWh",
        "equipment_usd": "设备 CAPEX USD", "cable_usd": "线缆 CAPEX USD", "tray_usd": "桥架 CAPEX USD",
        "labor_usd": "施工 CAPEX USD", "capex_usd": "CAPEX 合计 USD", "pv_opex_usd": f"{years}年运维折现 USD",
        "total_lifecycle_cost_usd": "全生命周期总成本 USD", "pv_energy_value_usd": "发电价值折现 USD",
        "lifecycle_net_value_usd": "净现值 USD", "rank": "暂排" if incomplete else "排名",
    }
    rows = []
    for rank, candidate in enumerate(comparison["candidates"], 1):
        mode = candidate.get("siting_mode")
        rows.append(dict(candidate, siting_mode=_SITING.get(mode, mode), rank=candidate.get("rank", rank)))
    title = ("## 三维布点与全生命周期（USD）暂排（比选未完成，仅供参考）" if incomplete
             else "## 三维布点与全生命周期（USD）对比排序")
    _routing_table(lines, title, columns, rows)
    note = ("注：存在未完成或失败候选，本表仅为已完成候选的暂排结果，不构成最终推荐；"
            "交直流线损已由 PVsyst 原生仿真直接计入净有效发电量。" if incomplete else
            "注：交直流线损已由 PVsyst 原生仿真直接计入净有效发电量，经济评估不重复扣减线损电量。")
    lines.extend((note, ""))


def _routing_point(point):
    if isinstance(point, (list, tuple)) and len(point) == 3 and all(type(v) in (int, float) for v in point):
        return f"({point[0]:.2f}, {point[1]:.2f}, {point[2]:.2f})"
    return point


def _string_row(item):
    zone = item.get("zone") if item.get("zone") is not None else item.get("plane_id")
    return dict(item, zone=zone, start_m=_routing_point(item.get("start_m")), end_m=_routing_point(item.get("end_m")))


def _tray_summary(lines, routing):
    tray = routing.get("shared_tray") or {}
    length = tray.get("shared_tray_m")
    if length is None:
        length = routing.get("shared_tray_m")
    parts = []
    if length is not None:
        parts.append(f"共用桥架净长合计　{_markdown(length)} m")
    if (riser := tray.get("vertical_riser_m")) is not None:
        parts.append(f"竖井长度 {_markdown(riser)} m")
    if (ratio := tray.get("tray_sharing_ratio")) is not None:
        parts.append(f"桥架共用率 {ratio:.2%}")
    if (circuits := tray.get("max_circuits_in_tray")) is not None:
        parts.append(f"桥架内最大回路数 {_markdown(circuits)}")
    if parts:
        lines.extend(("，".join(parts), ""))


def _lead_line(lead):
    parts = [f"实际可用 {lead['usable_m']:g} m"]
    if lead.get("nominal_total_m") is not None:
        if lead.get("nominal_pos_m") is not None:
            nominal = f"+{lead['nominal_pos_m']:g} m / -{lead['nominal_neg_m']:g} m（合计 {lead['nominal_total_m']:g} m）"
        else:
            nominal = f"{lead['nominal_total_m']:g} m"
        if lead.get("customizable"):
            nominal += "，可定制"
        parts.insert(0, f"标称 {nominal}")
    else:
        parts.append("标称未知")
    meta = [f"来源：{lead['source']}", lead["basis"]]
    if lead.get("model"):
        meta.append(f"型号 {lead['model']}")
    return f"{'，'.join(parts)}（{'；'.join(meta)}）"


def _routing(lines, views):
    comparison = views.get("routing_comparison") or {}
    if comparison.get("candidates"):
        _routing_ranking(lines, comparison)
    routed = (row for row in views["runs"] if "routing" in row)
    for index, row in enumerate(routed):
        routing = row["routing"]
        lines.extend((f"## 三维布点与走线 · {_markdown(row['name'])}", ""))
        strings = [_string_row(item) for item in routing.get("string_schedule", ())]
        _routing_table(lines, "### 逐串 MPPT 接线表", _STRINGS, strings)
        segments = []
        for segment in routing.get("cable_segments", ()):
            material = segment.get("material")
            segments.append(dict(segment, material=_METALS.get(material, material)))
        _routing_table(lines, "### 分段线缆规格与共用桥架工程量", _SEGMENTS, segments)
        _tray_summary(lines, routing)
        lines.extend(("### 路由搜索范围与待核实边界", ""))
        scope = routing.get("search_scope")
        if isinstance(scope, dict):
            scope = scope.get("summary") or "，".join(f"{key} {value}" for key, value in scope.items())
        lines.append(f"- 搜索范围　{_markdown(scope)}")
        if isinstance(routing.get("module_lead"), dict):
            lines.append(f"- 组件引线口径　{_markdown(_lead_line(routing['module_lead']))}")
        checks = dict.fromkeys((ROUTING_SITE_CHECK, *routing.get("unverified_items", ())))
        if index:
            del checks[ROUTING_SITE_CHECK]
        lines.extend(f"- {_markdown(item)}" for item in checks)
        lines.append("")


def _incomplete_comparison(lines, comparison):
    succeeded = comparison.get("succeeded_count", 0)
    total = comparison.get("total_candidates", succeeded)
    failed_count = comparison.get("failed_count", 0)
    lines.extend((
        f"- 比选状态　比选未完成（成功 {succeeded} / 总计 {total}，失败 {failed_count}）",
        f"- 比较指标　{_markdown(comparison.get('objective'))}",
        "- 最终结论　不输出最终推荐（须全部候选完成后方可给出推荐）",
    ))
    if names := comparison.get("failed_candidates"):
        lines.append(f"- 失败候选　{_markdown('、'.join(map(str, names)))}")
    if basis := comparison.get("recommendation_basis"):
        lines.append(f"- 说明依据　{_markdown(basis)}")
    lines.append("")
    if details := comparison.get("failed_details"):
        lines.extend(("### 失败候选与原因", ""))
        _table(lines, _FAILED_COLUMNS.values(),
               ([item.get(key) for key in _FAILED_COLUMNS] for item in details))
    if provisional := comparison.get("provisional_ranking"):
        lines.extend(("### 已完成候选暂排（仅供参考，非最终推荐）", ""))
        _table(lines, _PROVISIONAL_COLUMNS.values(),
               ([item.get("rank", i), item.get("name"), item.get("value")]
                for i, item in enumerate(provisional, 1)))


def _highlight_lines(lines, highlights):
    if economic := highlights.get("best_economic"):
        unit = economic.get("unit") or ""
        text = f"{economic['name']}（{_markdown(economic['value'])} {unit}）".strip()
        lines.append(f"- 经济性最佳　{text}")
    if energy := highlights.get("best_energy"):
        lines.append(f"- 发电量最高　{energy['name']}（{_markdown(energy['value'])} kWh）")


def _comparison(lines, views, columns):
    comparison = dict(views["comparison"])
    rows = views["runs"]
    incomplete = comparison.get("comparison_complete") is False
    if len(rows) < 2 and not incomplete:
        return
    lines.extend(("## 多方案横向对比", ""))
    if incomplete:
        _incomplete_comparison(lines, comparison)
        return
    if comparison.get("tied"):
        comparison["candidate_ids"] = comparison["tied"]
        comparison.pop("selected_id", None)
    labels = {"objective": "比较指标", "reference": "参考方案", "selected_id": "推荐方案", "margin": "领先幅度",
              "candidate_ids": "容差内并列", "tie_break_rule": "并列规则", "recommendation_basis": "推荐依据",
              "missing": "待验证方案", "required_evidence": "缺少依据"}
    for key, label in labels.items():
        value = comparison.get(key)
        if value is not None:
            if isinstance(value, (list, tuple)):
                value = "、".join(value)
            lines.append(f"- {label}　{_markdown(value)}")
    if isinstance(comparison.get("highlights"), dict):
        _highlight_lines(lines, comparison["highlights"])
    lines.append("")
    fields = ("grid_kwh", "useful_yield_kwh", "specific_yield", "year1_revenue", "npv", "simple_payback_years",
              "amount_minor", "incremental_npv_minor")
    metrics = [[columns[key], *(row.get(key) for row in rows)] for key in fields
               if key in columns and any(row.get(key) is not None for row in rows)]
    if (rc := views.get("routing_comparison")) and rc.get("candidates"):
        by_name = {c["name"]: c["lifecycle_net_value_usd"] for c in rc["candidates"]}
        metrics.append([f"{rc.get('study_years', 25)}年全生命周期净现值 (USD)",
                        *(by_name.get(row["name"]) for row in rows)])
    if comparison.get("objective") == "incremental_npv" and comparison.get("ranking"):
        values = {item["run_id"]: item["value"] for item in comparison["ranking"]}
        metrics.append(["增量 NPV", *(values.get(row["candidate_id"]) for row in rows)])
    _table(lines, ["指标", *(row["name"] for row in rows)], metrics)


def render_report(views: dict[str, object]) -> str:
    lines = [f"# 光伏工程报告 · {_markdown(views['study_id'])}", ""]
    comp = views.get("comparison") or {}
    if comp.get("comparison_complete") is False:
        failed = "、".join(map(str, comp.get("failed_candidates") or ()))
        lines.extend((
            f"> **比选未完成**：当前研究成功 {comp.get('succeeded_count', 0)}/{comp.get('total_candidates', 0)}，"
            f"失败候选：{_markdown(failed)}，本报告不输出最终推荐方案。",
            "",
        ))
    elif comp.get("pricing_consistent") is False:
        lines.extend(("> **电价口径未对齐**：各候选电价或币种不一致，本报告暂不输出最终推荐方案。", ""))
    lines.extend(("## 工程 KPI 汇总", ""))
    columns, summary = _summary(views, brief=True)
    _table(lines, columns.values(), summary)
    lines.extend(("## 输入依据分层台账", "", "资料事实取自列明的文件，工程假设由使用者提供，系统默认由计算程序补入。", ""))
    lines.extend(("### 待核实清单", ""))
    lines.extend(f"- {_markdown(item)}" for item in views["unverified_items"] or ["暂无待核实项"])
    lines.extend(("", "### 参数与来源", ""))
    input_columns = {"parameter": "参数", "value": "采用值", "kind": "来源类别", "source": "具体依据/说明"}
    inputs = []
    for item in views["provenance"]:
        note = " · ".join(str(value) for value in (item["source"], item.get("note")) if value)
        inputs.append((item["parameter"], item["value"], _KINDS[item["kind"]], note))
    _table(lines, input_columns.values(), inputs)
    if not inputs:
        lines.extend(("未提供分层输入依据。", ""))
    _diagnostics(lines, views)
    _storage(lines, views["runs"])
    _bom(lines, views["runs"])
    if views.get("routing_comparison") or any("routing" in row for row in views["runs"]):
        _routing(lines, views)
    _, months = _series(views["runs"], "monthly_kwh", ("grid_kwh",))
    if months:
        title = "月度净上网电量" if "useful_yield_kwh" in columns else "月度发电量"
        lines.extend((f"## {title}", ""))
        _table(lines, ["月份", *(row["name"] + " (kWh)" for row in views["runs"])], months)
    _comparison(lines, views, columns)
    return "\n".join(lines)


def _cell(value):
    if not isinstance(value, str):
        return value
    text = display_text(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def render_csv(views: dict[str, object], *, table: str = "summary") -> bytes:
    require(table in ("summary", "monthly", "cashflow"), "unknown CSV table")
    if table == "summary":
        keys, rows = _summary(views, brief=False)
    elif table == "monthly":
        keys, rows = _series(views["runs"], "monthly_kwh", ("grid_kwh",))
    else:
        keys, rows = _series(views["runs"], "cashflows", _CASH)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(map(_cell, keys))
    writer.writerows(map(_cell, row) for row in rows)
    return output.getvalue().encode("utf-8")

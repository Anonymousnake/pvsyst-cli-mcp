"""Delivery export helpers for completed engineering runs."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import html
import json
from pathlib import Path
import zipfile

from pvsyst_auto.project.paths import project_name, safe_filename, variant_id, workspace_file
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._change_evidence import baseline_files, change_evidence, difference_table
from ._owner_settlement import contractual_manifest, replay_settlement, settlement_export


def _cell(value):
    if value is None: return "未记录"
    text = json.dumps(value, ensure_ascii=False, allow_nan=False) if isinstance(value, (dict, list)) else str(value)
    return html.escape(text, quote=False).replace("|", "\\|").replace("\r", "").replace("\n", " / ")
def _table(headers, rows):
    return "\n".join(["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
                     + ["| " + " | ".join(_cell(value) for value in row) + " |" for row in rows])
def _json_block(value):
    return "```json\n" + json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n```"
def _house_evidence(task):
    imported = task.get("native_import") or {}
    verification, reload = imported.get("verification") or {}, imported.get("native_reload") or {}
    evidence = {
        "regions": (task.get("geometry") or {}).get("tables"), "native_geometry_verified": imported.get("native_geometry_verified"),
        "house_mapping": verification.get("house_mapping"), "pv_mapping": verification.get("pv_mapping"),
        "native_reload_verified": imported.get("native_reload_verified"), "native_reload": reload if reload else None,
    }
    if imported.get("method") == "native":
        evidence.update(import_method="native", stored_geometry_verified=imported.get("stored_geometry_verified"),
                        stored_module_layout_verified=imported.get("stored_module_layout_verified"),
                        native_consumption_verified=task.get("native_consumption_verified"))
    return evidence

def _revision_context(task):
    return {key: task[key] for key in ("ground_geometry_check", "roof_section_check", "roof_section", "inverter_limit", "inverter_output_check",
                                        "owner_settlement_check", "native_inverter_envelope",
                                        "wind_thermal_check", "recommendation_withheld", "quotation_withheld", "construction_withheld") if key in task}


def _geometry_summary(task):
    check = task.get("roof_section_check") or task.get("ground_geometry_check")
    if not check:
        return []
    status = check["status"]
    decision = {"compliant": "仅核实所列截面的限高和净距，不代表施工批准。",
                "verified": "仅核实地面棚架的排距和投影，不代表施工批准。",
                "sensitivity_only": "仅限获准的隔离灵敏度分析，不可施工、选型或报价。"}.get(
                    status, "未核实符合要求，不可据此施工、选型或报价。")
    heading = "地面棚架几何复核" if "ground_geometry_check" in task else "屋面截面复核"
    fields = ("orientation_id", "azimuth_deg", "source_tilt_deg", "native_tilt_deg", "high_edge_m", "max_high_edge_m",
              "pitch_m", "projection_m", "clearance_m", "min_clearance_m", "source", "status")
    return ["", "## " + heading, "", _cell(task["working_project"] + "/" + task["working_variant"]),
            "", f"**{_cell(status)}：{decision}**", "",
            _table(("坡面编号", "方位角 (°)", "原倾角 (°)", "保存倾角 (°)", "高边 (m)", "限高 (m)", "排距 (m)",
                    "水平投影 (m)", "净距 (m)", "最小净距 (m)", "依据", "状态"),
                   [[plane.get(field) for field in fields] for plane in check.get("planes", [check])]),
            *("- " + _cell(issue) for issue in check["issues"])]


def _summary(task, handoff, manifest_name, comparison=None, delivery_review_required=False, house_runs=(), roof_runs=()):
    metrics = task.get("metrics") or {}
    storage = any(key in metrics for key in ("grid_import_kwh", "load_energy_kwh", "battery_charge_kwh", "initial_soc"))
    names = (("grid_import_kwh", "年电网购电", "kWh"), ("grid_export_kwh", "年上网电量", "kWh"), ("load_energy_kwh", "年用户负荷", "kWh"),
             ("unmet_load_kwh", "年未供负荷", "kWh"), ("battery_charge_kwh", "年电池侧充电", "kWh"),
             ("battery_discharge_kwh", "年电池侧放电", "kWh"), ("unused_energy_kwh", "年未用电量", "kWh")) if storage else (
             ("grid_energy_kwh", "年并网电量", "kWh"), ("array_energy_kwh", "年阵列有效电量", "kWh"),
             ("clipping_loss_kwh", "逆变器超额功率损失 IL_Pmax", "kWh"), ("pr_percent", "标准 PR", "%"),
             ("nominal_dc_power_kw", "铭牌直流容量", "kWp"), ("incident_irradiation_kwh_m2", "阵列面年辐照", "kWh/m²"))
    metric_rows = [(label, metrics[key], unit) for key, label, unit in names if key in metrics]
    if storage:
        metric_rows.extend((label, metrics[key], "ratio") for key, label in
                           (("initial_soc", "首小时SOC"), ("soc_begin_min", "小时开始SOC最小值"), ("soc_begin_max", "小时开始SOC最大值"),
                            ("soc_end_min", "小时结束SOC最小值"), ("soc_end_max", "小时结束SOC最大值")) if key in metrics)
    changes = task.get("changes") or []
    warnings = list(task.get("warnings") or []) + list(handoff.get("review_items") or []) + (list(comparison.get("review_items") or []) if comparison else [])
    status = "原生年度任务完成，仍需复核" if task["status"] == "needs_review" else ("原生年度任务完成；交付内容仍需复核" if delivery_review_required else "原生年度任务完成")
    lines = ["# 工程交付摘要", "", "**" + status + "**", "",
             _table(("项目", "记录"), [("工程 / 方案", task["working_project"] + " / " + task["working_variant"]), ("运行年份", task.get("year")),
                    ("运行清单", manifest_name), ("任务状态 / 阶段", task["status"] + " / " + task["stage"]),
                    ("运行清单记录的原生消费验证", "已记录为通过" if task.get("native_consumption_verified") is True else "未记录为通过")]),
             "", "## 实际变更", "",
             _table(("项目", "修改前", "修改后", "原因"),
                    [(row.get("field"), row.get("before"), row.get("after"), row.get("reason", "调用方明确要求")) for row in changes[:6]])
             if changes else "本任务没有记录参数变更；以 inputs.md 中的实际保存输入为准。",
             "", "## 年度结果", "", _table(("指标", "原生结果汇总", "单位"), metric_rows) if metric_rows else "运行清单未提供上述年度指标。"]
    for run in roof_runs or [task]:
        lines.extend(_geometry_summary(run))
    if storage:
        lines.extend(["", "电池充放电按原生电池侧导出量展示，不能直接当作AC侧功率限值；SOC采用0..1分数。"])
        if metrics.get("missing_metrics"): lines.append("未导出的指标保留未记录：" + _cell(metrics["missing_metrics"]) + "。")
    for house in house_runs or ([task] if task.get("operation") == "engineering_house" else []):
        evidence = _house_evidence(house)
        lines.extend(["", "## 住宅保存与重载记录", "", "工程/方案：" + _cell(house["working_project"] + "/" + house["working_variant"]), "",
            _table(("记录项", "本次运行清单记录"), [("PV区域", evidence["regions"]), ("原生保存几何已验证", evidence["native_geometry_verified"]),
                ("住宅物体映射", evidence["house_mapping"]), ("PV表映射", evidence["pv_mapping"]), ("原生GUI重载已验证", evidence["native_reload_verified"])]),
            "", "以上仅转述该次运行记录；未记录的映射或重载项保持未记录。实际证据和重载有效性见 inputs.md。",
            "包内所选原生VC保留其内嵌几何，另附绑定的场景、SFI和原始任务清单；接收方仍需准备合法的组件及天气依赖。"])
    if comparison:
        lines.extend(["", "## 方案比较", "", "比较记录状态：" + _cell(comparison["status"]), ""])
        lines.extend("- " + _cell(item) for item in (comparison.get("summary") or [])[:4])
        order = (("EFrGrid", "电网购电"), ("E_Miss", "未供负荷"), ("EBatCh", "电池侧充电"), ("EBatDis", "电池侧放电"),
                 ("E_Grid", "上网电量"), ("E_User", "用户负荷"), ("EUnused", "未用电量")) if storage else (("E_Grid", "并网电量"),)
        deltas = [(row.get("baseline_label"), row.get("target_label"), label, energy.get("delta_energy_kwh"))
                  for row in comparison.get("metrics") or [] for column, label in order
                  if isinstance(energy := row.get("summary", {}).get(column), dict)]
        if deltas: lines.extend(["", _table(("基准", "候选", "指标", "候选减基准的完整电量差(kWh)"), deltas)])
        lines.extend(["", "各方案的明确变更、关键时段和限制见 comparison.md；逐项数据见 comparison.csv，工程与原生结果已一并收录。"])
    lines.extend(["", "## 交接事项", "", *(("- " + _cell(item)) for item in warnings[:5])])
    if not warnings: lines.append("- 本次任务未记录额外警告。")
    if handoff.get("missing_items"): lines.append("- 输入交接仍有 " + str(len(handoff["missing_items"])) + " 项补件/依据事项，详见 inputs.md。")
    lines.extend(["- 包内含各收录方案的原生 PRJ、选中 VC 和运行清单绑定的结果文件；设备模型、气象、负荷等外部依赖按 inputs.md 另行准备。",
                  "- 打包成功表示成果已整理；工程依据和任务复核状态沿用运行清单。完整变更、警告及输入说明见 inputs.md。", ""])
    return "\n".join(lines)
def _inputs(handoff, task):
    saved, declarations = handoff["saved"], (handoff.get("declarations") or {})
    lines = ["# 工程输入交接", "", "工程：" + _cell(handoff["project"]) + "；方案：" + _cell(handoff["variant"]),
             "", "以下为该次运行记录的保存输入。声明资料单独列示；软件默认值与继承值不自动成为现场或厂家依据。", "", "## 设备、数量与朝向分配", ""]
    rows = [(row["id"], (refs := row.get("references", {})).get("PAN"), refs.get("OND"), (values := row.get("values", {})).get("NModSerie"),
             values.get("NStringCh"), row.get("declared_module_count"), values.get("NInverter"), values.get("NInvMPPT"), values.get("NoOrientation"))
            for row in saved.get("subarrays", [])]
    lines.extend([
        _table(("子阵", "保存组件引用", "保存逆变器引用", "串联组件数", "并联串数", "声明组件数(串联×并联)", "逆变器数", "保存NInvMPPT", "朝向ID"), rows),
        "", "## 保存朝向与跟踪参数", "", _table(("朝向ID", "保存值"), [(row["id"], row.get("values")) for row in saved.get("orientations", [])]),
        "", "## 声明资料", "", _table(("声明项", "调用方提供的值、单位与来源"), declarations.items()) if declarations else "本次未提供额外工程声明。",
        "", "## 项目继承值及原生系统保存值", "", _json_block({"project": saved.get("project"), "system": saved.get("system"), "main_array": saved.get("main_array")}),
        "", "## 站点、天气、负荷与储能", "", _json_block({key: saved.get(key) for key in ("sources", "load", "storage")}),
        "", "## 保存的MPPT与电路对应", "", _json_block(saved.get("grid_circuit")),
        "", "## 未打包的外部依赖", "",
        _table(("类别", "引用", "解析状态", "需要准备或确认"),
               [(row.get("kind"), row.get("name"), row.get("resolution"), row.get("required_action", "在接收方PVsyst环境中准备合法可用的相同依赖"))
                for row in handoff.get("external_dependencies", [])]),
        "", "## 缺件与补件事项", "",
        _table(("项目", "原因", "下一步"), [(row.get("field"), row.get("reason"), row.get("action")) for row in handoff.get("missing_items", [])]),
        "", "## 完整变更记录", "", _json_block(task.get("changes") or []), "", "## 保留的复核事项", "",
        *(("- " + _cell(item)) for item in list(task.get("warnings") or []) + list(handoff.get("review_items") or [])),
    ])
    if context := _revision_context(task):
        lines.extend(_geometry_summary(task))
        lines.extend(["", "## 声明约束与复核依据", "", _json_block(context)])
    if task.get("operation") == "engineering_house":
        lines.extend(["", "## 住宅屋面映射、保存与重载证据", "", _json_block(_house_evidence(task)),
            "", "## 随包提供的受控住宅复演资料", "",
            _table(("类别", "目录", "文件名"), [(kind, task["input_assets"][kind]["folder"], task["input_assets"][kind]["name"]) for kind in ("scene", "sfi")]
                + [("原始任务清单", "Results", Path(task["artifacts"]["manifest"]).name)]),
            "", "这些文件是该次运行绑定的原文件。清单中的本机绝对路径作为历史记录保留；在接收方建立工作区时需按包内目录映射，"
            "不据此读取包外路径。商业组件、站点及气象原件不随包分发；缺少这些依赖时无法在本地重新执行仿真。"])
    lines.extend(["", "本交接包汇总已保存的工程文件和运行清单，不包含未保存的 GUI 状态或外部商业组件原件。", ""])
    return "\n".join(lines)
def _delivery_result_path(store, value, extension):
    if not isinstance(value, str): raise ValueError("Run artifact must be a controlled workspace filename or absolute Results path")
    given = Path(value)
    if not given.is_absolute() and given.name != value: raise ValueError("Relative run artifacts must be filenames without directories")
    name = safe_filename(given.name, extension)
    expected = workspace_file(store.workspace, "Results", name, extension)
    if given.is_absolute() and given.resolve() != expected: raise ValueError("Run artifact is outside the controlled Results folder")
    if not expected.is_file(): raise FileNotFoundError(name)
    return expected
def _stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino
def _saved_inputs(saved):
    saved = deepcopy(saved)
    if isinstance(saved, dict):
        for row in saved.get("load", {}).get("objects", []):
            if isinstance(row, dict) and isinstance(row.get("hourly_source"), dict): row["hourly_source"].pop("path_matches_workspace", None)
    return saved
def _saved_inputs_match(current, recorded):
    current, recorded = _saved_inputs(current), _saved_inputs(recorded)
    if isinstance(current, dict) and isinstance(recorded, dict):
        before, after = recorded.get("subarrays"), current.get("subarrays")
        if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
            for old, new in zip(before, after):
                if isinstance(old, dict) and isinstance(new, dict) and old.get("id") == new.get("id") and "inverter_state" not in old:
                    new.pop("inverter_state", None)
    return current == recorded
def _comparison_report(store, comparison_name, load_run):
    safe_filename(comparison_name, ".json")
    path = _delivery_result_path(store, comparison_name, ".json")
    with path.open("rb") as stream:
        data = stream.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024: raise ValueError("Comparison report exceeds 32 MiB")
    report = json.loads(data)
    if (not isinstance(report, dict) or report.get("operation") != "engineering_scenario_comparison"
            or report.get("dry_run") is not False or report.get("status") not in ("created", "needs_review")
            or report.get("historical_input_binding_verified") is not True
            or not isinstance(report.get("written_artifacts"), list) or set(report["written_artifacts"]) != {"csv", "markdown", "json"} or len(report["written_artifacts"]) != 3
            or not isinstance(report.get("scenarios"), list) or not 2 <= len(report["scenarios"]) <= 3
            or any(not isinstance(report.get(key), list) for key in ("summary", "metrics", "review_items"))
            or any(not isinstance(item, str) for item in report["summary"])
            or any(not isinstance(item, dict) or not isinstance(item.get("summary"), dict) for item in report["metrics"])
            or not isinstance(report.get("report_files"), dict) or set(report["report_files"]) != {"csv", "markdown"}):
        raise ValueError("Require a written comparison with complete reports and bound native-run inputs")
    files = {key: _delivery_result_path(store, report["artifacts"][key], extension)
             for key, extension in (("json", ".json"), ("csv", ".csv"), ("markdown", ".md"))}
    if files["json"] != path or files["csv"] != path.with_suffix(".csv") or files["markdown"] != path.with_suffix(".md"):
        raise ValueError("Comparison artifacts must identify this report and its matching CSV/Markdown files")
    if any(fingerprint(files[key]) != report["report_files"][key] for key in ("csv", "markdown")):
        raise ValueError("Comparison CSV or Markdown changed after it was recorded")
    bindings, manifests = [], set()
    for scenario in report["scenarios"]:
        if not isinstance(scenario, dict): raise ValueError("Comparison scenario must contain a native-run binding")
        manifest = safe_filename(scenario["run_manifest_name"], ".json")
        if manifest.casefold() in manifests: raise ValueError("Comparison scenarios must refer to distinct native runs")
        manifests.add(manifest.casefold())
        project, variant = project_name(scenario["project"]), variant_id(scenario["variant"])
        csv_name = safe_filename(scenario["csv_name"], ".csv")
        task = load_run(store, manifest, project=project, variant=variant, csv_name=csv_name)
        if not isinstance(scenario.get("input_handoff"), dict) or not _saved_inputs_match(scenario["input_handoff"].get("saved"), task["input_handoff"].get("saved")):
            raise ValueError("Comparison scenario inputs differ from its recorded native run")
        bindings.append({"run_manifest_name": manifest, "project": project, "variant": variant,
                         "csv_name": csv_name, "label": scenario.get("label", project + "/" + variant), "task": task})
    return report, files, data, bindings
def export_engineering_delivery(store, *, manifest_name, output_name, dry_run=True, comparison_name="", excel_name="",
                                preview_html_name="", dxf_name="", sld_name="", engineering_audits=None,
                                native_handover=False, tariff=None, settlement_sources=None):
    """Export a bound native run and an optional recorded comparison without changing their review states."""
    from .revision import _asset_path, build_project_handoff, load_engineering_run, run_output_kinds

    result = {"status": "blocked", "dry_run": dry_run, "issues": [], "included_files": [], "external_dependencies": [],
              "native_consumption_verified": False, "task_native_consumption_verified": False, "artifact": None,
              "contractual_complete": False}
    writing = False
    with store.lock, settlement_export(store.workspace, tariff, settlement_sources) as bind_pricing:
        try:
            if type(dry_run) is not bool: raise ValueError("Use a strict dry_run boolean")
            if type(native_handover) is not bool:
                raise ValueError("Use a strict native_handover boolean")
            safe_filename(manifest_name, '.json')
            from ._decision_delivery import decision_export
            exported = decision_export(
                store, manifest_name, output_name, dry_run,
                overrides=(native_handover or any((comparison_name, excel_name, preview_html_name, dxf_name, sld_name))
                           or engineering_audits is not None or tariff is not None or settlement_sources is not None),
            )
            if exported is not None:
                return {**result, **exported}
            if native_handover:
                result.update(package_kind="native_revision_handover", replay_cli_supported=False,
                              package_complete=False, engineering_approval="not_assessed")
            if not isinstance(comparison_name, str): raise ValueError("comparison_name must be an optional Results JSON filename")
            if not isinstance(excel_name, str): raise ValueError("excel_name must be an optional Results XLSX filename")
            if not isinstance(preview_html_name, str): raise ValueError("preview_html_name must be an optional Results HTML filename")
            if not isinstance(dxf_name, str): raise ValueError("dxf_name must be an optional Results DXF filename")
            if not isinstance(sld_name, str): raise ValueError("sld_name must be an optional Results SLD (.svg/.dxf) filename")
            if native_handover:
                if any((comparison_name, excel_name, preview_html_name, dxf_name, sld_name)) or engineering_audits is not None:
                    raise ValueError("Native handover accepts one revision without comparisons, attachments or audits")
                from ._native_revision import export_native_revision
                from .engineering_delivery import settlement_inventory

                context = {}

                def load_with_context(*args, **kwargs):
                    run = load_engineering_run(*args, **kwargs)
                    bind_pricing(run)
                    context.update(_revision_context(run))
                    return run

                native = export_native_revision(store, manifest_name=manifest_name, output_name=output_name,
                                                dry_run=dry_run, load_run=load_with_context)
                if dry_run and native['package_complete']:
                    native.update(settlement_inventory(native))
                if native.setdefault('contractual_complete', False):
                    context['owner_settlement_check'] = native['physical_checks']['owner_settlement_check']
                return {**native, **context}
            output = workspace_file(store.workspace, "Results", output_name, ".zip")
            if output.name.casefold() != output_name.casefold(): raise ValueError("Delivery filename resolves to a different file")
            if output.exists(): raise FileExistsError("Delivery already exists; use a new output_name")
            comparison, comparison_files, comparison_bytes = None, {}, None
            if comparison_name:
                comparison, comparison_files, comparison_bytes, bindings = _comparison_report(store, comparison_name, load_engineering_run)
                primary = next((item for item in bindings if item["run_manifest_name"].casefold() == manifest_name.casefold()), None)
                if primary is None: raise ValueError("The explicit comparison must include the requested primary native-run manifest")
                task = primary["task"]
            else:
                task = load_engineering_run(store, manifest_name)
                bindings = [{"run_manifest_name": manifest_name, "project": task["working_project"], "variant": task["working_variant"],
                             "csv_name": Path(task["artifacts"]["csv"]).name, "label": task["working_project"] + "/" + task["working_variant"], "task": task}]
            result.update(_revision_context(task))
            sources, payloads, external_dependencies = {}, {}, []
            for binding in bindings:
                run = binding["task"]
                project, variant = project_name(run["working_project"]), variant_id(run["working_variant"])
                if run.get("status") not in ("completed", "needs_review") or run.get("stage") != "completed":
                    raise ValueError("Delivery requires completed engineering runs; their review states are retained")
                handoff = run["input_handoff"]
                if not isinstance(handoff, dict) or handoff.get("project", "").casefold() != project.casefold() or handoff.get("variant", "").upper() != variant:
                    raise ValueError("Runtime input handoff does not identify this working project and variant")
                current = build_project_handoff(store, project=project, variant=variant, declarations=handoff.get("declarations"))
                if current["status"] == "blocked" or not _saved_inputs_match(current["saved"], handoff.get("saved")):
                    raise ValueError("Saved inputs differ from the run-time handoff; no mismatched delivery was created")
                files = [("Projects", store._path(project)), ("Projects", store._path(project, variant)),
                         *(("Results", _delivery_result_path(store, run["artifacts"][kind], "." + kind)) for kind in run_output_kinds(run))]
                files.extend(baseline_files(store, run, _delivery_result_path))
                if definition := run.get("output_definition"):
                    sfi = workspace_file(store.workspace, "Models", definition["name"], ".SFI")
                    if fingerprint(sfi) != definition["sha256"]:
                        raise ValueError("Simulation output definition changed since the run")
                    files.append(("Models", sfi))
                if run.get("operation") == "engineering_house":
                    files.append(("Results", _delivery_result_path(store, run["artifacts"]["manifest"], ".json")))
                    files.extend((run["input_assets"][kind]["folder"], _asset_path(store, run["input_assets"][kind])) for kind in ("scene", "sfi"))
                for folder, path in files:
                    name = folder + "/" + path.name
                    if (existing := next((key for key in sources if key.casefold() == name.casefold()), None)) is not None:
                        if sources[existing] != path: raise ValueError("Different scenario files have conflicting delivery names")
                        continue
                    sources[name] = path
                    if folder == "Projects":
                        from ._handover_native import normalize_weather
                        payloads[name] = store._read(path)
                        if path.suffix.lower() != ".prj" and normalize_weather(payloads[name], met=False) != payloads[name]:
                            raise ValueError("Absolute weather NomFSource cannot be rewritten without invalidating revision replay; rerun with a portable source name or preview native_handover=True for PVsyst only")
                    elif run.get("operation") == "engineering_house" and name.casefold() == ("Results/" + binding["run_manifest_name"]).casefold():
                        raw_manifest = path.read_bytes()
                        original = json.loads(raw_manifest)
                        # A legacy binding is projected in memory, never written into the original run.
                        original.setdefault("component_inventory", run["component_inventory"])
                        if original != run: raise ValueError("House task manifest changed before it was packaged")
                        payloads[name] = raw_manifest
                for dependency in handoff.get("external_dependencies", []):
                    if dependency not in external_dependencies: external_dependencies.append(dependency)
            if comparison:
                sources.update({"comparison.json": comparison_files["json"], "comparison.csv": comparison_files["csv"], "comparison.md": comparison_files["markdown"]})
                payloads["comparison.json"] = comparison_bytes
            excel_path = None
            if excel_name:
                excel_path = _delivery_result_path(store, excel_name, ".xlsx")
                ex_key = "Results/" + excel_path.name
                if (existing := next((k for k in sources if k.casefold() == ex_key.casefold()), None)) is not None:
                    if sources[existing] != excel_path: raise ValueError("Excel report conflicts with another delivery file name")
                else: sources[ex_key] = excel_path
            if preview_html_name:
                prev_path = _delivery_result_path(store, preview_html_name, ".html")
                pv_key = "Results/" + prev_path.name
                if (existing := next((k for k in sources if k.casefold() == pv_key.casefold()), None)) is not None:
                    if sources[existing] != prev_path: raise ValueError("Preview HTML conflicts with another delivery file name")
                else: sources[pv_key] = prev_path
            if dxf_name:
                dxf_path = _delivery_result_path(store, dxf_name, ".dxf")
                dx_key = "Results/" + dxf_path.name
                if (existing := next((k for k in sources if k.casefold() == dx_key.casefold()), None)) is not None:
                    if sources[existing] != dxf_path: raise ValueError("DXF layout conflicts with another delivery file name")
                else: sources[dx_key] = dxf_path
            if sld_name:
                sld_ext = ".dxf" if sld_name.strip().lower().endswith(".dxf") else ".svg"
                sld_path = _delivery_result_path(store, sld_name, sld_ext)
                sl_key = "Results/" + sld_path.name
                if (existing := next((k for k in sources if k.casefold() == sl_key.casefold()), None)) is not None:
                    if sources[existing] != sld_path: raise ValueError("SLD schematic conflicts with another delivery file name")
                else: sources[sl_key] = sld_path
            before = {name: _stamp(path) for name, path in sources.items()}
            priced, check = {}, None
            for binding in bindings:
                run = binding['task']
                if bind_pricing(run):
                    if len(bindings) != 1:
                        raise ValueError('Export each priced revision separately to bind one tariff per ZIP.')
                    priced, check = replay_settlement(run, sources['Results/' + binding['csv_name']])
                    binding['task'] = dict(run, owner_settlement_check=check)
                    result['owner_settlement_check'] = check
            contract = contractual_manifest(check, {name: sha256(data).hexdigest() for name, data in priced.items()})
            handoff = task["input_handoff"]
            from pvsyst_auto.workflows._delivery_audit_pack import _is_gate_blocked, prepare_delivery_audit_pack

            audit_pack = None
            gated_overrides: dict[str, bytes] = {}
            omitted_red_artifacts: list[str] = []
            if engineering_audits is not None:
                audit_pack = prepare_delivery_audit_pack(
                    store, task, audits_cfg=engineering_audits, excel_source_path=excel_path,
                    output_name=output_name, protected_paths=set(sources.values()),
                    defer_workspace_publish=True, dry_run=dry_run,
                )
            exporter_gate_blocked = bool(_is_gate_blocked(task, {}) or (audit_pack and audit_pack.get("gate_blocked")))
            pareto_suppressed = bool(exporter_gate_blocked or (audit_pack and audit_pack.get("pareto_suppressed")))
            if pareto_suppressed:
                if not dry_run and excel_path is not None and ("Results/" + excel_path.name) in sources:
                    import shutil as _sh, tempfile as _tf
                    from pvsyst_auto.workflows._delivery_hooks import inject_preconstruction_sheets_into_xlsx

                    with _tf.TemporaryDirectory(prefix="pvsyst_gate_xlsx_") as _td:
                        _st = Path(_td) / excel_path.name
                        _sh.copy2(excel_path, _st)
                        inject_preconstruction_sheets_into_xlsx(_st, strip_sheets=("Pareto_Front",))
                        gated_overrides["Results/" + excel_path.name] = _st.read_bytes()
                if preview_html_name and ("Results/" + prev_path.name) in sources:
                    if not dry_run and audit_pack and "audits/interactive_preview.html" in audit_pack["extra_payloads"]:
                        gated_overrides["Results/" + prev_path.name] = audit_pack["extra_payloads"]["audits/interactive_preview.html"]
                    elif not audit_pack or "audits/interactive_preview.html" not in audit_pack.get("planned_files", ()):
                        sources.pop("Results/" + prev_path.name, None)
                        before.pop("Results/" + prev_path.name, None)
                        omitted_red_artifacts.append(prev_path.name)
            differences = difference_table(bindings, _table, _cell)
            roof_runs = [binding["task"] for binding in bindings
                         if "roof_section_check" in binding["task"] or "ground_geometry_check" in binding["task"]]
            incomplete_assets = any(b["task"].get("component_inventory", {}).get("retrospective_evidence_incomplete") for b in bindings)
            review = (incomplete_assets or any(row["readback"] == "mismatch" for b in bindings for row in change_evidence(b["task"]))
                      or any((run.get("roof_section_check") or run["ground_geometry_check"])["status"]
                             not in ("compliant", "verified") for run in roof_runs)
                      or any(item["task"]["status"] == "needs_review" or item["task"]["input_handoff"].get("status") == "needs_review" for item in bindings)
                      or bool(comparison and (comparison["status"] == "needs_review" or comparison.get("review_items")))
                      or exporter_gate_blocked
                      or bool(audit_pack and audit_pack.get("review_required")))
            summary = _summary(task, handoff, manifest_name, comparison, review, roof_runs=roof_runs,
                               house_runs=[b["task"] for b in bindings if b["task"].get("operation") == "engineering_house"])
            summary += "\n## 复算与复核\n\n请先查看 `differences.md`，按 `replay.json` 核对版本、输入和文件摘要。逐项确认外部依赖及人审假设，在独立工作区复算。原生输出结构通过校验，单项参数的物理效果仍须通过对照仿真确认。\n"
            summary += "\nRevision delivery archive: inspect replay.json with python -m pvsyst_auto.replay.\n"
            if omitted_red_artifacts:
                summary += f"\n> Verification Gate (RED): omitted ungated preview artifact(s): {', '.join(omitted_red_artifacts)}\n"
            if audit_pack and audit_pack.get("markdown_section"):
                summary += audit_pack["markdown_section"]
            inputs = _inputs(handoff, task)
            documented = {manifest_name.casefold()}
            for binding in bindings:
                if binding["run_manifest_name"].casefold() not in documented:
                    inputs += "\n---\n\n" + _inputs(binding["task"]["input_handoff"], binding["task"])
                    documented.add(binding["run_manifest_name"].casefold())
            audit_files = list(audit_pack.get("planned_files", ())) if audit_pack else []
            result.update(
                status="ready", task_status=task["status"], task_stage=task["stage"],
                package_kind="revision_replay_delivery", replay_cli_supported=True,
                task_native_consumption_verified=task.get("native_consumption_verified") is True,
                included_files=["summary.md", "inputs.md", "differences.md", "replay.json", *sources, *audit_files, *priced],
                external_dependencies=external_dependencies, **contract,
                **({"retrospective_evidence_incomplete": True} if incomplete_assets else {}),
                review_required=review, comparison_status=comparison["status"] if comparison else None,
                comparison_name=comparison_name,
                scenarios=[{key: value for key, value in binding.items() if key != "task"}
                           | {"task_status": binding["task"]["status"], **_revision_context(binding["task"])}
                           for binding in bindings],
                artifact={"zip": str(output)}, summary_markdown=summary, inputs_markdown=inputs, source_manifest=manifest_name,
                scope="Recorded engineering runs and an optional bound comparison; selected variants retain embedded geometry. "
                      "House runs also include their bound scene, SFI and original manifest; model, weather and load files are external dependencies",
            )
            if audit_pack is not None:
                result["engineering_audits"] = {
                    "status": audit_pack["status"],
                    "domains": audit_pack["domains"],
                    "files": audit_files,
                    "gate_blocked": audit_pack.get("gate_blocked", False),
                    "review_required": audit_pack.get("review_required", False),
                    "review_reasons": audit_pack.get("review_reasons", []),
                    "results": audit_pack["audit_results"],
                }
                if audit_pack.get("mcp_app_resource_uri"):
                    result["interactive_3d_preview_name"] = audit_pack["workspace_preview_name"]
                    result["interactive_3d_preview_path"] = audit_pack["workspace_preview_path"]
                    result["mcp_app_resource_uri"] = audit_pack["mcp_app_resource_uri"]
                    result["_meta"] = audit_pack["_meta"]
            if dry_run: return result
            output.parent.mkdir(parents=True, exist_ok=True)
            from pvsyst_auto.workflows._delivery_hooks import replay_manifest
            replay = replay_manifest(bindings, sources, payloads, gated_overrides, review_required=review)
            for entry, binding in zip(replay["runs"], bindings, strict=True):
                entry.update(_revision_context(binding["task"]))
            replay.update(package_kind="revision_replay_delivery", replay_cli_supported=True,
                          replay_note="Revision delivery archive: inspect replay.json with python -m pvsyst_auto.replay.")
            replay.update(contract)
            extra = {"summary.md": summary.encode(), "inputs.md": inputs.encode(), "differences.md": differences.encode()}
            if audit_pack:
                extra.update(audit_pack["extra_payloads"])
            extra.update(priced)
            replay["attachment_sha256"] = {name: sha256(data).hexdigest() for name, data in extra.items()}
            with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as archive:
                writing = True
                for name, data in extra.items():
                    archive.writestr(name, data)
                archive.writestr("replay.json", json.dumps(replay, ensure_ascii=False, indent=2, allow_nan=False))
                for name, path in sources.items():
                    if name in gated_overrides: archive.writestr(name, gated_overrides[name])
                    elif name in payloads: archive.writestr(name, payloads[name])
                    else: archive.write(path, name)
            from pvsyst_auto.replay import check_archive
            result["integrity"] = check_archive(output)
            if (any(_stamp(path) != before[name] for name, path in sources.items())
                    or any(path.read_bytes() != payloads[name] for name, path in sources.items() if name in payloads)):
                raise ValueError("Delivery inputs changed while packaging; retained ZIP is not accepted for delivery")
            if audit_pack and "_pending_workspace_preview" in audit_pack:
                _pub_p, _pub_b = audit_pack["_pending_workspace_preview"]
                _pub_p.parent.mkdir(parents=True, exist_ok=True)
                _pub_p.write_bytes(_pub_b)
            result["status"] = "exported"
            return result
        except (ValueError, OSError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
            result.update(status="failed" if writing else "blocked", contractual_complete=False, issues=[str(exc)])
            if writing:
                result["retained_artifact"] = result["artifact"]
                result["recovery"] = "保留本次ZIP供查看；解决输入变化或写入问题后，使用新的output_name重新导出。"
            return result

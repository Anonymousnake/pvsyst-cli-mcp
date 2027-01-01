"""Read-only presentation of engineering inputs and results."""

import csv
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from types import SimpleNamespace
import unittest

from pvsyst_auto import domain
from pvsyst_auto.delivery import build_views, render_csv, render_report
from pvsyst_auto.delivery.archive import check_sizes
from pvsyst_auto.delivery.manifest import RUN, check_names, documents
from pvsyst_auto.delivery.views import ROUTING_SITE_CHECK, _observations
from pvsyst_auto.extensions.routing_lifecycle import evaluate_routing_lifecycle
from tests.support.native_fixtures import detailed_field


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.runs = (dict(candidate_id="A", name="东区", dc_kwp=100, ac_kw=90),)
        self.diagnostics = dict(grid_kwh=120000, pr=0.82, monthly_kwh=[10000] * 12, clipping_kwh=0,
                                findings=[dict(code="GRID_CURTAILMENT_HIGH", value=6, unit="%")])
        self.economics = dict(year1_revenue=60000, npv=2345, simple_payback_years=8, currency="CNY",
                              annual_opex=1000, defaults=["annual_opex = capex × 1%"],
                              cashflows=[dict(year=0, net_cashflow=-100000), dict(year=1, net_cashflow=59000)])

    def test_first_page_separates_origins_and_escapes_text(self):
        provenance = (domain.InputProvenance("倾角", "20°", "user_assumption", "工程师", "待复测"),
                      domain.InputProvenance("组件", "500 W", "document_fact", "设备表 | 第 2 行"))
        views = build_views(study_id="光伏一期", runs=self.runs, economics=self.economics,
                            diagnostics=self.diagnostics, provenance=provenance, unverified_items=("复测屋面",),
                            warnings=("<检查>\n# 其他 " + "a" * 64,))
        report = render_report(views)
        for text in ("光伏一期", "东区", "1,200", "82.00%", "NPV", "简单回收期", "资料事实", "工程假设",
                     "系统默认", "待复测", "复测屋面", "GRID_CURTAILMENT_HIGH", "月度发电量",
                     r"设备表 \| 第 2 行", "&lt;检查&gt; # 其他"):
            self.assertIn(text, report)
        self.assertLess(report.index("| 资料事实 |"), report.index("| 工程假设 |"))
        self.assertLess(report.index("| 工程假设 |"), report.index("| 系统默认 |"))
        self.assertNotIn("a" * 64, report)
        json.dumps(views, allow_nan=False)

    def test_storage_flows_and_optional_inventory(self):
        plain = render_report(build_views(runs=self.runs, diagnostics=dict(grid_kwh=20, useful_yield_kwh=20)))
        self.assertNotIn("有效发电量", plain)
        self.assertNotIn("储能与光储平衡", plain)
        self.assertNotIn("(BOM)", plain)
        model = SimpleNamespace(spec=SimpleNamespace(ledger=SimpleNamespace(facts=())))
        execution = SimpleNamespace(model=model, output=SimpleNamespace(start_utc=0, cadence_seconds=3600))

        def observe(grid, direct, missed):
            values = dict(E_Grid=grid, EDirUse=direct, E_Miss=missed, E_User=8, EFrGrid=2, GlobInc=1000,
                          EBatCh=2, EBatDis=2.25, CL_Chrg=0.3, CL_InvB=0.25, EOutInv=10, EACOhmL=1)
            series = tuple(domain.IntervalSeries(k, domain.VARIABLE_UNITS[k], (0,), (v,)) for k, v in values.items())
            receipt = SimpleNamespace(execution=execution, readback=SimpleNamespace(series=series))
            return _observations(receipt, 10)

        weak = observe(2, 5, 1)
        metrics = ("useful_yield_kwh", "pr", "autarky_ratio", "self_consumption_ratio",
                   "unmet_load_kwh", "unmet_load_ratio")
        for observed, expected in ((observe(0, 4, 0), (6, 0.6, 0.75, 1, 0, 0)),
                                   (observe(3, 7, 0), (9, 0.9, 0.75, 2 / 3, 0, 0)),
                                   (weak, (7, 0.7, 0.625, 5 / 7, 1, 0.125))):
            self.assertEqual(tuple(observed[k] for k in metrics), expected)
        self.assertEqual((weak["ac_energy_balance_kwh"], weak["ac_energy_balance_ok"]), (None, True))
        case = dict(energy_kwh=50, power_kw=25, strategy="tou_peak_shaving", economics=dict(incremental_npv=0),
                    energy_accounting=dict(charged_kwh=45, discharged_kwh=40))
        rows = (dict(self.runs[0], diagnostics=weak, bom=dict(module_count=123)),
                dict(name="西区", bess=dict(mode="sweep", candidates=[case])))
        report = render_report(build_views(runs=rows))
        for label in ("| 净上网电量 (kWh) | 2 | — |", "| 有效发电量 (kWh) | 7 | — |",
                      "## 储能与光储平衡", "缺供电量 | 缺供比例", "0.3 | 0.25 | 71.43% | 62.50% | 1 | 12.50%",
                      "储能初筛参考（非 PVsyst 原生校验推荐）", "储能初筛 1",
                      "| 容量 (kWh) | 功率 (kW) | 策略 | 充电 (kWh) | 放电 (kWh) | 增量 NPV |",
                      "| 50 | 25 | 分时削峰 | 45 | 40 | 0 |", "## 电气设备与线缆清单 (BOM)", "123"):
            self.assertIn(label, report)

    def test_routing_lifecycle_values_native_yield_once(self):
        case = dict(name="A", siting_mode="roof_room", inverter_count=2, useful_yield_kwh=10000, grid_kwh=8000,
                    cable_cost_usd=123, equipment_cost_usd=30, shared_tray_m=10, vertical_riser_m=4,
                    crossing_count=2, dc_one_way_m=100, ac_one_way_m=50, ac_ohmic_loss_kwh=7)
        model = dict(study_years=2, discount_rate=0.1, degradation=0.02, tariff_escalation=0.03,
                     opex_escalation=0.04, equipment_usd=500, site_annual_opex_usd_per_inverter={"roof_room": 80})
        settled = dict(case, name="C", year1_revenue_usd=1100, useful_yield_kwh=9000, run_id="r1", site_ids=["R"])
        highest = dict(case, name="D", year1_revenue_usd=0, useful_yield_kwh=12000)
        result = evaluate_routing_lifecycle([highest, case, settled], cost_model=model)
        self.assertIs(result["energy_loss_already_in_net_yield"], True)
        self.assertEqual((result["currency"], result["winner"]), ("USD", "C"))
        winner, row, last = result["candidates"]
        self.assertEqual((winner["run_id"], winner["site_ids"]), ("r1", ["R"]))
        self.assertEqual([r["name"] for r in result["candidates"]], ["C", "A", "D"])
        energy = 1 / 1.1 + 0.98 * 1.03 / 1.1 ** 2
        opex = 160 * (1 / 1.1 + 1.04 / 1.1 ** 2)
        self.assertEqual([row[k + "_usd"] for k in ("equipment", "cable", "tray", "labor", "capex")],
                         [930, 123, 740, 345, 2138])
        self.assertAlmostEqual(row["pv_opex_usd"], opex)
        self.assertAlmostEqual(row["total_lifecycle_cost_usd"], 2138 + opex)
        self.assertAlmostEqual(row["pv_energy_value_usd"], 1000 * energy)
        self.assertAlmostEqual(row["lifecycle_net_value_usd"], 1000 * energy - 2138 - opex)
        changed = [highest, dict(case, ac_ohmic_loss_kwh=350), settled]
        reranked = evaluate_routing_lifecycle(changed, cost_model=model)
        self.assertEqual(reranked["candidates"][1]["lifecycle_net_value_usd"], row["lifecycle_net_value_usd"])
        self.assertEqual(last["pv_energy_value_usd"], 0)
        self.assertAlmostEqual(result["delta_vs_runner_up_usd"], 100 * energy)
        self.assertEqual(winner["yield_delta_vs_best_kwh"], -3000)
        self.assertAlmostEqual(winner["yield_value_delta_vs_best_usd"], -300 * energy)
        kinds = {p["parameter"]: p["kind"] for p in result["provenance"]}
        prefix = "routing.cost_model.site_annual_opex_usd_per_inverter."
        self.assertEqual(kinds[prefix + "roof_room"], "user_assumption")
        self.assertEqual(kinds[prefix + "roof_distributed"], "system_default")
        for bad in (dict(useful_yield_kwh=-1), dict(dc_one_way_m=float("nan")), dict(inverter_count=True),
                    dict(year1_revenue_usd=-1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                evaluate_routing_lifecycle([dict(case, **bad)])

    def test_routing_ties_prefer_lower_cost_then_name(self):
        base = dict(name="C", siting_mode="downstairs_room", inverter_count=1, useful_yield_kwh=1000,
                    cable_cost_usd=0, shared_tray_m=0, vertical_riser_m=0, crossing_count=0,
                    dc_one_way_m=0, ac_one_way_m=0)
        cases = [dict(base, name="A", equipment_cost_usd=1, year1_revenue_usd=101), base, dict(base, name="B")]
        result = evaluate_routing_lifecycle(cases, cost_model=dict(study_years=1, discount_rate=0))
        self.assertEqual([r["name"] for r in result["candidates"]], ["B", "C", "A"])
        self.assertEqual(result["delta_vs_runner_up_usd"], 0)

    def test_routing_tables_are_opt_in(self):
        plain = render_report(build_views(runs=self.runs))
        self.assertEqual(sha256(plain.encode()).hexdigest(),
                         "3a96c74f0e7f28a00763d95018c4cedc688c78c7964afb0a3698d325287cf2c6")
        string = dict(string_id="S|1", plane_id="东", module_count=15, inverter_id="I1", mppt=2,
                      start_m=[1, 2, 3], end_m=(11, 2, 3), one_way_m=10, loop_m=20,
                      cable_spec="铜 6 mm²", voltage_drop_pct=0.4)
        cable = dict(kind="DC", material="copper", section_mm2=6, one_way_m=10, conductor_count=2, parallel_runs=1,
                     shared_tray_m=8, purchase_allowance_pct=5, purchase_m=21, cost_usd=42)
        tray = dict(shared_tray_m=8, vertical_riser_m=0, tray_sharing_ratio=0.625, max_circuits_in_tray=3)
        routing = dict(string_schedule=[string, dict(string, string_id="S2", zone=0)], cable_segments=[cable],
                       shared_tray=tray, search_scope="东区两处机房", unverified_items=[ROUTING_SITE_CHECK, "确认竖井净宽"])
        candidate = dict(name="东区", siting_mode="roof_room", useful_yield_kwh=1000, inverter_count=1,
                         cable_cost_usd=42, shared_tray_m=8, vertical_riser_m=0, crossing_count=0,
                         dc_one_way_m=10, ac_one_way_m=0, unverified_items=routing["unverified_items"])
        comparison = evaluate_routing_lifecycle([candidate], cost_model=dict(discount_rate=0, degradation=0))
        self.assertIsNone(comparison["delta_vs_runner_up_usd"])
        runs = (dict(self.runs[0], routing=routing),)
        self.assertIn("东区 · 确认竖井净宽", build_views(runs=runs)["unverified_items"])
        report = render_report(build_views(runs=runs, routing_comparison=comparison))
        self.assertEqual(report.count(ROUTING_SITE_CHECK), 1)
        for text in ("## 三维布点与全生命周期（USD）对比排序", "25年运维折现 USD", "净现值 USD",
                     "| 东区 | 屋顶机房 | 1,000 | 450 | 42 | 224 | 12 | 728 | 2,375 | 3,103 | 2,500 | -603 | 1 |",
                     "注：交直流线损已由 PVsyst 原生仿真直接计入净有效发电量，经济评估不重复扣减线损电量。",
                     "### 逐串 MPPT 接线表", r"| S\|1 | 东 | 15 | I1 | 2 |", "| 10 | 20 | 铜 6 mm² | 0.4 |",
                     "| S2 | 0 | 15 | I1 | 2 | (1.00, 2.00, 3.00) | (11.00, 2.00, 3.00) |",
                     "共用桥架净长合计　8 m，竖井长度 0 m，桥架共用率 62.50%，桥架内最大回路数 3",
                     "### 分段线缆规格与共用桥架工程量", "| DC | 铜 | 6 | 10 | 2 | 1 | 8 | 5 | 21 | 42 |",
                     "### 路由搜索范围与待核实边界", "东区两处机房", "确认竖井净宽"):
            self.assertIn(text, report)

    def test_zero_export_summary_and_handover(self):
        model, _, components = detailed_field(b"MET", "dual_mppt")
        ledger = model.spec.ledger
        ratings = tuple(domain.CandidateFact("power-" + name, name, "survey", "1", "rated_power", "500", 500,
                                             "W", "Pmax", "STC", name, "module") for name in ("Wide", "Base"))
        ledger = replace(ledger, facts=ledger.facts + ratings,
                         resolved_ids=ledger.resolved_ids + tuple(rating.fact_id for rating in ratings))
        values = dict(E_Grid=0, EDirUse=10, EBatDis=2.5, CL_InvB=0.5, GlobInc=1000)
        model = replace(model, spec=replace(model.spec, ledger=ledger), required_observations=tuple(values))
        digest = "a" * 64
        weather = model.spec.intent.weather_sha256
        dependencies = tuple(domain.Dependency(role, role, weather if role == "MET" else digest, False)
                             for role in ("PRJ", "variant", "SIT", "MET", "scene", "SFI"))
        dependencies += tuple(domain.Dependency(role, name, sha256(data).hexdigest(), False)
                              for role, name, data in components)
        output = domain.OutputContract(weather, tuple(values), "gregorian", 0, 1800, 1, False)
        execution = domain.NativeExecutionPlan(model, dependencies, digest, domain.Runtime(digest, 1), output)
        series = tuple(domain.IntervalSeries(k, domain.VARIABLE_UNITS[k], (0,), (v,)) for k, v in values.items())
        readback = domain.IntervalReadback(weather, output.sfi_variables, output.calendar, series, ())
        saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, digest)
        checks = tuple(domain.VerificationFinding(k, digest, "verified")
                       for k in ("dependencies", "saved_model", "intervals"))
        receipt = domain.NativeReceipt(execution, digest, digest, (domain.Attempt("run", "success", digest),),
                                       "b" * 64, saved, readback, checks, model.holds)
        policy = domain.ConstraintPolicy(ledger, ("A",), ledger.holds)
        plan = domain.StudyPlan(digest, policy, (domain.CandidatePlan("A", execution),))
        decision = domain.Adjudication(plan, (domain.ReceiptBinding("A", receipt),), (), domain.Completed("A"),
                                       0, ledger.holds)
        request = domain.SealedRequest(digest, ledger.evidence_id, None, None)
        run = json.dumps(dict(run_id="A", diagnostics=dict(grid_kwh=0, specific_yield=0.4, pr=0.8))).encode()
        assets = (domain.Asset(RUN, sha256(run).hexdigest(), "evidence"),
                  domain.Asset("evidence/site", ledger.sources[0].sha256, "evidence"),
                  domain.Asset(f"runs/{receipt.run_id}/native/Intervals.csv", receipt.result_sha256, "native"))
        study = domain.StudyArtifact(request, plan.plan_sha256, decision, assets)
        views = build_views(study)
        row, = views["runs"]
        metrics = ("grid_kwh", "useful_yield_kwh", "specific_yield", "pr")
        self.assertEqual([row[key] for key in metrics], [0, 12, 0.4, 0.8])
        files = documents(study, assets={RUN: run})
        header, cells = csv.reader(StringIO(files["summary.csv"].decode()), strict=True)
        self.assertEqual(len(header), len(set(header)))
        summary = dict(zip(header, cells, strict=True))
        self.assertEqual([float(summary[key]) for key in metrics], [row[key] for key in metrics])
        for report in (render_report(views), files["report.md"].decode()):
            self.assertIn("净上网电量 (kWh) | 有效发电量 (kWh)", report)
            self.assertIn("| 0 | 12 | 0.4 | 80.00% |", report)

    def test_horizontal_tables_keep_each_run_and_time_point_distinct(self):
        runs = (dict(self.runs[0], diagnostics=self.diagnostics, economics=self.economics),
                dict(candidate_id="B", name="=2+3", monthly_kwh=[5000] * 12, grid_kwh=60000))
        views = build_views(runs=runs, comparison=dict(objective="E_Grid", selected_id="A"))
        self.assertIn("推荐方案", render_report(views))
        views["comparison"]["tied"] = ["A", "B"]
        self.assertNotIn("推荐方案", render_report(views))
        summary, months, years = (list(csv.DictReader(StringIO(render_csv(views, table=table).decode())))
                                  for table in ("summary", "monthly", "cashflow"))
        self.assertEqual([row["name"] for row in summary], ["东区", "'=2+3"])
        self.assertEqual((len(months), months[0]["A.grid_kwh"], months[-1]["B.grid_kwh"]), (12, "10000", "5000"))
        self.assertEqual([row["A.net_cashflow"] for row in years], ["-100000", "59000"])
        with self.assertRaises(ValueError):
            render_csv(views, table="unknown")

    def test_partial_and_lead_traceability_rendering(self):
        lead = dict(model="JKM580N-72HL4-BDV", nominal_pos_m=0.4, nominal_neg_m=0.2, nominal_total_m=0.6,
                    usable_m=0.6, customizable=True, source="Jinko.pdf", basis="由型号资料标称引线推导")
        routing = dict(string_schedule=[], cable_segments=[], shared_tray={}, search_scope="屋面",
                       module_lead=lead, unverified_items=[])
        partial = dict(
            status="partial", study_status="partial", comparison_complete=False, objective="routing_lifecycle_npv",
            total_candidates=2, succeeded_count=1, failed_count=1, failed_candidates=["NoCapacity"],
            failed_details=[dict(name="NoCapacity", status="error", stage="routing", message="no capacity")],
            provisional_ranking=[dict(rank=1, name="东区", value=100.0)],
            recommendation_basis="比选未完成（成功 1/2，失败候选：NoCapacity）",
            warnings=["部分候选方案执行失败（NoCapacity）"],
        )
        routing_partial = dict(comparison_complete=False, study_years=25, candidates=[
            dict(name="东区", siting_mode="roof_room", useful_yield_kwh=1000, equipment_usd=450, cable_usd=40,
                 tray_usd=20, labor_usd=10, capex_usd=520, pv_opex_usd=100, total_lifecycle_cost_usd=620,
                 pv_energy_value_usd=720, lifecycle_net_value_usd=100, rank=1),
        ])
        views = build_views(study_id="Mix", runs=(dict(self.runs[0], routing=routing),),
                            comparison=partial, routing_comparison=routing_partial)
        report = render_report(views)
        for token in ("比选未完成", "NoCapacity", "no capacity", "已完成候选暂排", "暂排（比选未完成",
                      "组件引线口径", "+0.4 m / -0.2 m", "Jinko.pdf"):
            self.assertIn(token, report)
        self.assertNotIn("- 推荐方案", report)
        self.assertIn("NoCapacity", render_csv(views).decode())

    def test_member_names_and_archive_limits(self):
        for name in ("../escape", "evidence/./item", "evidence//item", "/absolute", "C:/drive", "x:stream",
                     "evidence/a.", "evidence/nul.bin", "evidence/Lpt¹", "evidence/a\rb", "evidence/a\u202eb",
                     "evidence/file/child", "EVIDENCE/FILE"):
            with self.subTest(member=name), self.assertRaises(ValueError):
                check_names(["evidence/file", name])
        for sizes in ({"study.json": 64 * 1024**2 + 1}, {"study.json": 1, "a": 512 * 1024**2},
                      {"study.json": 1, **dict.fromkeys(map(str, range(10000)), 0)}):
            with self.assertRaises(ValueError):
                check_sizes(sizes)

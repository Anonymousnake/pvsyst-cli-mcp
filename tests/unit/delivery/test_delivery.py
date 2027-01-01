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
from pvsyst_auto.delivery.views import _observations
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
        values = dict(EOutInv=10, E_User=8, EFrGrid=2, EDirUse=4, EBatCh=0, EBatDis=2.2, CL_Chrg=0.3, CL_InvB=0.2)
        values.update(E_Grid=3, EACOhmL=1)
        series = tuple(domain.IntervalSeries(k, "kWh", (0,), (v,)) for k, v in values.items())
        model = SimpleNamespace(spec=SimpleNamespace(ledger=SimpleNamespace(facts=())))
        execution = SimpleNamespace(model=model, output=SimpleNamespace(start_utc=0, cadence_seconds=3600))
        receipt = SimpleNamespace(execution=execution, readback=SimpleNamespace(series=series))
        observed = _observations(receipt, 10)
        self.assertEqual(observed["useful_yield_kwh"], 9)
        self.assertEqual((observed["self_consumption_ratio"], observed["autarky_ratio"]), (0.6, 0.75))
        self.assertEqual((observed["ac_energy_balance_kwh"], observed["ac_energy_balance_ok"]), (None, True))
        case = dict(energy_kwh=50, power_kw=25, strategy="tou_peak_shaving", economics=dict(incremental_npv=0),
                    energy_accounting=dict(charged_kwh=45, discharged_kwh=40))
        rows = (dict(self.runs[0], diagnostics=observed, bom=dict(module_count=123)),
                dict(name="西区", bess=dict(mode="sweep", candidates=[case])))
        report = render_report(build_views(runs=rows))
        for label in ("| 净上网电量 (kWh) | 3 | — |", "| 有效发电量 (kWh) | 9 | — |",
                      "## 储能与光储平衡", "0.3 | 0.2 | 60.00% | 75.00%", "储能初筛参考（非 PVsyst 原生校验推荐）",
                      "储能初筛 1", "| 容量 (kWh) | 功率 (kW) | 策略 | 充电 (kWh) | 放电 (kWh) | 增量 NPV |",
                      "| 50 | 25 | 分时削峰 | 45 | 40 | 0 |", "## 电气设备与线缆清单 (BOM)", "123"):
            self.assertIn(label, report)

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

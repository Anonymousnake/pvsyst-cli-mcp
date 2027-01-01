"""Read-only presentation of engineering inputs and results."""

import csv
from io import StringIO
import json
from types import SimpleNamespace
import unittest

from pvsyst_auto import domain
from pvsyst_auto.delivery import build_views, render_csv, render_report
from pvsyst_auto.delivery.archive import check_sizes
from pvsyst_auto.delivery.manifest import check_names
from pvsyst_auto.delivery.views import _observations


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
        plain = render_report(build_views(runs=self.runs))
        self.assertNotIn("储能与光储平衡", plain)
        self.assertNotIn("(BOM)", plain)
        values = dict(EOutInv=10, E_User=8, EFrGrid=2, EDirUse=4, EBatCh=0, EBatDis=1, CL_Chrg=0.3, CL_InvB=0.2)
        values.update(E_Grid=3, EACOhmL=1)
        series = tuple(domain.IntervalSeries(k, "kWh", (0,), (v,)) for k, v in values.items())
        model = SimpleNamespace(spec=SimpleNamespace(ledger=SimpleNamespace(facts=())))
        execution = SimpleNamespace(model=model, output=SimpleNamespace(start_utc=0, cadence_seconds=3600))
        receipt = SimpleNamespace(execution=execution, readback=SimpleNamespace(series=series))
        observed = _observations(receipt, 10)
        self.assertEqual((observed["self_consumption_ratio"], observed["autarky_ratio"]), (0.6, 0.75))
        self.assertEqual((observed["ac_energy_balance_kwh"], observed["ac_energy_balance_ok"]), (None, True))
        case = dict(energy_kwh=50, power_kw=25, strategy="tou_peak_shaving", economics=dict(incremental_npv=0),
                    energy_accounting=dict(charged_kwh=45, discharged_kwh=40))
        rows = (dict(self.runs[0], diagnostics=observed, bom=dict(module_count=123)),
                dict(name="西区", bess=dict(mode="sweep", candidates=[case])))
        report = render_report(build_views(runs=rows))
        for label in ("## 储能与光储平衡", "0.3 | 0.2 | 60.00% | 75.00%", "储能初筛参考（非 PVsyst 原生校验推荐）",
                      "储能初筛 1", "| 容量 (kWh) | 功率 (kW) | 策略 | 充电 (kWh) | 放电 (kWh) | 增量 NPV |",
                      "| 50 | 25 | 分时削峰 | 45 | 40 | 0 |", "## 电气设备与线缆清单 (BOM)", "123"):
            self.assertIn(label, report)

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

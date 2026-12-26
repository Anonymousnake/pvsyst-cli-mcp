"""Annual and monthly reports use the same literal, sanitized shard evidence."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from pvsyst_auto.contracts.reporting import ReportFinancialModel
from pvsyst_auto.contracts.sharded_delivery import ShardDeliveryIndex, ShardEntry
from pvsyst_auto.workflows._report_meter import build_meter_report_bundle
from pvsyst_auto.workflows._report_shards import build_shard_report_bundle
from pvsyst_auto.workflows.excel_report import publish_staged_report_files
from pvsyst_auto.workflows.report import generate_report
from tests.unit.workflows.test_report import _write_report_csv


def summary():
    return {"shard_count": 2, "total_dc_kw": 100, "total_modules": 200, "shards": [
        {"zone": "<script>", "project": "=SUM(1)", "variant": "VC0", "scope": "PV",
         "orientation_count": 2, "module_count": 120, "dc_kw": 60, "grid_energy_kwh": 750,
         "pr_percent": 80, "status": "completed", "csv": r"C:\private\east.csv"},
        {"zone": "West", "project": "P2", "module_count": 80, "dc_kw": 40, "grid_energy_kwh": 250,
         "manifest": "/private/run.json", "status": "completed"}]}


def index():
    a = ShardEntry("=SUM(1)", "VC0", "<script>", 2, 120, 60, 750, csv_member="private/east.csv")
    b = ShardEntry("P2", None, "West", None, 80, 40, 250, summary_member="private/run.json")
    return ShardDeliveryIndex("Plant", 2, 200, 100, 1000, True, shards=(a, b))


class ShardReportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_annual_reports(self):
        results = self.root / "Results"
        results.mkdir()
        csv = _write_report_csv(results / "annual.csv")
        for lang, data, title in (("en", summary(), "Multi-Zone Shard Breakdown"),
                                  ("zh", index().to_dict(), "多分区装机与发电汇总")):
            with self.subTest(lang=lang):
                meta = generate_report(workspace=self.root, scenarios=[{"label": "plant", "csv_name": csv.name,
                    "installed_dc_kw": 100}], title="Plant", output_name=f"{lang}.html",
                    excel_output_name=f"{lang}.xlsx", language=lang, sharding_summary=data)
                z = meta["zone_breakdown"]
                self.assertFalse(meta["zone_breakdown_reconciled"])  # primary CSV is not 1000 kWh
                self.assertTrue(any("Annual yield" in w and "mismatch" in w for w in meta["warnings"]))
                self.assertEqual(z["rows"][0]["csv"], "east.csv")
                self.assertEqual(z["rows"][1]["manifest"], "run.json")
                self.assertEqual([r["share_pct"] for r in z["rows"]], [75, 25])
                self.assertNotIn("private", json.dumps(z))
                doc = Path(meta["report_path"]).read_text(encoding="utf-8")
                section = doc[doc.index(title):].split("</section>", 1)[0]
                for s in ("&lt;script&gt;", "=SUM(1)", "75.0", "250.0", "1000.0"):
                    self.assertIn(s, section)
                self.assertNotIn("<script>", section)
                self.assertNotIn("private", section)
                wb = load_workbook(meta["excel_report_path"])
                try:
                    self.assertIn("Zone_Breakdown", meta["excel_sheets"])
                    ws = wb["Zone_Breakdown"]
                    self.assertEqual([c.value for c in ws[3]],
                        ["<script>", "=SUM(1)", "VC0", 120, 60, 750, 75, "completed"])
                    self.assertEqual([c.value for c in ws[5]][3:7], [200, 100, 1000, 100])
                    self.assertFalse(any(c.data_type == "f" or "private" in str(c.value) for row in ws for c in row))
                finally:
                    wb.close()

    def test_reconciliation_and_coverage(self):
        for data in (summary(), index(), index().to_dict()):
            bundle = build_shard_report_bundle(data, primary_dc_kw=100, primary_annual_kwh=1000)
            self.assertTrue(bundle.reconciled, bundle.reconciliation_warnings)
        bundle = build_shard_report_bundle(summary(), primary_dc_kw=99, primary_annual_kwh=1100)
        self.assertEqual(len(bundle.reconciliation_warnings), 2)
        self.assertFalse(bundle.reconciled)
        data = summary()
        del data["shards"][1]["grid_energy_kwh"]
        bundle = build_shard_report_bundle(data, primary_annual_kwh=750)
        self.assertFalse(bundle.reconciled)
        self.assertIsNone(bundle.total_annual_e_grid_kwh)
        self.assertIsNone(bundle.rows[0].share_pct)
        data["shard_count"] = 3
        self.assertIsNone(build_shard_report_bundle(data).total_installed_dc_kw)

    def test_tolerance_boundaries_and_missing_totals(self):
        for dc, energy, ref_dc, ref_energy, expected in (
                (0.95, 9, 1, 10, True), (0.949, 9, 1, 10, False),
                (100.5, 1010, 100, 1000, True), (100.501, 1010, 100, 1000, False),
                (100.5, 1010.001, 100, 1000, False)):
            data = {"shards": [{"dc_kw": dc, "grid_energy_kwh": energy}]}
            with self.subTest(dc=dc, energy=energy):
                bundle = build_shard_report_bundle(data, primary_dc_kw=ref_dc, primary_annual_kwh=ref_energy)
                self.assertEqual(bundle.reconciled, expected)
                self.assertFalse(build_shard_report_bundle(data).reconciled)
        self.assertFalse(build_shard_report_bundle(index().to_dict() | {"reconciled": False}).reconciled)

    def test_literal_labels_and_detached_snapshots(self):
        data = summary()
        data["shards"][1].update(zone="<script>text</script>", project="C:/private/safe",
                                 status="see /private/run.json")
        bundle = build_shard_report_bundle(data)
        projection = bundle.to_dict()
        self.assertEqual(projection["rows"][1]["zone_name"], "<script>text</script>")
        self.assertEqual(projection["rows"][1]["status"], "run.json")
        self.assertEqual(projection["rows"][1]["project"], "safe")
        projection["rows"][1]["project"] = data["shards"][1]["project"] = "changed"
        self.assertEqual(bundle.rows[1].project, "safe")

    def test_monthly_and_legacy(self):
        kwargs = dict(title="PV", language="en", primary={}, parsed_scenarios=[], econ_result=None,
                      financial=None, financial_model=ReportFinancialModel(is_monthly_calendar=True))
        meter = build_meter_report_bundle(meter_comparison={"meter_scope": {"kind": "ac_meter", "id": "M1"},
                                                             "matched_intervals": 2})
        for name, options, extra in (
            ("legacy", {}, set()), ("field", {"meter_bundle": meter}, {"Meter_Validation"}),
            ("zones", {"shard_bundle": build_shard_report_bundle(index())}, {"Zone_Breakdown"}),
        ):
            out = self.root / f"{name}.xlsx"
            meta = publish_staged_report_files(html_doc="PV", html_path=out.with_suffix(".html"), excel_path=out,
                                               overwrite=False, excel_kwargs=kwargs, **options)
            wb = load_workbook(out)
            try:
                self.assertEqual(meta["excel_sheets"], wb.sheetnames)
                self.assertIn("Monthly_Schedule", wb.sheetnames)
                self.assertEqual({"Zone_Breakdown", "Meter_Validation"}.intersection(wb.sheetnames), extra)
            finally:
                wb.close()

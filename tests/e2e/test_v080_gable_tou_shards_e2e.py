"""Opt-in live Windows PVsystCLI 8.1.7 E2E acceptance for v0.80.0 gable auto-layout, phased monthly TOU, and sharded delivery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


class RealV080GableTouShardsE2E(unittest.TestCase):
    _restore_inis = workflows.RealMcpServerWorkflowsE2E._restore_inis

    def setUp(self):
        setup = workflows.RealMcpServerWorkflowsE2E.setUp
        if os.getenv("PVSYST_CLI") and not (os.getenv("PVSYST_E2E_CLI") or os.getenv("PVSYST_CONTRACT_CLI")):
            with patch.dict(os.environ, PVSYST_E2E_CLI=os.environ["PVSYST_CLI"]):
                setup(self)
        else:
            setup(self)

        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        runtime = Runtime(ServerConfig(
            cli_path=self.cli, workspace=self.ws,
            builtin_components=self.dataro / "ComposPV",
        ))
        self.addCleanup(current_runtime.reset, current_runtime.set(runtime))
        self.client = runtime.client()

    def _seed_pan_ond(self) -> tuple[str, str]:
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet

        pan_txt = synthesize_pan_from_datasheet(
            manufacturer="E2E", model="Mod550V80", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V80", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v080.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v080.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v080.PAN", "Inv50_v080.OND"

    def test_v080_gable_roof_and_phased_monthly_tou_report_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_evaluate_economics, pvsyst_generate_report
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.schemas_economics import (
            EconomicsCalendarConfig,
            EconomicsFinancialConfig,
            EconomicsScenarioInput,
            EconomicsTariffConfig,
            EconomicsTariffPhase,
            EconomicsTouPeriod,
            ReportScenarioInput,
        )
        from pvsyst_auto.api.simulation import pvsyst_run_house_task

        pan_name, ond_name = self._seed_pan_ond()
        # 1. Two-face East-West gable roof auto_layout (ridge along Y at x=16, eave_height=6m, tilt=15 deg)
        house_spec = HouseTaskRequest(
            new_project="V080Gable.PRJ",
            variant_name="V080 E-W Gable",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name=pan_name,
            ond_name=ond_name,
            shading_mode="module_layout",
            report_pdf=False,
            auto_layout={
                "mode": "roof_flush",
                "gable_ridge_axis": "y",
                "planes": [
                    {
                        "name": "EastSlope",
                        "roof_polygon": [[16.0, 0.0], [32.0, 0.0], [32.0, 24.0], [16.0, 24.0]],
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": -90.0,
                        "setback_m": 0.5,
                    },
                    {
                        "name": "WestSlope",
                        "roof_polygon": [[0.0, 0.0], [16.0, 0.0], [16.0, 24.0], [0.0, 24.0]],
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": 90.0,
                        "setback_m": 0.5,
                    },
                ],
                "orientation": "landscape",
                "modules_per_string": 10,
            },
        )
        done = pvsyst_run_house_task(spec=house_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertTrue(done.get("native_consumption_verified"), done)
        summary = done.get("auto_layout_summary") or {}
        self.assertTrue(summary.get("gable"), summary)
        self.assertEqual(summary.get("plane_count"), 2)
        self.assertGreater(summary.get("total_modules", 0), 20)
        csv_name = Path(done["artifacts"]["csv"]).name
        manifest_name = Path(done["artifacts"]["manifest"]).name
        dc_kw = float(summary["installed_dc_kw"])

        # 2. Phased monthly calendar: Phase 1 FiT -> Phase 2 Pure-PV TOU on the real simulated hourly CSV
        calendar = EconomicsCalendarConfig(
            commissioning_month="2026-01",
            end_month="2035-12",
            phases=[
                EconomicsTariffPhase(
                    label="Phase1_FiT",
                    through="2028-12",
                    mode="feed_in",
                    feed_in_tariff=0.18,
                ),
                EconomicsTariffPhase(
                    label="Phase2_TOU",
                    mode="tou",
                    self_consumption_ratio=0.75,
                    import_tariff=0.14,
                    feed_in_tariff=0.06,
                    tou_periods=[
                        EconomicsTouPeriod(
                            name="Peak",
                            hours=[10, 11, 12, 13, 14, 15, 16, 17],
                            day_type="weekday",
                            import_rate=0.30,
                            export_rate=0.08,
                        ),
                        EconomicsTouPeriod(
                            name="OffPeak",
                            hours=[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 18, 19, 20, 21, 22, 23],
                            day_type="all",
                            import_rate=0.12,
                            export_rate=0.05,
                        ),
                    ],
                ),
            ],
        )
        fin = EconomicsFinancialConfig(
            currency="USD",
            capex_per_kw=950.0,
            discount_rate_pct=6.0,
            project_life_years=10,
        )
        econ = pvsyst_evaluate_economics(
            scenarios=[EconomicsScenarioInput(label="GablePV", csv_name=csv_name, installed_dc_kw=dc_kw)],
            financial=fin,
            tariff=EconomicsTariffConfig(mode="feed_in", feed_in_tariff=0.10),
            calendar=calendar,
        )
        sc0 = econ["scenarios"][0]
        self.assertEqual(sc0["evaluation_scope"], "annual_projection", sc0)
        subs = sc0["financials"]["calendar_summary"]["phase_breakdown"]
        self.assertEqual([p["mode"] for p in subs], ["feed_in", "tou"])
        tou_sub = subs[1]
        self.assertTrue(tou_sub.get("tou_period_summary"), tou_sub)
        self.assertGreater(tou_sub["gross_benefit"], 0.0)

        # 3. HTML + Excel report parity for phased monthly TOU
        rep = pvsyst_generate_report(
            title="V080 Gable + Phased TOU",
            output_name="v080_gable_tou.html",
            excel_output_name="v080_gable_tou.xlsx",
            language="en",
            house_run_manifest=manifest_name,
            scenarios=[ReportScenarioInput(label="GablePV", csv_name=csv_name, installed_dc_kw=dc_kw, house_run_manifest=manifest_name)],
            financial=fin,
            tariff=EconomicsTariffConfig(mode="feed_in", feed_in_tariff=0.10),
            calendar=calendar,
        )
        self.assertEqual(rep["status"], "generated", rep)
        html_doc = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertIn("Phase2_TOU", html_doc)
        self.assertIn("Peak", html_doc)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        try:
            self.assertIn("Phase_Subtotals", wb.sheetnames)
            self.assertIn("TOU_Periods", wb.sheetnames)
        finally:
            wb.close()

    def test_v080_two_zone_sharded_simulation_and_delivery_zip_e2e(self):
        from pvsyst_auto.api.schemas import SingleDesignRequest
        from pvsyst_auto.api.simulation import pvsyst_simulate_design

        pan_name, ond_name = self._seed_pan_ond()
        req = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "V080Sharded.PRJ",
            "year": 1990,
            "sizing_mode": "auto_from_components",
            "variant_policy": "independent",
            "delivery_zip": "v080_shards_delivery.zip",
            "module": {"file_name": pan_name},
            "inverter": {"file_name": ond_name},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "zones": [
                {
                    "name": "SouthZone",
                    "scope": "ground_sheds",
                    "target_dc_kw": 110.0,
                    "tilt": 25.0,
                    "azimuth": 0.0,
                    "ground_layout": {"pitch_m": 7.5, "module_rows": 2, "module_orientation": "portrait"},
                },
                {
                    "name": "EastZone",
                    "scope": "ground_sheds",
                    "target_dc_kw": 110.0,
                    "tilt": 18.0,
                    "azimuth": -45.0,
                    "ground_layout": {"pitch_m": 6.5, "module_rows": 2, "module_orientation": "portrait"},
                },
            ],
        })
        res = pvsyst_simulate_design(spec=req, dry_run=False, verbose=True)
        self.assertIn(res.get("status"), ("completed", "needs_review"), res)
        delivery = res.get("engineering_delivery") or res.get("delivery") or {}
        self.assertIn(delivery.get("status"), ("created", "partial"), delivery)
        zip_path = self.ws / delivery["artifact"]
        self.assertTrue(zip_path.is_file(), zip_path)
        with ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("shards/index.json", names)
            self.assertIn("shards/OVERVIEW.md", names)
            self.assertIn("SHA256SUMS", names)
            idx = json.loads(zf.read("shards/index.json").decode("utf-8"))
            self.assertEqual(idx["shard_count"], 2)
            self.assertTrue(idx["reconciled"], idx)
            self.assertGreater(idx["total_installed_dc_kw"] or 0.0, 150.0)


if __name__ == "__main__":
    unittest.main()

"""Opt-in live Windows PVsystCLI E2E acceptance for v0.81.0 gable selector, monthly risk feasibility, and sharded report breakdown."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


class RealV081GableSelectorAndMonthlyRiskE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V81", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V81", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v081.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v081.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v081.PAN", "Inv50_v081.OND"

    def test_v081_gable_selector_and_monthly_risk_feasibility_e2e(self):
        from pvsyst_auto.api.engineering import (
            FeasibilityStudyRequest,
            pvsyst_compare_design_options,
            pvsyst_run_feasibility_study,
        )
        from pvsyst_auto.api.schemas_design import DesignOptionsRequest
        from pvsyst_auto.api.schemas_economics import (
            EconomicsCalendarConfig,
            EconomicsFinancialConfig,
            EconomicsSensitivityConfig,
            EconomicsTariffConfig,
            EconomicsTariffPhase,
            EconomicsTouPeriod,
            P50P90Spec,
        )

        pan_name, ond_name = self._seed_pan_ond()
        # 1. Compare gable roof option through pvsyst_compare_design_options
        cmp_spec = DesignOptionsRequest(
            project_prefix="V081GableSel",
            year=1990,
            architectures=["roof_flush"],
            include_density_variants=False,
            site={
                "gable_ridge_axis": "y",
                "planes": [
                    {
                        "name": "EastSlope",
                        "roof_polygon": [[16.0, 0.0], [32.0, 0.0], [32.0, 24.0], [16.0, 24.0]],
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": -90.0,
                    },
                    {
                        "name": "WestSlope",
                        "roof_polygon": [[0.0, 0.0], [16.0, 0.0], [16.0, 24.0], [0.0, 24.0]],
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": 90.0,
                    },
                ],
                "setback_m": 0.5,
            },
            module={"file_name": pan_name},
            inverter={"file_name": ond_name},
            weather={"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            financial={"currency": "USD", "capex_per_kw": 950.0, "discount_rate_pct": 6.0},
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.22, "feed_in_tariff": 0.08},
            rank_by="npv",
        )
        cmp_res = pvsyst_compare_design_options(spec=cmp_spec, dry_run=False, confirm=True)
        self.assertIn(cmp_res.get("status"), ("completed", "needs_review"), cmp_res)
        cands = cmp_res.get("candidates") or []
        self.assertGreaterEqual(len(cands), 1, cmp_res)
        c0 = cands[0]
        self.assertTrue(c0.get("gable"), c0)
        self.assertEqual(len(c0.get("orientations") or ()), 2, c0)

        # Find the completed house run manifest produced by the selector candidate
        manifests = sorted((self.ws / "Results").glob("*_house_task.json"))
        self.assertTrue(manifests, "Expected house_task.json manifest from gable selector candidate")
        manifest_name = manifests[0].name

        # 2. One-shot feasibility study with house_run_manifest + phased monthly TOU + sensitivity + P50/P90 + meter_comparison
        feas_spec = FeasibilityStudyRequest(
            study_name="V081MonthlyRisk",
            house_run_manifest=manifest_name,
            financial=EconomicsFinancialConfig(
                currency="USD",
                capex_per_kw=950.0,
                discount_rate_pct=6.0,
                project_life_years=10,
            ),
            tariff=EconomicsTariffConfig(mode="feed_in", feed_in_tariff=0.10),
            calendar=EconomicsCalendarConfig(
                commissioning_month="2026-01",
                end_month="2035-12",
                phases=[
                    EconomicsTariffPhase(label="Early_FiT", through="2028-12", mode="feed_in", feed_in_tariff=0.18),
                    EconomicsTariffPhase(
                        label="Later_TOU",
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
            ),
            sensitivity=EconomicsSensitivityConfig(factors=["capex", "yield", "tariff", "degradation"], variation_pct=15.0),
            p50_p90=P50P90Spec(meteo_annual_variab_pct=3.5, pv_model_variab_pct=2.5),
            meter_comparison={
                "status": "assessed",
                "meter_scope": {"kind": "ac_meter", "id": "GABLE_M01"},
                "matched_intervals": 8400,
                "expected_intervals": 8760,
                "coverage_pct": 95.89,
                "signed_bias_pct": -1.1,
                "nrmse_pct": 3.8,
                "excluded_intervals": 360,
            },
            report={
                "output_name": "v081_feas_monthly_risk.html",
                "excel_output_name": "v081_feas_monthly_risk.xlsx",
                "language": "en",
            },
        )
        feas = pvsyst_run_feasibility_study(spec=feas_spec, dry_run=False, confirm=True)
        self.assertIn(feas.get("status"), ("completed", "needs_review"), feas)
        econ_sc = (feas.get("economics") or {}).get("scenarios", [{}])[0]
        self.assertIsNotNone(econ_sc.get("sensitivity"), econ_sc)
        self.assertIsNotNone(econ_sc.get("p50_p90"), econ_sc)
        rep = feas.get("report") or {}
        self.assertTrue(Path(rep["report_path"]).is_file(), rep)
        html_doc = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertIn("GABLE_M01", html_doc)
        self.assertIn("Later_TOU", html_doc)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        try:
            for sheet in ("Phase_Subtotals", "TOU_Periods", "Sensitivity", "P50_P90", "Meter_Validation"):
                self.assertIn(sheet, wb.sheetnames)
        finally:
            wb.close()

    def test_v081_sharded_zone_breakdown_report_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_generate_report
        from pvsyst_auto.api.schemas import SingleDesignRequest
        from pvsyst_auto.api.schemas_economics import ReportScenarioInput
        from pvsyst_auto.api.simulation import pvsyst_simulate_design

        pan_name, ond_name = self._seed_pan_ond()
        req = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "V081ShardedRep.PRJ",
            "year": 1990,
            "sizing_mode": "auto_from_components",
            "variant_policy": "independent",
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
        sim = pvsyst_simulate_design(spec=req, dry_run=False, verbose=True)
        self.assertIn(sim.get("status"), ("completed", "needs_review"), sim)
        merged_csv = Path(sim["artifacts"]["merged_csv"]).name
        summary = sim["sharding_summary"]

        rep = pvsyst_generate_report(
            title="V081 Sharded Zone Report",
            output_name="v081_zones.html",
            excel_output_name="v081_zones.xlsx",
            language="en",
            scenarios=[ReportScenarioInput(label="PlantMerged", csv_name=merged_csv, installed_dc_kw=float(summary["total_dc_kw"]))],
            sharding_summary=summary,
        )
        self.assertEqual(rep["status"], "generated", rep)
        self.assertTrue(rep.get("zone_breakdown_reconciled"), rep)
        html_doc = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertIn("SouthZone", html_doc)
        self.assertIn("EastZone", html_doc)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        try:
            self.assertIn("Zone_Breakdown", wb.sheetnames)
        finally:
            wb.close()


if __name__ == "__main__":
    unittest.main()

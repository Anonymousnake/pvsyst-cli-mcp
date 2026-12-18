"""Opt-in live Windows PVsystCLI 8.1.7 E2E acceptance for v0.79.0 decision gating, background comparison, and roof feasibility handover."""
from __future__ import annotations

import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _poll_until_done(poll_fn, job_id: str, *, timeout_s: float = 300.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        last = poll_fn(job_id)
        status = last.get("job_status") or last.get("status")
        if status in ("completed", "failed", "needs_attention"):
            return last
        time.sleep(0.5)
    raise TimeoutError(f"Background job {job_id} did not finish within {timeout_s}s; last={last}")


class RealV079DecisionAndHandoverE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V79", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv30V79", pnom_ac_kw=30.0, pmax_ac_kw=30.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=3, nb_inputs=6, idc_max_a=90.0, effic_max_pct=98.4, effic_euro_pct=98.0,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v079.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv30_v079.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v079.PAN", "Inv30_v079.OND"

    def test_v079_background_multiplane_roof_comparison_with_evidence_gate_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_compare_design_options
        from pvsyst_auto.api.schemas_design import DesignOptionsRequest

        pan_name, ond_name = self._seed_pan_ond()
        spec = DesignOptionsRequest(
            project_prefix="V079RoofCmp",
            year=1990,
            architectures=["roof_flat_tilted", "roof_flat_dome"],
            include_density_variants=False,
            site={
                "planes": [
                    {
                        "name": "HighSouth",
                        "roof_polygon": [[0, 0], [30, 0], [30, 10], [0, 10]],
                        "eave_height_m": 12.0,
                        "parapet_height_m": 0.4,
                    },
                    {
                        "name": "LowNorth",
                        "roof_polygon": [[0, 11], [30, 11], [30, 26], [0, 26]],
                        "eave_height_m": 4.0,
                        "parapet_height_m": 0.3,
                    },
                ],
                "setback_m": 0.6,
            },
            module={"file_name": pan_name},
            inverter={"file_name": ond_name},
            weather={"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            financial={"currency": "USD", "capex_per_kw": 950.0, "discount_rate_pct": 6.0},
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.22, "feed_in_tariff": 0.08},
            rank_by="npv",
        )
        bg = pvsyst_compare_design_options(spec=spec, dry_run=False, confirm=True, background=True)
        self.assertTrue(bg.get("background"), bg)
        done = _poll_until_done(lambda jid: pvsyst_compare_design_options(job_id=jid), bg["job_id"])
        self.assertEqual(done["job_status"], "completed", done)
        res = done["result"]
        self.assertIn(res.get("status"), ("completed", "needs_review"), res)
        self.assertGreaterEqual(len(res.get("comparison_table") or ()), 1, res)
        self.assertIn("evidence_gate", res)
        self.assertIn("recommended_design", res)

    def test_v079_house_manifest_feasibility_and_meter_report_e2e(self):
        from pvsyst_auto.api.engineering import (
            FeasibilityStudyRequest,
            pvsyst_generate_report,
            pvsyst_run_feasibility_study,
        )
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.schemas_economics import ReportScenarioInput
        from pvsyst_auto.api.simulation import pvsyst_run_house_task

        pan_name, ond_name = self._seed_pan_ond()
        house_spec = HouseTaskRequest(
            new_project="V079HouseFeas.PRJ",
            variant_name="V079 Roof Feasibility",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name=pan_name,
            ond_name=ond_name,
            shading_mode="module_layout",
            report_pdf=False,
            auto_layout={
                "mode": "roof_flat_tilted",
                "roof": {"roof_polygon": [[0, 0], [36, 0], [36, 22], [0, 22]], "eave_height_m": 6.0},
                "orientation": "landscape",
                "tilt_deg": 12.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.4,
                "modules_per_string": 10,
                "target_dc_kw": 33.0,
            },
        )
        done = pvsyst_run_house_task(spec=house_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        manifest_name = Path(done["artifacts"]["manifest"]).name
        csv_name = Path(done["artifacts"]["csv"]).name

        # 1. One-shot feasibility study bound directly to the verified house_run_manifest
        feas_spec = FeasibilityStudyRequest(
            study_name="V079RoofStudy",
            house_run_manifest=manifest_name,
            bess_sizing={
                "bess_kwh_values": [0.0, 30.0],
                "pcs_kw_values": [15.0],
                "strategies": ["self_consumption"],
            },
            financial={
                "currency": "USD",
                "capex_per_kw": 950.0,
                "battery_capex_per_kwh": 260.0,
                "discount_rate_pct": 6.0,
            },
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.24, "feed_in_tariff": 0.07},
            report={"output_name": "v079_roof_feas.html", "language": "en"},
        )
        feas = pvsyst_run_feasibility_study(spec=feas_spec, dry_run=False, confirm=True)
        self.assertIn(feas.get("status"), ("completed", "needs_review"), feas)
        self.assertIn("house_run_binding", feas)
        self.assertIsNotNone(feas.get("bess_optimization"))
        self.assertTrue(Path(feas["report"]["report_path"]).is_file())

        # 2. Direct report with measured meter_comparison + meter_settlement (HTML + Excel Meter_Validation)
        rep = pvsyst_generate_report(
            title="V079 Meter Validation Report",
            output_name="v079_meter_report.html",
            excel_output_name="v079_meter_report.xlsx",
            language="en",
            house_run_manifest=manifest_name,
            scenarios=[ReportScenarioInput(label="Roof33kW", csv_name=csv_name, house_run_manifest=manifest_name)],
            meter_comparison={
                "status": "assessed",
                "meter_scope": {"kind": "ac_meter", "id": "POC_M01"},
                "matched_intervals": 8500,
                "expected_intervals": 8760,
                "coverage_pct": 97.03,
                "signed_bias_pct": -1.4,
                "nrmse_pct": 4.2,
                "excluded_intervals": 260,
                "seasonal_bias": [
                    {"season": "Winter", "signed_bias_pct": -2.1, "matched_intervals": 2100},
                    {"season": "Summer", "signed_bias_pct": -0.8, "matched_intervals": 2200},
                ],
            },
            meter_settlement={
                "status": "assessed",
                "meter_id": "POC_M01",
                "tariff_version": "TOU-2026",
                "currency": "USD",
                "cycles": 12,
                "baseline_bill_total": 42000.0,
                "solar_bill_total": 29500.0,
                "storage_bill_total": 25800.0,
                "annual_savings": 16200.0,
                "peak_demand_before_kw": 120.0,
                "peak_demand_after_kw": 96.0,
            },
        )
        self.assertEqual(rep["status"], "generated", rep)
        self.assertTrue(rep.get("has_meter_validation"))
        self.assertEqual(rep.get("meter_validation_status"), "assessed")
        html_doc = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertIn("POC_M01", html_doc)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        self.assertIn("Meter_Validation", wb.sheetnames)


if __name__ == "__main__":
    unittest.main()

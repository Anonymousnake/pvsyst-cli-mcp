"""Opt-in live Windows PVsystCLI 8.1.7 E2E acceptance for v0.77.0 engineering contracts."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


_MULTI_BIN_PAN_TEXT = """
SolarTech Pro Bifacial Datasheet
Electrical Characteristics at STC (AM1.5, 1000 W/m2, 25 C)
Model                        | ST-575N | ST-580N | ST-585N
Maximum Power (Pmax)         | 575 W   | 580 W   | 585 W
Maximum Power Voltage (Vmp)  | 42.1 V  | 42.3 V  | 42.5 V
Maximum Power Current (Imp)  | 13.66 A | 13.71 A | 13.76 A
Open-Circuit Voltage (Voc)   | 50.8 V  | 51.0 V  | 51.2 V
Short-Circuit Current (Isc)  | 14.35 A | 14.40 A | 14.45 A
Maximum System Voltage       | 1500 V (IEC) / 1000 V (UL)
Temperature Coefficient of Pmax: -0.30 %/C
Temperature Coefficient of Voc: -0.25 %/C
Temperature Coefficient of Isc: +0.045 %/C
Bifaciality: 80 %
Dimensions: 2278 x 1134 x 30 mm
Weight: 31.5 kg
Cells: 144 half-cut N-type TOPCon cells
"""


class RealV077EngineeringE2E(unittest.TestCase):
    _restore_inis = workflows.RealMcpServerWorkflowsE2E._restore_inis

    def setUp(self):
        setup = workflows.RealMcpServerWorkflowsE2E.setUp
        if os.getenv("PVSYST_CLI") and not (os.getenv("PVSYST_E2E_CLI") or os.getenv("PVSYST_CONTRACT_CLI")):
            with patch.dict(os.environ, PVSYST_E2E_CLI=os.environ["PVSYST_CLI"]):
                setup(self)
        else:
            setup(self)

        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        runtime = Runtime(ServerConfig(cli_path=self.cli, workspace=self.ws,
                                       builtin_components=self.dataro / "ComposPV"))
        self.addCleanup(current_runtime.reset, current_runtime.set(runtime))
        self.client = runtime.client()

    def test_v077_multi_bin_pan_house_electrical_basis_and_phased_report_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_generate_report
        from pvsyst_auto.api.projects import pvsyst_build_sourced_component, pvsyst_list_components
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet

        # 1. Build multi-bin PAN (selecting middle/non-first 585W column) + verify IEC/UL catalog separation
        built = pvsyst_build_sourced_component(
            component_type="PAN",
            new_name="ST_585N_E2E.PAN",
            manufacturer="SolarTech",
            model="ST-585N",
            datasheet_text=_MULTI_BIN_PAN_TEXT,
            acknowledge_inherited_model=True,
            dry_run=False,
        )
        self.assertTrue(built["component_created"], built)
        self.assertEqual(built["stage"], "created", built)
        self.assertEqual(built["datasheet_extraction"]["selected_model_column"], 2)
        self.assertAlmostEqual(float(built["requested_fields"]["PNom"]), 585.0, delta=0.5)

        iec_list = pvsyst_list_components("PAN", library="workspace", query="ST_585N", min_system_voltage_v=1500, voltage_standard="IEC")
        self.assertEqual(len(iec_list["items"]), 1)

        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Roof20", pnom_ac_kw=20.0, pmax_ac_kw=20.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=2, nb_inputs=4, idc_max_a=50.0, effic_max_pct=98.2, effic_euro_pct=97.8,
        )[0]
        ond_dir = self.ws / "ComposPV" / "Inverters"
        ond_dir.mkdir(parents=True, exist_ok=True)
        (ond_dir / "Roof20.OND").write_text(ond_txt, encoding="utf-8")

        # 2. Run real PVsystCLI 8.1.7 house task with explicit electrical_basis temperatures
        spec = HouseTaskRequest(
            new_project="V077House.PRJ",
            variant_name="V077 E2E Roof",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name="ST_585N_E2E.PAN",
            ond_name="Roof20.OND",
            shading_mode="linear",
            report_pdf=False,
            electrical_basis={
                "voltage_standard": "IEC",
                "min_ambient_temp_c": -12.0,
                "winter_oper_temp_c": 2.0,
                "summer_oper_temp_c": 62.0,
            },
            auto_layout={
                "mode": "roof_flat_tilted",
                "roof": {"roof_polygon": [[0, 0], [36, 0], [36, 22], [0, 22]], "eave_height_m": 4.0},
                "orientation": "landscape",
                "tilt_deg": 12.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.4,
                "modules_per_string": 12,
                "target_dc_kw": 14.04,
            },
        )
        done = pvsyst_run_house_task(spec=spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertTrue(done["native_consumption_verified"])
        # Verify persisted PRJ wrote our exact whole-degree electrical_basis temperatures
        prj_text = (self.ws / "Projects" / "V077House.PRJ").read_text(encoding="utf-8-sig")
        self.assertIn("DesignTempMin=-12", prj_text)
        # Verify multi-component inventory recorded both PAN & OND
        inv = done.get("component_inventory") or {}
        self.assertEqual(len(inv.get("assets") or ()), 2)

        # 3. Generate phased monthly calendar HTML + Excel report directly from real native CSV
        from pvsyst_auto.api.schemas_economics import (
            EconomicsCalendarConfig,
            EconomicsFinancialConfig,
            ReportScenarioInput,
        )
        csv_name = Path(done["artifacts"]["csv"]).name
        rep = pvsyst_generate_report(
            title="V077 Live E2E Phased Report",
            output_name="v077_live.html",
            excel_output_name="v077_live.xlsx",
            language="en",
            scenarios=[
                ReportScenarioInput(
                    label="Roof_14kW", csv_name=csv_name, installed_dc_kw=14.04,
                    capex_total=120000.0, reference_ghi_kwh_m2=1300.0,
                ),
            ],
            financial=EconomicsFinancialConfig(
                currency="HKD", discount_rate_pct=6.0, opex_per_kw_year=100.0, upfront_opex=3000.0,
            ),
            calendar=EconomicsCalendarConfig(
                commissioning_month="2026-07",
                end_month="2036-06",
                discounting="month_end",
                phases=[
                    {"label": "FiT", "through": "2033-12", "mode": "feed_in", "feed_in_tariff": 3.0},
                    {"label": "PostFiT", "mode": "self_consumption_flat", "import_tariff": 1.6, "feed_in_tariff": 0.4, "self_consumption_ratio": 0.75},
                ],
            ),
        )
        self.assertTrue(rep["is_monthly_calendar"])
        html_doc = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertIn("FiT", html_doc)
        self.assertIn("-123000", html_doc)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        self.assertEqual(wb.sheetnames, ["Monthly_Schedule", "Phase_Subtotals", "Break_Even", "Scenario_Compare"])


if __name__ == "__main__":
    unittest.main()

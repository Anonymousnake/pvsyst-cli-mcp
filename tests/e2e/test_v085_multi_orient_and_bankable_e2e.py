"""Opt-in live Windows PVsystCLI E2E acceptance for v0.85.0:
1) 3-orientation asymmetric multi-plane DXF roof (South + East + West) -> native PVsystCLI.exe simulation;
2) Bankable monthly phased calendar economics (VAT + CIT + Financing + Demand-vs-Capacity compare);
3) Bilingual HTML + static Excel Debt_And_Tax/Load_Self_Consumption + redacted delivery audit ledger.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _lwpolyline_dxf(layer: str, points: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1"]
    for x, y in points:
        lines.extend(["10", f"{x:.4f}", "20", f"{y:.4f}"])
    return "\n".join(lines)


def _write_three_orient_dxf(path: Path) -> None:
    """Three separate non-overlapping roof wings facing South, East, and West."""
    entities = "\n".join([
        _lwpolyline_dxf("ROOF_SOUTH", [(0.0, 0.0), (20.0, 0.0), (20.0, 14.0), (0.0, 14.0)]),
        _lwpolyline_dxf("ROOF_EAST", [(24.0, 0.0), (38.0, 0.0), (38.0, 18.0), (24.0, 18.0)]),
        _lwpolyline_dxf("ROOF_WEST", [(-18.0, 0.0), (-4.0, 0.0), (-4.0, 18.0), (-18.0, 18.0)]),
        _lwpolyline_dxf("OBS_HVAC", [(8.0, 6.0), (11.0, 6.0), (11.0, 8.0), (8.0, 8.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


def _write_8760_load_csv(path: Path) -> None:
    """Write a simple 8760-hour industrial facility load CSV (kW) with daytime peaks."""
    lines = ["hour,load_kw"]
    for h in range(8760):
        hod = h % 24
        kw = 180.0 if 9 <= hod <= 18 else 65.0
        lines.append(f"{h + 1},{kw:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RealV085MultiOrientAndBankableE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V85", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V85", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v085.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v085.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v085.PAN", "Inv50_v085.OND"

    def test_v085_three_orientation_roof_and_bankable_calendar_e2e(self):
        from pvsyst_auto.api.context import variant_store
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.engineering.economics import evaluate_economics
        from pvsyst_auto.workflows.engineering_delivery import build_delivery
        from pvsyst_auto.workflows.report import generate_report

        pan_name, ond_name = self._seed_pan_ond()
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        _write_three_orient_dxf(user_data / "v085_three_orient.dxf")
        _write_8760_load_csv(user_data / "v085_load_8760.csv")

        house_spec = HouseTaskRequest(
            new_project="V085TriOrient.PRJ",
            variant_name="V085 3-Orient Asymmetric Roof",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name=pan_name,
            ond_name=ond_name,
            shading_mode="module_layout",
            report_pdf=False,
            auto_layout={
                "mode": "roof_flush",
                "dxf_name": "v085_three_orient.dxf",
                "dxf_layers": {"obstacles": "OBS_HVAC"},
                "planes": [
                    {
                        "name": "SouthWing",
                        "dxf_layer": "ROOF_SOUTH",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 18.0,
                        "roof_azimuth_deg": 0.0,
                        "setback_m": 0.5,
                    },
                    {
                        "name": "EastWing",
                        "dxf_layer": "ROOF_EAST",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 12.0,
                        "roof_azimuth_deg": -90.0,
                        "setback_m": 0.5,
                    },
                    {
                        "name": "WestWing",
                        "dxf_layer": "ROOF_WEST",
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
        self.assertTrue(summary.get("multi_orientation"), summary)
        self.assertEqual(summary.get("orientation_count"), 3, summary)
        orientations = summary.get("orientations") or []
        self.assertEqual(len(orientations), 3, orientations)
        csv_name = (done.get("artifacts") or {}).get("csv") or (done.get("outputs") or {}).get("csv")
        self.assertTrue(csv_name, done)
        dc_kw = float(summary.get("installed_dc_kw") or 0.0)
        self.assertGreater(dc_kw, 10.0)

        # Bankable monthly phased calendar evaluation (VAT + CIT + Financing + Demand-vs-Capacity compare)
        calendar_cfg = {
            "commissioning_month": "2027-01",
            "load_profile_csv": "v085_load_8760.csv",
            "demand_charge": {
                "billing_mode": "compare",
                "demand_rate_per_kw_month": 42.0,
                "capacity_rate_per_kva_month": 28.0,
                "contract_capacity_kva": 220.0,
            },
            "phases": [
                {
                    "label": "FiT_Phase",
                    "through": "2031-12",
                    "mode": "feed_in",
                    "feed_in_tariff": 0.22,
                },
                {
                    "label": "PostFiT_TOU",
                    "mode": "tou",
                    "import_tariff": 0.16,
                    "feed_in_tariff": 0.05,
                    "tou_periods": [
                        {"name": "Peak", "hours": [10, 11, 12, 13, 14, 15, 16, 17], "import_rate": 0.24, "export_rate": 0.05},
                        {"name": "OffPeak", "hours": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 18, 19, 20, 21, 22, 23], "import_rate": 0.11, "export_rate": 0.04},
                    ],
                },
            ],
        }
        financial_cfg = {
            "currency": "USD",
            "project_life_years": 20,
            "discount_rate_pct": 7.0,
            "capex_per_kw_dc": 900.0,
            "opex_per_kw_year": 14.0,
            "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85, "surtax_pct": 10.0, "opex_input_vat_pct": 6.0},
            "cit": {"rate_pct": 25.0, "exempt_years": 3, "half_rate_years": 3, "depreciation_years": 15, "residual_value_pct": 5.0},
            "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 10, "loan_grace_years": 1, "loan_interest_rate_pct": 4.5, "repayment_method": "equal_principal"},
        }
        econ = evaluate_economics(
            scenarios=[{"label": "TriOrient_Base", "csv_name": Path(csv_name).name, "installed_dc_kw": dc_kw}],
            financial=financial_cfg,
            calendar=calendar_cfg,
            include_cashflow_schedule=True,
            workspace=self.ws,
        )
        sc = econ["scenarios"][0]
        fin = sc["financials"]
        self.assertIn("financing_summary", fin, fin)
        self.assertIn("tax_summary", fin, fin)
        self.assertIsNotNone(fin["financing_summary"].get("min_dscr"))
        self.assertIsNotNone(fin["financing_summary"].get("equity_irr_pct"))
        self.assertGreater(fin["tax_summary"]["total_cit"], 0.0)
        dcs = fin["calendar_summary"]["demand_charge_summary"]
        self.assertEqual(dcs["billing_mode"], "compare")
        self.assertIn(dcs["recommended_mode"], ("demand", "capacity"))
        self.assertIsNotNone(fin.get("break_even_capex"))
        self.assertTrue(math.isfinite(fin["break_even_capex"]))

        # Generate bilingual HTML + Excel workbook and verify Debt_And_Tax sheet
        rep = generate_report(
            workspace=self.ws,
            title="V085TriOrient",
            scenarios=[{"label": "TriOrient_Base", "csv_name": Path(csv_name).name, "installed_dc_kw": dc_kw}],
            financial=financial_cfg,
            calendar=calendar_cfg,
            language="zh",
            excel_output_name="v085_bankable_report.xlsx",
            output_name="v085_bankable_report.html",
        )
        excel_rel = (rep.get("artifacts") or {}).get("excel") or rep.get("excel_path") or rep.get("excel_output")
        excel_path = (self.ws / excel_rel) if (excel_rel and not Path(excel_rel).is_absolute()) else (Path(excel_rel) if excel_rel else (self.ws / "Results" / "v085_bankable_report.xlsx"))
        self.assertTrue(excel_path.is_file(), (rep, excel_path))
        wb = load_workbook(excel_path)
        self.assertIn("Debt_And_Tax", wb.sheetnames)
        self.assertIn("Load_Self_Consumption", wb.sheetnames)

        # Build delivery ZIP and inspect redacted multi-orientation + bankable audit ledgers
        delivery = build_delivery(
            variant_store(),
            result={**done, "economics": econ},
            spec=house_spec.model_dump(exclude_none=True),
            filename="v085_tri_orient_audit.zip",
            dry_run=False,
        )
        self.assertIn(delivery.get("status"), ("created", "partial"), delivery)
        zip_path = self.ws / delivery["artifact"]
        with ZipFile(zip_path, "r") as zf:
            eng_summary = json.loads(zf.read("engineering/summary.json").decode("utf-8"))
            eng_physical = json.loads(zf.read("engineering/physical.json").decode("utf-8"))
            sum_body = eng_summary.get("engineering_summary") or eng_summary
            phys_body = eng_physical.get("physical_inventory") or eng_physical
            self.assertIn("orientations", phys_body, phys_body)
            self.assertIn("financing_summary", sum_body, sum_body)
            self.assertIn("tax_summary", sum_body, sum_body)
            self.assertNotIn(str(self.ws), json.dumps(eng_summary))


if __name__ == "__main__":
    unittest.main()

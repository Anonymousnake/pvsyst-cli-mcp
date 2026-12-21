"""Opt-in live Windows PVsystCLI E2E acceptance for v0.86.0:
1) Multi-orientation DXF roof -> live PVsystCLI.exe simulation -> deterministic per-orientation electrical_bom & redacted handover projection;
2) Calendar-aware phased FiT -> TOU BESS sizing sweep (PV-only vs grid-charge dual accounting);
3) Monthly phased calendar native BESS economics (battery_kwh > 0 + bess_augmentation + exact bisection roots).
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _lwpolyline_dxf(layer: str, points: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1"]
    for x, y in points:
        lines.extend(["10", f"{x:.4f}", "20", f"{y:.4f}"])
    return "\n".join(lines)


def _write_two_orient_dxf(path: Path) -> None:
    entities = "\n".join([
        _lwpolyline_dxf("ROOF_EAST", [(16.0, 0.0), (32.0, 0.0), (32.0, 24.0), (16.0, 24.0)]),
        _lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


def _write_8760_load_csv(path: Path) -> None:
    lines = ["hour,load_kw"]
    for h in range(8760):
        hod = h % 24
        kw = 160.0 if 9 <= hod <= 20 else 50.0
        lines.append(f"{h + 1},{kw:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RealV086CalendarBessAndRoofBomE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V86", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V86", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v086.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v086.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v086.PAN", "Inv50_v086.OND"

    def test_v086_roof_bom_calendar_bess_sizing_and_augmentation_e2e(self):
        from pvsyst_auto.api.context import variant_store
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.engineering.economics import evaluate_economics
        from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
        from pvsyst_auto.workflows.engineering_delivery import build_delivery

        pan_name, ond_name = self._seed_pan_ond()
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        _write_two_orient_dxf(user_data / "v086_gable.dxf")
        _write_8760_load_csv(user_data / "v086_load_8760.csv")

        house_spec = HouseTaskRequest(
            new_project="V086BomBess.PRJ",
            variant_name="V086 Gable BOM + BESS",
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
                "dxf_name": "v086_gable.dxf",
                "planes": [
                    {"name": "EastSlope", "dxf_layer": "ROOF_EAST", "eave_height_m": 6.0,
                     "roof_tilt_deg": 15.0, "roof_azimuth_deg": -90.0, "setback_m": 0.5},
                    {"name": "WestSlope", "dxf_layer": "ROOF_WEST", "eave_height_m": 6.0,
                     "roof_tilt_deg": 15.0, "roof_azimuth_deg": 90.0, "setback_m": 0.5},
                ],
                "orientation": "landscape",
                "modules_per_string": 10,
            },
        )
        done = pvsyst_run_house_task(spec=house_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertTrue(done.get("native_consumption_verified"), done)
        summary = done.get("auto_layout_summary") or {}
        roof_bom = summary.get("electrical_bom") or {}
        self.assertGreater(roof_bom.get("total_dc_cable_m", 0.0), 0.0, roof_bom)
        self.assertGreater(roof_bom.get("weighted_dc_ohmic_loss_pct", 0.0), 0.0, roof_bom)
        csv_name = (done.get("artifacts") or {}).get("csv") or (done.get("outputs") or {}).get("csv")
        dc_kw = float(summary.get("installed_dc_kw") or 0.0)
        self.assertTrue(csv_name and dc_kw > 10.0)

        # Calendar-aware phased FiT -> TOU BESS sizing sweep on real PVsystCLI hourly CSV
        calendar_cfg = {
            "commissioning_month": "2027-01",
            "load_profile_csv": "v086_load_8760.csv",
            "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 35.0},
            "phases": [
                {"label": "FiT", "through": "2031-12", "mode": "feed_in", "feed_in_tariff": 0.22},
                {
                    "label": "PostFiT_TOU",
                    "mode": "tou",
                    "import_tariff": 0.18,
                    "feed_in_tariff": 0.04,
                    "tou_periods": [
                        {"name": "Peak", "hours": [10, 11, 12, 13, 14, 15, 16, 17, 18, 19], "import_rate": 0.30, "export_rate": 0.04},
                        {"name": "Valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 20, 21, 22, 23], "import_rate": 0.08, "export_rate": 0.03},
                    ],
                },
            ],
        }
        financial_cfg = {
            "currency": "USD",
            "project_life_years": 20,
            "discount_rate_pct": 7.0,
            "capex_per_kw_dc": 900.0,
            "battery_capex_per_kwh": 260.0,
            "opex_per_kw_year": 14.0,
            "bess_augmentation": {
                "enabled": True,
                "min_soh_threshold": 0.80,
                "target_soh": 0.95,
                "augmentation_cost_per_kwh": 180.0,
                "annual_efc": 280.0,
            },
        }
        bess_res = optimize_bess_sizing(
            workspace=self.ws,
            baseline_csv=Path(csv_name).name,
            installed_dc_kw=dc_kw,
            bess_kwh_values=[0.0, 100.0, 200.0],
            pcs_kw_values=[50.0, 100.0],
            tariff=None,
            financial=financial_cfg,
            calendar=calendar_cfg,
            strategies=["tou_arbitrage"],
            dry_run=True,
        )
        self.assertTrue(bess_res.get("calendar_mode"), bess_res)
        self.assertGreaterEqual(bess_res.get("evaluated_count", 0), 3, bess_res)
        self.assertIsNotNone(bess_res.get("best"))

        # Native BESS hourly CSV + bess_augmentation inside monthly calendar evaluate_economics
        econ_bess = evaluate_economics(
            scenarios=[{"label": "NativeBess", "csv_name": Path(csv_name).name, "installed_dc_kw": dc_kw, "battery_kwh": 100.0}],
            financial=financial_cfg,
            calendar=calendar_cfg,
            workspace=self.ws,
        )
        fin = econ_bess["scenarios"][0]["financials"]
        self.assertIn("bess_augmentation", fin, fin)
        aug_sum = (fin.get("calendar_summary") or {}).get("bess_augmentation_summary") or {}
        self.assertGreaterEqual(aug_sum.get("tranche_count", 0), 1, aug_sum)
        self.assertTrue((fin.get("calendar_summary") or {}).get("cashflow_accounting_guard", {}).get("passed"))
        self.assertIsNotNone(fin.get("break_even_capex"))
        self.assertTrue(math.isfinite(fin["break_even_capex"]))

        # Verify redacted electrical_bom inside delivery ZIP
        delivery = build_delivery(
            variant_store(),
            result=done,
            spec=house_spec.model_dump(exclude_none=True),
            filename="v086_bom_audit.zip",
            dry_run=False,
        )
        self.assertIn(delivery.get("status"), ("created", "partial"), delivery)
        with ZipFile(self.ws / delivery["artifact"], "r") as zf:
            eng_summary = json.loads(zf.read("engineering/summary.json").decode("utf-8"))
            eng_physical = json.loads(zf.read("engineering/physical.json").decode("utf-8"))
            sum_body = eng_summary.get("engineering_summary") or eng_summary
            phys_body = eng_physical.get("physical_inventory") or eng_physical
            self.assertIn("electrical_bom", sum_body, sum_body)
            self.assertIn("electrical_bom", phys_body, phys_body)
            self.assertNotIn(str(self.ws), json.dumps(eng_summary))


if __name__ == "__main__":
    unittest.main()

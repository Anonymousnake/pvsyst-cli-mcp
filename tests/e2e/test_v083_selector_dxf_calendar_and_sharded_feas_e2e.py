"""Opt-in live Windows PVsystCLI E2E acceptance for v0.83.0 DXF multi-plane selector, calendar demand-charge shaving, load self-consumption reporting, and sharded feasibility studies."""
from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _lwpolyline_dxf(layer: str, points: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1"]
    for x, y in points:
        lines.extend(["10", f"{x:.4f}", "20", f"{y:.4f}"])
    return "\n".join(lines)


def _write_gable_dxf(path: Path) -> None:
    entities = "\n".join([
        _lwpolyline_dxf("ROOF_EAST", [(16.0, 0.0), (32.0, 0.0), (32.0, 24.0), (16.0, 24.0)]),
        _lwpolyline_dxf("ROOF_EAST", [(22.0, 10.0), (26.0, 10.0), (26.0, 14.0), (22.0, 14.0)]),
        _lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


def _write_daytime_peak_load_csv(path: Path, year: int = 1990) -> None:
    start = datetime(year, 1, 1, 0, 0)
    lines = ["timestamp,load_kw"]
    for h in range(8760):
        dt = start + timedelta(hours=h)
        # Midday industrial peak so PV visibly shaves monthly peak kW
        if 11 <= dt.hour <= 14:
            kw = 65.0
        elif 8 <= dt.hour <= 18:
            kw = 35.0
        else:
            kw = 12.0
        lines.append(f"{dt.strftime('%Y-%m-%d %H:%M')},{kw:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RealV083SelectorDxfCalendarAndShardedFeasE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V83", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V83", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v083.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v083.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v083.PAN", "Inv50_v083.OND"

    def test_v083_dxf_gable_selector_with_calendar_load_and_demand_charge_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_compare_design_options
        from pvsyst_auto.api.schemas_design import DesignOptionsRequest

        pan_name, ond_name = self._seed_pan_ond()
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        _write_gable_dxf(user_data / "v083_gable.dxf")
        _write_daytime_peak_load_csv(user_data / "v083_load.csv", year=1990)

        spec = DesignOptionsRequest(
            project_prefix="V083DxfCal",
            year=1990,
            architectures=["roof_flush"],
            include_density_variants=False,
            site={
                "dxf_name": "v083_gable.dxf",
                "gable_ridge_axis": "y",
                "planes": [
                    {
                        "name": "EastSlope",
                        "dxf_layer": "ROOF_EAST",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": -90.0,
                    },
                    {
                        "name": "WestSlope",
                        "dxf_layer": "ROOF_WEST",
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
            financial={"currency": "USD", "capex_per_kw": 950.0, "discount_rate_pct": 6.0, "project_life_years": 10},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10},
            calendar={
                "commissioning_month": "2026-01",
                "end_month": "2035-12",
                "load_profile_csv": "v083_load.csv",
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 18.0},
                "phases": [
                    {"label": "Early_FiT", "through": "2027-12", "mode": "feed_in", "feed_in_tariff": 0.16},
                    {
                        "label": "TOU_Load",
                        "mode": "tou",
                        "import_tariff": 0.15,
                        "feed_in_tariff": 0.05,
                        "tou_periods": [
                            {"name": "Peak", "hours": [10, 11, 12, 13, 14, 15, 16, 17], "day_type": "weekday", "import_rate": 0.30, "export_rate": 0.08},
                            {"name": "OffPeak", "hours": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 18, 19, 20, 21, 22, 23], "day_type": "all", "import_rate": 0.12, "export_rate": 0.04},
                        ],
                    },
                ],
            },
            rank_by="npv",
            report={
                "output_name": "v083_selector_cal.html",
                "excel_output_name": "v083_selector_cal.xlsx",
                "language": "en",
            },
        )
        res = pvsyst_compare_design_options(spec=spec, dry_run=False, confirm=True)
        self.assertIn(res.get("status"), ("completed", "needs_review"), res)
        cands = res.get("candidates") or []
        self.assertGreaterEqual(len(cands), 1, res)
        self.assertTrue(cands[0].get("gable"), cands[0])
        self.assertEqual((cands[0].get("cad_coverage") or {}).get("dxf_name"), "v083_gable.dxf")

        rep = res.get("report") or {}
        self.assertTrue(rep.get("report_path") and Path(rep["report_path"]).is_file(), rep)
        self.assertTrue(rep.get("excel_report_path") and Path(rep["excel_report_path"]).is_file(), rep)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        try:
            for sheet in ("Selector Evidence", "Monthly_Schedule", "Phase_Subtotals", "TOU_Periods", "Load_Self_Consumption"):
                self.assertIn(sheet, wb.sheetnames)
        finally:
            wb.close()

    def test_v083_sharded_feasibility_study_zone_breakdown_e2e(self):
        from pvsyst_auto.api.engineering import FeasibilityStudyRequest, pvsyst_run_feasibility_study

        pan_name, ond_name = self._seed_pan_ond()
        spec = FeasibilityStudyRequest.model_validate({
            "study_name": "V083ShardedFeas",
            "design": {
                "scope": "ground_sheds",
                "new_project": "V083FeasShards.PRJ",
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
            },
            "financial": {"currency": "USD", "capex_per_kw": 900.0, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.11},
            "report": {
                "output_name": "v083_sharded_feas.html",
                "excel_output_name": "v083_sharded_feas.xlsx",
                "language": "en",
            },
        })
        feas = pvsyst_run_feasibility_study(spec=spec, dry_run=False, confirm=True)
        self.assertIn(feas.get("status"), ("completed", "needs_review"), feas)
        self.assertIn("sharding_summary", feas)
        rep = feas.get("report") or {}
        self.assertTrue(rep.get("report_path") and Path(rep["report_path"]).is_file(), rep)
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

"""Opt-in live Windows PVsystCLI E2E acceptance for v0.83.0 DXF multi-plane selector, calendar demand-charge shaving, load self-consumption reporting, and sharded feasibility studies."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import unittest

from openpyxl import load_workbook

from tests.e2e._native import NativeWorkflowCase, write_gable_dxf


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


class RealV083SelectorDxfCalendarAndShardedFeasE2E(NativeWorkflowCase):
    def test_v083_dxf_gable_selector_with_calendar_load_and_demand_charge_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_compare_design_options
        from pvsyst_auto.api.schemas_design import DesignOptionsRequest

        pan_name, ond_name = self.seed_components("v083", "V83")
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        write_gable_dxf(user_data / "v083_gable.dxf")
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

        pan_name, ond_name = self.seed_components("v083", "V83")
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

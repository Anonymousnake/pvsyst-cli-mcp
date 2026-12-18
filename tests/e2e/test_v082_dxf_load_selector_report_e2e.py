"""Opt-in live Windows PVsystCLI E2E acceptance for v0.82.0 DXF multi-plane/gable binding, hourly load_profile_csv monthly TOU, and selector comparison report."""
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
        # Interior skylight hole inside ROOF_EAST
        _lwpolyline_dxf("ROOF_EAST", [(22.0, 10.0), (26.0, 10.0), (26.0, 14.0), (22.0, 14.0)]),
        _lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


def _write_hourly_load_csv(path: Path, year: int = 1990) -> None:
    start = datetime(year, 1, 1, 0, 0)
    lines = ["timestamp,load_kw"]
    for h in range(8760):
        dt = start + timedelta(hours=h)
        # Daytime industrial load (higher on weekdays 8..18)
        kw = 28.0 if (dt.weekday() < 5 and 8 <= dt.hour <= 18) else 10.0
        lines.append(f"{dt.strftime('%Y-%m-%d %H:%M')},{kw:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RealV082DxfLoadSelectorReportE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550V82", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V82", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v082.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v082.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v082.PAN", "Inv50_v082.OND"

    def test_v082_dxf_gable_and_hourly_load_monthly_tou_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_evaluate_economics
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.schemas_economics import (
            EconomicsCalendarConfig,
            EconomicsFinancialConfig,
            EconomicsScenarioInput,
            EconomicsSensitivityConfig,
            EconomicsTariffConfig,
            EconomicsTariffPhase,
            EconomicsTouPeriod,
        )
        from pvsyst_auto.api.simulation import pvsyst_run_house_task

        pan_name, ond_name = self._seed_pan_ond()
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        _write_gable_dxf(user_data / "v082_gable.dxf")
        _write_hourly_load_csv(user_data / "v082_factory_load.csv", year=1990)

        # 1. Batch DXF layer binding for 2-face gable roof with skylight hole
        house_spec = HouseTaskRequest(
            new_project="V082DxfGable.PRJ",
            variant_name="V082 DXF Gable",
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
                "dxf_name": "v082_gable.dxf",
                "planes": [
                    {
                        "name": "EastSlope",
                        "dxf_layer": "ROOF_EAST",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": -90.0,
                        "setback_m": 0.5,
                    },
                    {
                        "name": "WestSlope",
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
        self.assertTrue(summary.get("gable"), summary)
        cad_cov = summary.get("cad_coverage") or {}
        self.assertEqual(cad_cov.get("dxf_name"), "v082_gable.dxf", cad_cov)
        self.assertGreaterEqual(cad_cov.get("holes_extracted", 0), 1, cad_cov)

        csv_name = Path(done["artifacts"]["csv"]).name
        dc_kw = float(summary["installed_dc_kw"])

        # 2. Phased monthly calendar backed by external 8760 hourly load_profile_csv
        econ = pvsyst_evaluate_economics(
            scenarios=[EconomicsScenarioInput(label="DxfGablePV", csv_name=csv_name, installed_dc_kw=dc_kw)],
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
                load_profile_csv="v082_factory_load.csv",
                phases=[
                    EconomicsTariffPhase(label="FiT_3yr", through="2028-12", mode="feed_in", feed_in_tariff=0.18),
                    EconomicsTariffPhase(
                        label="TOU_Load",
                        mode="tou",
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
            sensitivity=EconomicsSensitivityConfig(factors=["capex", "yield", "tariff"], variation_pct=15.0),
        )
        sc0 = econ["scenarios"][0]
        cal_sum = sc0["financials"]["calendar_summary"]
        self.assertIn("load_profile_summary", cal_sum, cal_sum)
        lps = cal_sum["load_profile_summary"]
        self.assertGreater(lps["annual_load_kwh"], 100000.0)
        # Year 1 is 100% FiT export (0% self-consumption); Phase 2 TOU_Load has positive realized self-consumption
        self.assertAlmostEqual(lps["year1_self_consumption_pct"], 0.0, places=4)
        phase2 = cal_sum["phase_breakdown"][1]
        self.assertGreater(phase2.get("realized_self_consumption_pct") or 0.0, 0.0, phase2)
        self.assertIsNotNone(sc0["financials"]["break_even_yield_kwh"])
        self.assertIsNotNone(sc0.get("sensitivity"))

    def test_v082_selector_comparison_report_with_3d_preview_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_compare_design_options
        from pvsyst_auto.api.schemas_design import DesignOptionsRequest

        pan_name, ond_name = self._seed_pan_ond()
        spec = DesignOptionsRequest(
            project_prefix="V082SelRep",
            year=1990,
            architectures=["roof_flat_tilted", "roof_flat_dome"],
            include_density_variants=False,
            site={
                "site_dimensions_m": {"length_m": 32.0, "width_m": 22.0},
                "eave_height_m": 6.0,
                "setback_m": 0.6,
            },
            module={"file_name": pan_name},
            inverter={"file_name": ond_name},
            weather={"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            financial={"currency": "USD", "capex_per_kw": 950.0, "discount_rate_pct": 6.0},
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.22, "feed_in_tariff": 0.08},
            rank_by="npv",
            report={
                "output_name": "v082_selector_cmp.html",
                "excel_output_name": "v082_selector_cmp.xlsx",
                "interactive_3d_name": "v082_selector_3d.html",
                "language": "en",
            },
        )
        res = pvsyst_compare_design_options(spec=spec, dry_run=False, confirm=True)
        self.assertIn(res.get("status"), ("completed", "needs_review"), res)
        rep = res.get("report") or {}
        self.assertTrue(rep.get("report_path") and Path(rep["report_path"]).is_file(), rep)
        self.assertTrue(rep.get("excel_report_path") and Path(rep["excel_report_path"]).is_file(), rep)
        previews = rep.get("candidate_previews") or []
        self.assertGreaterEqual(len(previews), 1, rep)
        for p in previews:
            name = p["preview_html_name"] if isinstance(p, dict) else p
            self.assertTrue((self.ws / "Results" / name).is_file(), p)
        wb = load_workbook(rep["excel_report_path"], data_only=False)
        try:
            self.assertGreaterEqual(len(wb.sheetnames), 2)
        finally:
            wb.close()


if __name__ == "__main__":
    unittest.main()

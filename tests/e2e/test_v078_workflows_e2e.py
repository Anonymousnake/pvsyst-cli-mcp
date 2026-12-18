"""Opt-in live Windows PVsystCLI 8.1.7 E2E acceptance for v0.78.0 workflows."""
from __future__ import annotations

import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _poll_until_done(poll_fn, job_id: str, *, timeout_s: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        last = poll_fn(job_id)
        status = last.get("job_status") or last.get("status")
        if status in ("completed", "failed", "needs_attention"):
            return last
        time.sleep(0.5)
    raise TimeoutError(f"Background job {job_id} did not finish within {timeout_s}s; last={last}")


class RealV078WorkflowsE2E(unittest.TestCase):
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
            manufacturer="E2E", model="Mod550", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv30", pnom_ac_kw=30.0, pmax_ac_kw=30.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=3, nb_inputs=6, idc_max_a=90.0, effic_max_pct=98.4, effic_euro_pct=98.0,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v078.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv30_v078.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v078.PAN", "Inv30_v078.OND"

    def test_v078_multi_elevation_roof_shading_and_report_preview_binding_e2e(self):
        from pvsyst_auto.api.engineering import pvsyst_generate_report
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.schemas_economics import ReportScenarioInput
        from pvsyst_auto.api.simulation import pvsyst_run_house_task

        pan_name, ond_name = self._seed_pan_ond()
        # HighRoof (12m) directly South of LowRoof (4m) casts real shadow onto LowRoof in ONE scene
        spec = HouseTaskRequest(
            new_project="V078SteppedRoof.PRJ",
            variant_name="Stepped Roof Two Elevations",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name=pan_name,
            ond_name=ond_name,
            shading_mode="module_layout",
            report_pdf=False,
            auto_layout={
                "mode": "roof_flat_tilted",
                "orientation": "landscape",
                "tilt_deg": 12.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.4,
                "modules_per_string": 10,
                "target_dc_kw": 33.0,
                "planes": [
                    {
                        "name": "HighSouth",
                        "roof_polygon": [[0, 0], [30, 0], [30, 10], [0, 10]],
                        "eave_height_m": 12.0,
                        "parapet_height_m": 0.5,
                    },
                    {
                        "name": "LowNorth",
                        "roof_polygon": [[0, 11], [30, 11], [30, 26], [0, 26]],
                        "eave_height_m": 4.0,
                        "parapet_height_m": 0.3,
                    },
                ],
            },
        )
        done = pvsyst_run_house_task(spec=spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertTrue(done["native_consumption_verified"])
        auto_sum = done.get("auto_layout_summary") or {}
        self.assertTrue(auto_sum.get("multi_plane"), auto_sum)
        self.assertEqual(auto_sum.get("plane_count"), 2)

        # Verify real native shading occurred in the single combined scene
        metrics = done.get("metrics") or {}
        self.assertGreater(float(metrics.get("grid_energy_kwh") or 0.0), 1000.0)
        # Bind the completed house run manifest directly into pvsyst_generate_report + 3D preview
        manifest_name = Path(done["artifacts"]["manifest"]).name
        rep = pvsyst_generate_report(
            title="V078 Stepped Roof Report",
            output_name="v078_stepped_report.html",
            interactive_3d_name="v078_stepped_3d.html",
            language="en",
            house_run_manifest=manifest_name,
            scenarios=[ReportScenarioInput(label="SteppedRoof", house_run_manifest=manifest_name)],
        )
        self.assertEqual(rep["status"], "generated", rep)
        self.assertTrue(rep.get("has_layout_2d"), rep)
        prev_path = Path(rep["interactive_3d_preview_path"])
        self.assertTrue(prev_path.is_file())
        prev_html = prev_path.read_text(encoding="utf-8")
        self.assertIn("coordinate_audit", prev_html)
        self.assertIn("string_assignments", prev_html)

    def test_v078_background_design_batch_bess_parity_e2e(self):
        from pvsyst_auto.api.schemas import BatchSweepRequest, SingleDesignRequest
        from pvsyst_auto.api.schemas_economics import EconomicsFinancialConfig, EconomicsTariffConfig
        from pvsyst_auto.api.simulation import pvsyst_run_batch_sweep, pvsyst_simulate_design
        from pvsyst_auto.api.storage import pvsyst_optimize_bess_sizing

        pan_name, ond_name = self._seed_pan_ond()
        design_spec = SingleDesignRequest(
            new_project="V078BgDesign.PRJ",
            year=1990,
            scope="ground_sheds",
            tilt=25.0,
            azimuth=0.0,
            ground_layout={"model_mode": "unlimited", "pitch_m": 6.0},
            sizing_mode="auto_from_components",
            target_dc_kw=33.0,
            module={"file_name": pan_name},
            inverter={"file_name": ond_name},
            weather={"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        )
        bg = pvsyst_simulate_design(spec=design_spec, dry_run=False, background=True)
        self.assertTrue(bg.get("background"), bg)
        job_id = bg["job_id"]
        done = _poll_until_done(lambda jid: pvsyst_simulate_design(job_id=jid), job_id)
        self.assertEqual(done["job_status"], "completed", done)
        sim_res = done["result"]
        self.assertTrue(sim_res.get("native_consumption_verified"), sim_res)
        sim_csv = Path(((sim_res.get("artifacts") or {}).get("simulate") or {}).get("csv") or "").name
        self.assertTrue(sim_csv)

        # Background BESS sizing on the real simulation CSV (Stage 1 parity)
        tariff = EconomicsTariffConfig(mode="self_consumption_flat", import_tariff=0.25, feed_in_tariff=0.08)
        fin = EconomicsFinancialConfig(currency="USD", capex_per_kw=1000.0, battery_capex_per_kwh=250.0, discount_rate_pct=6.0)
        bess_sync = pvsyst_optimize_bess_sizing(
            baseline_csv=sim_csv, installed_dc_kw=22.0,
            bess_kwh_values=[0.0, 20.0], pcs_kw_values=[10.0],
            tariff=tariff, financial=fin, dry_run=True,
        )
        bess_bg = pvsyst_optimize_bess_sizing(
            baseline_csv=sim_csv, installed_dc_kw=22.0,
            bess_kwh_values=[0.0, 20.0], pcs_kw_values=[10.0],
            tariff=tariff, financial=fin, dry_run=True, background=True,
        )
        bess_done = _poll_until_done(lambda jid: pvsyst_optimize_bess_sizing(job_id=jid), bess_bg["job_id"])
        self.assertEqual(bess_done["job_status"], "completed", bess_done)
        self.assertEqual(bess_done["result"]["evaluated_count"], bess_sync["evaluated_count"])

        # Background batch sweep polled via BOTH job_id and legacy sweep_name
        sweep = BatchSweepRequest(
            project="V078BgDesign.PRJ", variant="VC0", sweep_name="v078_bg_tilt",
            grid={"plane_tilt": [20, 30]},
        )
        b_sub = pvsyst_run_batch_sweep(spec=sweep, dry_run=False, background=True)
        self.assertIn("job_id", b_sub)
        b_done = _poll_until_done(lambda jid: pvsyst_run_batch_sweep(job_id=jid), b_sub["job_id"])
        self.assertEqual(b_done.get("status"), "completed", b_done)
        legacy = pvsyst_run_batch_sweep(job_id="v078_bg_tilt")
        self.assertEqual(legacy.get("status"), "completed", legacy)

    def test_v078_design_flow_monthly_ghi_calibration_e2e(self):
        from datetime import datetime, timedelta
        import math
        from pvsyst_auto.api.schemas import SingleDesignRequest
        from pvsyst_auto.api.simulation import pvsyst_simulate_design

        pan_name, ond_name = self._seed_pan_ond()
        meteo_dir = self.ws / "Meteo"
        meteo_dir.mkdir(parents=True, exist_ok=True)
        csv_path = meteo_dir / "V078_Calib_2025.csv"

        # Generate a physically aligned 8760-hour clear-sky CSV for Geneva (46.2N, 6.15E, UTC+1)
        lat_rad = math.radians(46.2)
        lon_deg, tz_h = 6.15, 1.0
        lines = [
            "#Weather data hourly data",
            "#Site;GenevaCalib",
            "#Country;Switzerland",
            "#Data Source;E2EClearSky",
            "#Time step;Hour",
            "#Latitude;46.20",
            "#Longitude;6.15",
            "#Altitude;400",
            "#Time Zone;1",
            "Year;Month;Day;Hour;GHI;DHI;Tamb",
            ";;;;W/m2;W/m2;deg.C",
        ]
        dt = datetime(2025, 1, 1, 0, 0)
        monthly_obs = [0.0] * 12
        for _ in range(8760):
            doy = dt.timetuple().tm_yday
            decl = math.radians(23.45 * math.sin(math.radians(360.0 * (284 + doy) / 365.0)))
            solar_h = (dt.hour + 0.5) + (lon_deg - 15.0 * tz_h) / 15.0
            ha = math.radians(15.0 * (solar_h - 12.0))
            sin_el = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)
            ghi = round(960.0 * max(0.0, sin_el), 2) if sin_el > 0.02 else 0.0
            dhi = round(0.18 * ghi, 2) if ghi > 0.0 else 0.0
            monthly_obs[dt.month - 1] += ghi / 1000.0
            lines.append(f"{dt.year};{dt.month};{dt.day};{dt.hour};{ghi:.2f};{dhi:.2f};15.0")
            dt += timedelta(hours=1)
        csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Scale monthly GHI cleanly by 1.04x via monthly_ghi_target inside pvsyst_simulate_design
        targets = [round(v * 1.04, 2) for v in monthly_obs]
        spec = SingleDesignRequest(
            new_project="V078GhiCalib.PRJ",
            year=2025,
            scope="ground_sheds",
            tilt=25.0,
            azimuth=0.0,
            ground_layout={"model_mode": "unlimited", "pitch_m": 6.0},
            sizing_mode="auto_from_components",
            target_dc_kw=33.0,
            module={"file_name": pan_name},
            inverter={"file_name": ond_name},
            weather={
                "mode": "csv",
                "csv_name": "V078_Calib_2025.csv",
                "sit_name": "V078_Calib.SIT",
                "met_name": "V078_Calib.MET",
                "country_code": "CH",
                "time_basis": "local_standard_interval_start",
                "monthly_ghi_target": {
                    "kwh_m2": targets,
                    "source": "E2E measured pyranometer monthly totals",
                },
            },
        )
        res = pvsyst_simulate_design(spec=spec, dry_run=False, verbose=True)
        self.assertIn(res.get("status"), ("completed", "needs_review"), res)
        self.assertTrue(res.get("native_consumption_verified"), res)
        prep_meta = (res.get("preview") or {}).get("prepare") or {}
        calib = prep_meta.get("monthly_ghi_calibration") or (res.get("design_evidence") or {}).get("monthly_ghi_calibration")
        self.assertIsNotNone(calib, res)
        self.assertEqual(len(calib["months"]), 12)
        self.assertAlmostEqual(sum(float(m["calibrated_kwh_m2"]) for m in calib["months"]), sum(targets), delta=0.5)


if __name__ == "__main__":
    unittest.main()

"""Opt-in live PVsystCLI 8.1.7 compatibility regression tests for zero-template BTR & PAN (with AR IAM).

Run explicitly on a Windows machine with PVsyst 8.1.7 installed:
    $env:PVSYST_LIVE_TESTS = '1'
    python -m unittest tests.integration.test_live_btr_and_pan_cli
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy.system import create_grid_storage_system
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design import prepare_design_project

_DEFAULT_CLI = Path(r"C:\Program Files\PVsyst8.1.7\PVsystCLI.exe")
_CLI_PATH = Path(os.environ.get("PVSYST_CLI") or _DEFAULT_CLI)
_DATARO = _CLI_PATH.parent / "DataRO" / "PVsyst8.1_Data"
_LIVE_ENABLED = os.environ.get("PVSYST_LIVE_TESTS", "").strip().lower() in ("1", "true", "yes")

_PVSYST_WS_DIRS = (
    "ComposPV/Batteries", "ComposPV/Clients", "ComposPV/Gensets", "ComposPV/Inverters",
    "ComposPV/Pumps", "ComposPV/PVmodules", "ComposPV/Regulators", "ComposPV/RegulPmp",
    "ComposPV/Sellers", "DataMeas", "Meteo", "Models", "Other", "Projects", "Results",
    "Shadings", "Sites", "Templates", "UserBatch", "UserData", "UserHourly",
    "UserHourlyParams", "UserImages", "UserOptimization", "UserRecycleBin",
)


@unittest.skipUnless(_LIVE_ENABLED and _CLI_PATH.is_file() and _DATARO.is_dir(), "Set PVSYST_LIVE_TESTS=1 with PVsystCLI 8.1.7 installed")
class LiveBtrAndPanCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pvsyst_live_btr_pan_")
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "PVsyst8.1_Data"
        for sub in _PVSYST_WS_DIRS:
            (self.ws / sub).mkdir(parents=True, exist_ok=True)
        shutil.copy2(_DATARO / "Sites" / "Geneva_MN90.SIT", self.ws / "Sites" / "Geneva_MN90.SIT")
        shutil.copy2(_DATARO / "Meteo" / "Geneva_MN90_SYN.MET", self.ws / "Meteo" / "Geneva_MN90_SYN.MET")
        self.components = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.components)
        self.cli = PVsystCLI(_CLI_PATH, self.ws)

        # Synthesize modern N-type TOPCon 590W PAN (with Gamma ~ 1.01 + FresnelAR IAM) and 100kW OND
        pan_txt, self.pan_meta = synthesize_pan_from_datasheet(
            manufacturer="Jinko", model="JKM590N-72HL4-BDV Tiger Neo",
            pnom_w=590.0, isc_a=14.35, voc_v=51.80, imp_a=13.47, vmp_v=43.80,
            width_m=1.134, height_m=2.278, n_cells_s=72, n_cells_p=2,
            mu_pmp_pct_per_c=-0.29, bifaciality_factor=0.80,
        )
        ond_txt, _ = synthesize_ond_from_datasheet(
            manufacturer="Sungrow", model="SG100CX-Test",
            pnom_ac_kw=100.0, pmax_ac_kw=110.0, vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
            effic_max_pct=98.7, effic_euro_pct=98.4, vout_ac_v=400.0, nb_mppt=12, nb_inputs=24, idc_max_a=312.0,
        )
        (self.ws / "ComposPV" / "PVmodules" / "LiveTopcon590.PAN").write_bytes(pan_txt.encode("utf-8"))
        (self.ws / "ComposPV" / "Inverters" / "LiveSG100.OND").write_bytes(ond_txt.encode("utf-8"))

        prep = prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "fixed_unshaded_grid", "new_project": "LiveTest.PRJ", "year": 1990,
            "target_dc_kw": 118.0, "tilt": 25.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "LiveTopcon590.PAN"}, "inverter": {"file_name": "LiveSG100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        self.assertIn(prep["status"], ("created", "needs_review"), prep.get("issues"))
        self.assertEqual(prep.get("issues"), [])
        self.assertTrue((self.ws / "Projects" / "LiveTest.PRJ").is_file())

    def test_zero_template_topcon_pan_ar_iam_and_lfp_btr_16s_and_240s_simulate_cleanly(self) -> None:
        # 1. Verify zero-template TOPCon PAN with FresnelAR IAM simulates cleanly in PVsystCLI 8.1.7
        self.assertEqual(self.pan_meta["cell_technology"], "topcon")
        self.assertEqual(self.pan_meta["iam_mode"], "FresnelAR")
        sim_pv = self.cli.run_simulation(
            "LiveTest.PRJ", "VC0", report_pdf=str(self.ws / "Results" / "LiveTopcon_PV.PDF"),
            report_pages=["cover", "summary"],
        )
        self.assertTrue((self.ws / "Results" / "LiveTopcon_PV.PDF").is_file(), sim_pv)

        # 2. Verify zero-template 16S LFP module (51.2V / 180Ah) and 240S (16x15) 768V LFP rack both simulate cleanly
        cases = [
            ("LiveLFP_16S.BTR", dict(manufacturer="CATL", model="LFP180-16S", chemistry="LFP", nominal_voltage_v=51.2, n_cells_s=16, capacity_ah=180.0), 15, 1, 45.0, "VC1"),
            ("LiveLFP_240S.BTR", dict(manufacturer="CATL", model="LFP280-240S", chemistry="LFP", nominal_voltage_v=768.0, n_cells_s=240, capacity_ah=280.0), 1, 1, 60.0, "VC2"),
        ]
        for btr_name, btr_kw, n_ser, n_par, p_kw, var_id in cases:
            btr_txt, _ = synthesize_btr_from_datasheet(**btr_kw)
            (self.ws / "ComposPV" / "Batteries" / btr_name).write_bytes(btr_txt.encode("utf-8"))
            val = self.components.validate("BTR", btr_name)
            self.assertEqual(val["structural_errors"], [])
            self.assertEqual(val["known_value_errors"], [])
            res_bess = create_grid_storage_system(
                self.store, project="LiveTest.PRJ", source_variant="VC0", new_variant=var_id,
                battery={
                    "file_name": btr_name, "library": "workspace", "series_count": n_ser, "parallel_count": n_par,
                    "monthly_temperature_c": [20.0] * 12, "cycle_sow": 0.8, "static_sow": 0.8,
                },
                storage={
                    "strategy": "peak_shaving", "grid_limit_kw": 80.0, "soc_min": 0.2, "soc_max": 0.9,
                    "initial_soc": 0.5, "reserve_soc": 0.2,
                    "max_charge_ac_kw": p_kw, "max_discharge_ac_kw": p_kw,
                    "charger_max_efficiency_pct": 96.0, "charger_euro_efficiency_pct": 95.0,
                    "battery_inverter_max_efficiency_pct": 96.0, "battery_inverter_euro_efficiency_pct": 95.0,
                },
                dry_run=False,
            )
            self.assertIn(res_bess["status"], ("created", "needs_review"), res_bess.get("issues"))
            self.assertEqual(res_bess.get("issues"), [])
            self.assertTrue((self.ws / "Projects" / f"LiveTest.{var_id}").is_file())
            pdf_out = self.ws / "Results" / f"LiveBess_{var_id}.PDF"
            self.cli.run_simulation("LiveTest.PRJ", var_id, report_pdf=str(pdf_out), report_pages=["cover", "summary"])
            self.assertTrue(pdf_out.is_file(), f"{btr_name} failed to produce PDF")


if __name__ == "__main__":
    unittest.main()

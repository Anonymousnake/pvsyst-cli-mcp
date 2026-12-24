"""A locked, symmetric dome must survive planning, native synthesis and compact output."""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from unittest.mock import patch
from pvsyst_auto.api import simulation as api
from pvsyst_auto.api.schemas import SingleDesignRequest
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_MONO_PAN, UTILITY_OND, _FakeUtilityCLI, _write_fake_annual_csv
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT


class _CanopyCLI(_FakeUtilityCLI):
    def run_simulation(self, project, variant, *, sfi=None, out_csv=None, report_pdf=None, **kwargs):
        _write_fake_annual_csv(Path(out_csv), project=project, variant=variant, site=self.site,
                               met=self.met, year=self.year, nominal_dc_kw=242.52)
        if report_pdf is not None:
            Path(report_pdf).write_bytes(b"%PDF-1.4\n%%EOF\n")
        return {"exit_code": 0, "warnings": []}


class DomeAsBuilt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_full_workspace(Path(tmp.name))
        pan = (UTILITY_MONO_PAN.replace("440W", "235W").replace("PNom=440", "PNom=235")
               .replace("Imp=10.45", "Imp=5.58").replace("ISC=11.05", "ISC=6.1"))
        ond = (UTILITY_OND.replace("50kW", "250kW").replace("PNomConv=50", "PNomConv=250\n    IDCMax=600")
               .replace("PMaxOUT=50", "PMaxOUT=250").replace("NbMPPT=2", "NbMPPT=1"))
        for path, data in (("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
                           ("ComposPV/PVmodules/Panel.PAN", pan), ("ComposPV/Inverters/Central.OND", ond)):
            (self.ws / path).write_text(data, encoding="utf-8")
        self.cli = _CanopyCLI(self.ws)
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.spec = dict(scope="ground_dome", purpose="as_built", new_project="Canopy.PRJ", year=2024,
                         tilt=5.0, azimuth=-90.0, target_dc_kw=242.52, module={"file_name": "Panel.PAN"},
                         inverter={"file_name": "Central.OND"},
                         subarrays=[dict(n_mod_serie=12, n_string_ch=86, n_inv_mppt=1)],
                         ground_layout=dict(model_mode="3d", dome_wiring="mixed", pitch_m=21.0, shed_count=3,
                                            module_rows=4, ground_clearance_m=5.11),
                         weather=dict(mode="existing", sit_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET"))

    def flow(self, dry_run=True, **updates):
        request = SingleDesignRequest.model_validate({**self.spec, **updates})
        with patch.object(api, "cli", return_value=self.cli), patch.object(api, "variant_store", return_value=self.store):
            return api.pvsyst_simulate_design(request, dry_run=dry_run, verbose=False)

    def test_canopy_native_and_paired_preview(self):
        plan = self.flow()
        self.assertEqual(plan["status"], "ready", plan["issues"])
        self.assertEqual(plan["loss_provenance"]["purpose"], "as_built")
        self.assertEqual(plan["design_summary"]["dome"], dict(front_azimuth_deg=-90.0, back_azimuth_deg=90.0,
                                                             tilt_deg=5.0, dome_wiring="mixed"))
        self.assertFalse(any("South/North" in s for s in plan["warnings"]))
        self.assertFalse((self.ws / "Projects/Canopy.VC0").exists())
        done = self.flow(False, expected_design_digest=plan["design_digest"])
        self.assertEqual(done["design_digest"], plan["design_digest"])
        self.assertEqual(done["status"], "needs_review", done["issues"])
        for response in (plan, done):
            summary = response["design_summary"]
            self.assertEqual(summary["physical_inverter_count"], 1)
            self.assertEqual([inv["orientations"] for inv in summary["physical_inverters"]], [[1, 2]])
        self.assertTrue(any("Confirm as-built loss assumptions" in s for s in done["warnings"]))
        text = (self.ws / "Projects/Canopy.VC0").read_text(encoding="utf-8-sig")
        for key, value in (("NoOrientation", 1), ("NoOrientation2", 2), ("NStrOrient1", 43), ("NStringCh", 86)):
            self.assertRegex(text, rf"(?m)^\s*{key}={value}\s*$")
        self.assertEqual(set(map(float, re.findall(r"(?m)^\s*FieldAzim=([^\s]+)", text))), {-90.0, 90.0})

    def test_ground_dome_dc_parity(self):
        for target in (260.0, 242.52051):
            with self.subTest(target=target):
                result = self.flow(target_dc_kw=target)
                self.assertEqual(result["status"], "blocked", result["issues"])
                self.assertIn("target_dc_kw", str(result["issues"]))
        self.assertEqual(self.flow(target_dc_kw=242.5205)["status"], "ready")

    def test_odd_or_multiple_rows_fail_with_total_array_hint(self):
        for rows in ([dict(n_mod_serie=12, n_string_ch=85, n_inv_mppt=1)], self.spec["subarrays"] * 2):
            result = self.flow(subarrays=rows)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("one combined total-array subarray", str(result["issues"]))
            self.assertIn("even", str(result["issues"]))

    def test_hot_mppt_limit(self):
        rows = [dict(n_mod_serie=4, n_string_ch=90, n_inv_mppt=1)]
        result = self.flow(subarrays=rows, target_dc_kw=84.6)
        self.assertEqual(result["status"], "blocked", result["issues"])
        self.assertIn("outside the MPPT window", str(result["issues"]))

    def test_south_north_disclosure_and_effective_auto_mode(self):
        plan = self.flow(azimuth=0.0, ground_layout={**self.spec["ground_layout"], "dome_wiring": "auto"})
        self.assertEqual(plan["status"], "ready", plan["issues"])
        dome = plan["design_summary"]["dome"]
        self.assertEqual((dome["front_azimuth_deg"], dome["back_azimuth_deg"], dome["dome_wiring"]), (0, 180, "mixed"))
        self.assertTrue(any("South/North" in w and "East/West" in w for w in plan["warnings"]))

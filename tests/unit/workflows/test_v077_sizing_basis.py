"""Regression tests for native house limits and strict PAN voltage selection."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore, electrical_inventory
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.project.synthesize import synthesize_house_project_files
from pvsyst_auto.project.temperatures import design_limits, verify_limits
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan
from pvsyst_auto.workflows.house_auto import _validate_pan_ond_envelope
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT, _south_roof_house_and_layout


class ElectricalBasisTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = init_full_workspace(Path(tmp.name))
        for name, data in (("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
                           ("ComposPV/PVmodules/Bifi440.PAN", UTILITY_PAN), ("ComposPV/Inverters/Inv50.OND", UTILITY_OND)):
            (ws / name).write_text(data, encoding="utf-8")
        self.store = VariantStore(ws, ComponentStore(ws))
        self.names = dict(pan_name="Bifi440.PAN", ond_name="Inv50.OND")
        self.pan = electrical_inventory("PAN", UTILITY_PAN)
        self.ond = electrical_inventory("OND", UTILITY_OND)
        for inv, key, value in ((self.pan, "VMaxIEC", 1500), (self.pan, "VMaxUL", 1000), (self.ond, "VAbsMax", 1500)):
            inv["fields"][key] = {"status": "declared", "value": value}

    def size(self, **kwargs):
        with patch("pvsyst_auto.engineering.sizing.electrical_inventory", side_effect=[self.pan, self.ond]):
            return suggest_sizing(self.store, **self.names, target_dc_kw=56.32, **kwargs)

    def explicit(self, standard):
        with patch("pvsyst_auto.workflows.utility_validation._pan_physical_fields", return_value={"PNom": ["440"]}):
            return build_explicit_subarrays_plan(
                self.store, {"electrical": self.pan}, {"electrical": self.ond, "name": "Inv50.OND"},
                [dict(n_mod_serie=16, n_string_ch=2, n_inv_mppt=2)], voltage_standard=standard)

    def test_voltage(self):
        for standard, limit in (("IEC", 1500), ("UL", 1000)):
            result = self.size(voltage_standard=standard)
            self.assertEqual(result["status"], "ready", result)
            self.assertEqual(result["recommended"]["voltage_checks"]["system_vmax_v"], limit)
            self.assertEqual(self.explicit(standard)["electrical_checks"]["voltage_limit_v"], limit)

    def test_missing_rating(self):
        del self.pan["fields"]["VMaxUL"]
        self.assertIn("VMaxUL", str(self.size(voltage_standard="UL")["issues"]))
        with self.assertRaisesRegex(ValueError, "VMaxUL"):
            self.explicit("UL")

    def test_provisional(self):
        self.ond["fields"].pop("IDCMax", None)
        result = self.size()
        self.assertEqual(result["mppt_current_limit_basis"], "estimated_from_converter")
        self.assertTrue(result["mppt_current_limit_provisional"])

    def test_house_limits(self):
        house, layout = _south_roof_house_and_layout()
        req = dict(self.names, house=house, layout=layout, new_project="Basis.PRJ", variant_name="V1",
                   site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET")
        basis = dict(min_ambient_temp_c=-14, winter_oper_temp_c=2, summer_oper_temp_c=67)
        captured = []

        def capture(*args, **kwargs):
            result = suggest_sizing(*args, **kwargs)
            captured.append(design_limits(result["capacity"]))
            return result

        with patch("pvsyst_auto.workflows.house_auto.suggest_sizing", side_effect=capture):
            _validate_pan_ond_envelope(self.store, self.store.components, **self.names,
                                       n_mod_serie=None, target_dc_kw=56.32, electrical_basis=basis)
        prj = synthesize_house_project_files(self.store, self.store.components, req, electrical_basis=basis)
        self.assertEqual(captured, [{"DesignTempMin": -14, "TempOperMin": 2, "TempOperMax": 67}])
        verify_limits(prj["prj_text"], captured[0])
        basis["winter_oper_temp_c"] = 0.5
        with self.assertRaisesRegex(ValueError, "whole degrees"):
            synthesize_house_project_files(self.store, self.store.components, req, electrical_basis=basis)
        self.assertEqual(self.size(electrical_basis=basis)["status"], "blocked")

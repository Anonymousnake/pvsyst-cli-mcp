"""Integration test for v0.77.0 heterogeneous house component handover bindings."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.pvobject import objects
from pvsyst_auto.workflows._handover_files import Workspace
from pvsyst_auto.workflows._handover_inputs import _house_component_bindings
from pvsyst_auto.workflows._house_assets import build_inventory, model_references


class V077HouseResumeIntegrationTests(unittest.TestCase):
    def test_handover_verifies_all_four_heterogeneous_house_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for d in ("ComposPV/PVmodules", "ComposPV/Inverters"):
                (ws / d).mkdir(parents=True, exist_ok=True)
            for name, pnom in (("PanA.PAN", 440.0), ("PanB.PAN", 550.0)):
                txt = synthesize_pan_from_datasheet(
                    manufacturer="Test", model=name[:-4], pnom_w=pnom,
                    isc_a=13.5, voc_v=49.0, imp_a=12.8, vmp_v=pnom / 12.8, width_m=1.134, height_m=2.278,
                )[0]
                (ws / "ComposPV" / "PVmodules" / name).write_text(txt, encoding="utf-8")
            for name, kw in (("OndA.OND", 10.0), ("OndB.OND", 15.0)):
                txt = synthesize_ond_from_datasheet(
                    manufacturer="Test", model=name[:-4], pnom_ac_kw=kw, pmax_ac_kw=kw,
                    vmpp_min_v=200.0, vmpp_max_v=800.0, vabs_max_v=1000.0,
                    nb_mppt=2, nb_inputs=4, idc_max_a=40.0, effic_max_pct=98.0, effic_euro_pct=97.5,
                )[0]
                (ws / "ComposPV" / "Inverters" / name).write_text(txt, encoding="utf-8")
            vc_text = (
                "PVObject_=pvSubArray\n  PVModule=PanA.PAN\n  GInverter=OndA.OND\nEnd of PVObject pvSubArray\n"
                "PVObject_=pvSubArray\n  PVModule=PanB.PAN\n  GInverter=OndB.OND\nEnd of PVObject pvSubArray\n"
            )
            comps = ComponentStore(ws)
            refs = model_references(vc_text.encode("utf-8"))
            inv = build_inventory(comps, refs)
            models = {"native_variant": objects(vc_text)}
            result = {"component_inventory": inv.to_manifest_dict()}
            bindings, incomplete = _house_component_bindings(Workspace(ws), result, models)
            self.assertFalse(incomplete)
            self.assertEqual(len(bindings), 4)
            # Tamper secondary PAN -> handover binding fails closed
            pan_b = ws / "ComposPV" / "PVmodules" / "PanB.PAN"
            pan_b.write_text(pan_b.read_text(encoding="utf-8") + "\n; tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "PanB.PAN"):
                _house_component_bindings(Workspace(ws), result, models)


if __name__ == "__main__":
    unittest.main()

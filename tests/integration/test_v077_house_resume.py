"""Integration test for v0.77.0 heterogeneous house component handover bindings."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.pvobject import objects
from pvsyst_auto.workflows._handover_files import Workspace
from pvsyst_auto.workflows._handover_inputs import _house_component_bindings
from pvsyst_auto.workflows._house_assets import build_inventory, model_references
from tests._fixtures import init_workspace


class V077HouseResumeIntegrationTests(unittest.TestCase):
    def test_handover_verifies_all_four_heterogeneous_house_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp))
            for folder, name in (("PVmodules", "PanA.PAN"), ("PVmodules", "PanB.PAN"),
                                 ("Inverters", "OndA.OND"), ("Inverters", "OndB.OND")):
                (ws / "ComposPV" / folder / name).write_text(name, encoding="utf-8")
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
            pan_b.write_text("tampered", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "PanB.PAN"):
                _house_component_bindings(Workspace(ws), result, models)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for v0.77.0 house multi-component inventory and MET pre-write guard."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._house_assets import (
    build_inventory,
    inventory_for_record,
    model_references,
    verify_inventory,
)
from pvsyst_auto.workflows._house_preflight import _prepare


def _stage_components(ws: Path) -> ComponentStore:
    for d in ("ComposPV/PVmodules", "ComposPV/Inverters", "Sites", "Meteo", "Projects", "UserData", "Models", "Results"):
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
    return ComponentStore(ws)


class V077HouseAssetsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.components = _stage_components(self.ws)
        self.store = VariantStore(self.ws, self.components)

    def tearDown(self):
        self._tmp.cleanup()

    def test_heterogeneous_two_pan_two_ond_inventory_and_secondary_tamper_rejected(self):
        vc_bytes = (
            "PVObject_=pvSubArray\n  PVModule=PanA.PAN\n  GInverter=OndA.OND\nEnd of PVObject pvSubArray\n"
            "PVObject_=pvSubArray\n  PVModule=PanB.PAN\n  GInverter=OndB.OND\nEnd of PVObject pvSubArray\n"
        ).encode("utf-8")
        refs = model_references(vc_bytes)
        inv = build_inventory(self.components, refs)
        self.assertEqual(len(inv.by_kind("PAN")), 2)
        self.assertEqual(len(inv.by_kind("OND")), 2)
        self.assertEqual(inv.database_dependencies, ())
        verify_inventory(self.components, inv, refs)

        # Tamper secondary OND -> verify_inventory rejects
        ond_b = self.ws / "ComposPV" / "Inverters" / "OndB.OND"
        ond_b.write_text(ond_b.read_text(encoding="utf-8") + "\n; tampered\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "OndB.OND"):
            verify_inventory(self.components, inv, refs)

    def test_legacy_heterogeneous_checkpoint_never_fabricates_hashes(self):
        vc_bytes = (
            "PVObject_=pvSubArray\n  PVModule=PanA.PAN\n  GInverter=OndA.OND\nEnd of PVObject pvSubArray\n"
            "PVObject_=pvSubArray\n  PVModule=PanB.PAN\n  GInverter=OndB.OND\nEnd of PVObject pvSubArray\n"
        ).encode("utf-8")
        refs = model_references(vc_bytes)
        inv = inventory_for_record(self.components, {"guards": {}, "input_assets": {}}, refs)
        self.assertTrue(inv.retrospective_evidence_incomplete)
        self.assertTrue(inv.warnings)

    def test_met_calendar_mismatch_blocks_before_any_house_write(self):
        (self.ws / "Sites" / "BadMet.SIT").write_text(
            "PVObject_=pvSite\n  Latitude=22.3\n  Longitude=114.2\n  Altitude=10\nEnd of PVObject pvSite\n",
            encoding="utf-8",
        )
        (self.ws / "Meteo" / "BadMet.MET").write_text(
            "PVObject_=pvMeteo\n  NomF=BadMet.MET\n  DateDebF=01/01/21 00:00\n  DateFinF=31/12/21 23:00\n"
            "  Year=2021\n  TimeStep=60\nEnd of PVObject pvMeteo\n",
            encoding="utf-8",
        )
        from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
        raw_req = {
            "new_project": "WrongYearHouse.PRJ",
            "variant_name": "Wrong year",
            "site_name": "BadMet.SIT",
            "met_name": "BadMet.MET",
            "pan_name": "PanA.PAN",
            "ond_name": "OndA.OND",
            "year": 2024,
            "auto_layout": {
                "mode": "roof_flat_tilted",
                "roof": {"roof_polygon": [[0, 0], [30, 0], [30, 20], [0, 20]], "eave_height_m": 4.0},
                "tilt_deg": 10.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.4,
                "modules_per_string": 10,
            },
        }
        req, _ = hydrate_house_auto_layout(self.store, self.components, raw_req)
        with self.assertRaisesRegex(ValueError, "2021|2024"):
            _prepare(self.store, self.components, req)
        self.assertEqual(list((self.ws / "Projects").iterdir()), [])
        self.assertEqual(list((self.ws / "Results").iterdir()), [])


if __name__ == "__main__":
    unittest.main()

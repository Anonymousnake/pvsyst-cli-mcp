"""Model-scoped PAN evidence and constrained uniform wiring reconstruction."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.components._pan_text import extract_pan
from pvsyst_auto.components.builder import _binding_fields, build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.source_binding import bind_source_values
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.wiring_search import solve_wiring


TABLE = """Model | PV-440 | PV-450
Pmax | 440 W | 450 W
Voc | 48 V | 50 V
Isc | 12 A | 12.2 A
Vmp | 40 V | 40 V
Imp | 11 A | 11.25 A
Cell technology | Polycrystalline silicon | Monocrystalline silicon TOPCon
Dimensions | 2100 × 1000 × 40 mm | 2200 × 1100 × 35 mm
Weight | 24 kg | 27 kg
Maximum system voltage (IEC) | 1000 V | 1500 V
Maximum system voltage (UL) | 600 V | 1000 V
Bifaciality | 70% | 80%
Temperature coefficient of Voc | -0.32 %/C | -0.27 %/C
Temperature coefficient of Isc | +0.06 %/C | +0.04 %/C
Temperature coefficient of Pmax | -0.42 %/C | -0.32 %/C
Cells | 60 in series, 1 in parallel | 72 in series, 2 in parallel
Diodes | 2 bypass diodes | 3 bypass diodes
"""

SECTIONS = """Model: PV-440
Cell technology: CdTe
VMaxIEC: 1000 V
VMaxUL: 600 V
Weight: 24 kg
Dimensions: 2100 × 1000 × 40 mm
Bifaciality: 70%
144 half-cut cells
Temperature coefficient of Voc: -0.32 %/C
Model: PV-450
Cell technology: Monocrystalline silicon TOPCon
Pmax: 450 W
Voc: 50 V
Isc: 12.2 A
Vmp: 40 V
Imp: 11.25 A
VMaxIEC: 1500 V
Dimensions: 2200 × 1100 × 35 mm
"""


def _draft(text):
    return extract_datasheet_draft(component_type="PAN", datasheet_text=text,
                                   manufacturer="Example", model="PV-450")


def _preview(draft):
    with TemporaryDirectory() as directory:
        return build_sourced_component(
            ComponentStore(Path(directory)), component_type="PAN", new_name="Test.PAN",
            manufacturer=draft["manufacturer"], model=draft["model"], sources=draft["sources"],
            declarations=draft["declarations"], dry_run=True, verbose=True,
        )


class PanScopeTests(unittest.TestCase):


    def test_builder_does_not_mix_material_or_numeric_evidence(self):
        for text in (SECTIONS, TABLE):
            with self.subTest(layout=text[:16]):
                draft = _draft(text)
                source = draft["sources"]["datasheet_extract"]
                source["title"] = "PV-440 CdTe and PV-450 series"
                preview = _preview(draft)
                self.assertEqual(preview["issues"], [])
                self.assertIn("Technol=mtSiMono", preview["diff"])
                evidence = preview["source_evidence"]["field_status"]
                self.assertEqual(evidence["Technol"], "cited_exact_model")
                self.assertEqual(evidence["VMaxIEC"], "cited_exact_model")
                self.assertEqual(source["text"], text)
                if text == SECTIONS:
                    self.assertIn("VMaxUL", preview["defaulted_fields"])
                    self.assertIn("Weight", preview["defaulted_fields"])

    def test_wrong_cell_is_rejected_even_when_the_excerpt_is_verbatim(self):
        for text in (SECTIONS, TABLE):
            draft = _draft(text)
            declarations = [item for item in draft["declarations"] if item["field"] != "Weight"]
            declarations.append(dict(field="Weight", value=24, unit="kg", source_id="datasheet_extract",
                                     excerpt="Weight | 24 kg | 27 kg" if text == TABLE else "24 kg",
                                     source_value_text="24", source_unit_text="kg"))
            bound = bind_source_values(manufacturer_model="Example PV-450", component_model="PV-450",
                                       sources=draft["sources"], declarations=declarations,
                                       field_specs=_binding_fields("PAN"), strict_lexer=False)
            self.assertEqual(bound["status"], "blocked")
            self.assertNotIn("Weight", bound["values"])
            self.assertFalse(bound["provenance"][-1]["reference_match"])
            self.assertIn("selected PAN model", bound["issues"][0]["message"])
            preview = _preview({**draft, "declarations": declarations})
            self.assertEqual(preview["status"], "blocked")
            self.assertFalse(preview["component_created"])





class AsBuiltWiringTests(unittest.TestCase):
    def solve(self, wiring, target=None, **options):
        equipment = dict(ports=2, module_kw=0.5, ac_kw=20, hot_vmp=36, cold_vmp=42, cold_voc=50,
                         v_min=300, v_max=900, v_abs=1000, i_mppt=24, isc_mppt=30, idc=50,
                         hot_imp=10, hot_isc=11, connectors=4)
        with patch("pvsyst_auto.engineering.wiring_search._equipment", return_value=equipment) as lookup:
            result = solve_wiring(None, pan_name="Installed.PAN", ond_name="Installed.OND", target_dc_kw=target,
                                  wiring={"purpose": "as_built", **wiring}, **options)
            if lookup.called:
                self.assertEqual(lookup.call_count, 1)
                self.assertEqual(lookup.call_args.args[1:3], ("Installed.PAN", "Installed.OND"))
            return result



    def test_conflicting_counts_and_unrepresentable_port_locks_fail_closed(self):
        locked = dict(module_count=40, inverter_count=1, modules_per_string=10, string_count=4)
        for change in (dict(string_count=3), dict(module_count=42), dict(inverter_count=2),
                       dict(modules_per_string=20), dict(available_slots=39), dict(combiner_boxes=3),
                       dict(strings_per_mppt=[1, 3]), dict(n_inv_mppt=1)):
            with self.subTest(change=change):
                result = self.solve({**locked, **change})
                self.assertEqual(result["status"], "blocked")
                self.assertIsNone(result["recommended"])
                self.assertFalse(result["alternatives"])
        for options in (dict(target=21, capacity_tolerance_pct=20), dict(strings_per_mppt=[1, 3]),
                        dict(allow_asymmetric_mppt=True), dict(catalog_selection={}), dict(n_inv_mppt=1)):
            self.assertEqual(self.solve(locked, **options)["status"], "blocked")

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
    def test_all_auxiliary_columns_bind_to_the_selected_model(self):
        draft = _draft(TABLE)
        self.assertEqual(draft["status"], "ready", draft["metadata"])
        self.assertEqual(draft["metadata"]["cell_technology"], "topcon")
        expected = dict(Height=2200, Width=1100, Depth=35, Weight=27, VMaxIEC=1500, VMaxUL=1000,
                        BifacialityFactor=80, muVocSpec=-0.27, MuISC=0.04, muPmpReq=-0.32,
                        NCelS=72, NCelP=2, NDiode=3)
        citations = {item["field"]: item for item in draft["declarations"]}
        for key, expected_value in expected.items():
            with self.subTest(field=key):
                self.assertEqual(citations[key]["value"], expected_value)
                self.assertIn(citations[key]["excerpt"], TABLE)
        self.assertEqual(citations["Weight"]["excerpt"], "Weight | 24 kg | 27 kg")
        first, metadata = extract_pan(TABLE, "PV-440")
        self.assertEqual(metadata["cell_technology"], "poly")
        self.assertEqual([first[key][0] for key in ("VMaxIEC", "VMaxUL", "Height", "Weight")], [1000, 600, 2100, 24])
        self.assertEqual(extract_pan(TABLE)[0], {})

    def test_section_without_stc_is_still_a_boundary(self):
        for text in (SECTIONS, "Model: PV-450" + SECTIONS.split("Model: PV-450")[1] + SECTIONS.split("Model: PV-450")[0]):
            fields, metadata = extract_pan(text, "PV-450")
            self.assertEqual(metadata["cell_technology"], "topcon")
            self.assertNotIn("cell_count", metadata)
            self.assertNotIn("inferred_half_cut_cells", metadata)
            self.assertEqual(fields["VMaxIEC"][0], 1500)
            self.assertEqual(fields["Height"][0], 2200)
            self.assertFalse({"Weight", "VMaxUL", "muVocSpec", "BifacialityFactor"} & fields.keys())
        self.assertEqual(extract_pan(SECTIONS, "PV-45")[0], {})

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

    def test_shared_and_malformed_rows_are_distinct(self):
        text = ("Dimensions: 2200 x 1100 x 35 mm\nModel | PV-440 | PV-450\nPmax | 440 W | 450 W\n"
                "Weight | 24 kg\nVMaxIEC | 1000 V | -\nBifaciality | 70% | 75% | 80%\n"
                "Common specifications\nVMaxUL: 600 V\n")
        fields, _ = extract_pan(text, "PV-450")
        self.assertEqual(fields["Height"][0], 2200)
        self.assertEqual(fields["VMaxUL"][0], 600)
        self.assertFalse({"VMaxIEC", "Weight", "BifacialityFactor"} & fields.keys())

    def test_family_preamble_has_individually_labelled_specs_not_model_columns(self):
        text = ("Dimensions: 2200 x 1100 x 35 mm | Weight: 27 kg | Maximum system voltage: 1500 V\n"
                "Temp Coeff Pmax: -0.28 %/C | Temp Coeff Voc: -0.23 %/C | Temp Coeff Isc: +0.045 %/C\n"
                "Bifaciality | 70% | 80%\nElectrical Characteristics (STC: 1000 W/m2 / NOCT: 800 W/m2)\n"
                "Module Type | PV-440 | PV-450\nPmax | 440 W | 450 W\n")
        fields, metadata = extract_pan(text, "PV-450")
        self.assertEqual(metadata["detected_models"], ["PV-440", "PV-450"])
        self.assertEqual([fields[key][0] for key in ("Width", "Weight", "VMaxIEC", "muVocSpec")], [1100, 27, 1500, -0.23])
        self.assertNotIn("BifacialityFactor", fields)

    def test_interleaved_and_reordered_tables_and_numeric_bins(self):
        text = ("Model | PV-440 | PV-450\nNOCT STC NOCT STC\nPmax | 330 W | 440 W | 340 W | 450 W\n"
                "VMaxIEC | 600 V | 1000 V | 600 V | 1500 V\nModel | PV-450 | PV-440\n"
                "Weight 27 kg 24 kg\nBifaciality | 0.80 | 0.70\n")
        fields, _ = extract_pan(text, "PV-450")
        self.assertEqual([fields[key][0] for key in ("PNom", "VMaxIEC", "Weight", "BifacialityFactor")],
                         [450, 1500, 27, 0.8])
        fields, _ = extract_pan("Pmax | 440 W | 450 W\nWeight | 24 kg | 27 kg", "PV-450")
        self.assertEqual(fields["Weight"][0], 27)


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

    def test_only_confirmed_uniform_reconstruction_is_recommended(self):
        locked = dict(module_count=40, inverter_count=1)
        ambiguous = self.solve(locked)
        self.assertEqual(ambiguous["status"], "needs_review")
        self.assertIsNone(ambiguous["recommended"])
        self.assertEqual({item["series_modules"] for item in ambiguous["alternatives"]}, {10, 20})
        for constraints in (dict(**locked, string_count=4), dict(**locked, modules_per_string=10),
                            dict(string_count=4, modules_per_string=10, inverter_count=1)):
            result = self.solve(constraints)
            self.assertEqual(result["status"], "ready", result["issues"])
            plan = result["recommended"]
            self.assertEqual((plan["series_modules"], plan["string_count"], plan["inverter_count"]), (10, 4, 1))
            self.assertEqual((plan["mppt_per_inverter"], plan["parallel_strings_per_mppt"]), (2, 2))
            self.assertFalse(result["alternatives"])

    def test_capacity_is_not_permission_to_replace_or_restring(self):
        for constraints in (dict(module_count=40, modules_per_string=10), dict(module_count=38, inverter_count=1)):
            result = self.solve(constraints)
            self.assertEqual(result["search"]["candidate_count"], 1)
            self.assertEqual(result["status"], "needs_review")
            self.assertIsNone(result["recommended"])
        self.assertEqual(self.solve({}, target=20)["status"], "blocked")
        self.assertEqual(self.solve(dict(purpose="new_design"), target=20)["status"], "ready")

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

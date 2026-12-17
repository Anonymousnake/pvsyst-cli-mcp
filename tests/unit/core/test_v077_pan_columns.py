"""PAN electrical columns must be tied to one model and literal STC evidence."""
import unittest

from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft

HEADER = "Model | PV-570 | PV-575 | PV-580 | PV-585 | PV-590"
STC = f"""LONGi TOPCon 144 half-cut cells
Dimensions: 2278 × 1134 × 30 mm
Electrical characteristics (STC)
{HEADER}
Pmax | 570 W | 575 W | 580 W | 585 W | 590 W
Vmp | 40 V | 41 V | 42 V | 43 V | 44 V
Imp | 13 A | 13.2 A | 13.4 A | 13.6 A | 13.8 A
{HEADER}
Voc | 50 V | 51 V | 52 V | 53 V | 54 V
Isc | 14 A | 14.1 A | 14.2 A | 14.3 A | 14.4 A
"""


def draft(text=STC, model="PV-585"):
    return extract_datasheet_draft(component_type="PAN", datasheet_text=text, model=model)


class PanColumns(unittest.TestCase):
    def test_column_isolation(self):
        for mode in ("NMOT", "NOCT", "Rear-gain", "Bifacial gain"):
            other = f"{mode}\n{HEADER}\nPmax | 400 W | 410 W | 420 W | 430 W | 440 W\n"
            result = draft(other + STC + other)
            self.assertEqual(result["status"], "ready", result["metadata"])
            self.assertEqual(result["selected_model_column"], 3)
            fields = result["extracted_fields"]
            self.assertEqual([fields[k]["value"] for k in ("PNom", "Vmp", "Imp", "Voc", "ISC")],
                             [585, 43, 13.6, 53, 14.3])
            self.assertEqual([fields[k]["value"] for k in ("Height", "Width", "Depth")], [2278, 1134, 30])
            self.assertEqual(result["metadata"]["cell_count"], 144)
            self.assertEqual(result["metadata"]["cell_technology"], "topcon")

    def test_unsigned_columns(self):
        for model in (None, "PV-500", "PV-58"):
            result = draft(model=model)
            self.assertEqual(result["status"], "ambiguous_model")
            self.assertTrue(result["ambiguities"])
            self.assertNotIn("PNom", result["extracted_fields"])

    def test_comma_and_heading_units(self):
        text = STC.replace("13.6", "13,6").replace("Vmp | 40 V | 41 V | 42 V | 43 V | 44 V",
                                                   "Vmp (V) | 40 | 41 | 42 | 43 | 44")
        result = draft(text)
        self.assertEqual(result["extracted_fields"]["Imp"]["value"], 13.6)
        self.assertEqual(result["extracted_fields"]["Vmp"]["value"], 43)
        self.assertEqual(result["status"], "incomplete_citations")
        self.assertEqual(set(result["missing_bindable_fields"]), {"Vmp", "Imp"})

    def test_bounded_excerpt(self):
        result = draft(STC.replace("Isc |", "x" * 24001 + "\nIsc |"))
        self.assertEqual(result["status"], "incomplete_citations")
        self.assertEqual(result["missing_bindable_fields"], ["ISC"])

    def test_power_only(self):
        text = STC.replace(HEADER, "").replace("Pmax | 570 W | 575 W | 580 W | 585 W | 590 W",
                                               "570 | 575 | 580 | 585 | 590 Wp")
        result = draft(text)
        self.assertEqual(result["extracted_fields"]["PNom"]["value"], 585)
        self.assertIn("PNom", result["missing_bindable_fields"])
        self.assertEqual(draft(text, None)["status"], "ambiguous_model")

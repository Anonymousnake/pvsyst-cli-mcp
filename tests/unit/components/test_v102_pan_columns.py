"""Synthetic BLIND-079 regressions for model-scoped PAN column selection."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components._pan_text import extract_pan
from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore


VERTEX = """Trina Solar
Vertex S+
Model | Vertex S+ TSM-NEG9R.28 445 W | Vertex S+ TSM-NEG9R.28 450 W
Pmax | 445 W | 450 W
Voc | 49.0 V | 49.2 V
Isc | 11.5 A | 11.6 A
Vmp | 41.0 V | 41.2 V
Imp | 10.86 A | 10.93 A
Cell technology | N-type TOPCon | N-type TOPCon
Dimensions | 1762 x 1134 x 30 mm | 1762 x 1134 x 30 mm
Weight | 21.0 kg | 21.0 kg
144 half-cut cells | 144 half-cut cells | 144 half-cut cells
Maximum system voltage (IEC) | 1500 V | 1500 V
Inverter CORE1
Thermal coefficient W/m2K
"""


def _preview(draft: dict) -> dict:
    with TemporaryDirectory() as directory:
        return build_sourced_component(
            ComponentStore(Path(directory)),
            component_type="PAN",
            new_name="vertex.PAN",
            manufacturer=draft["manufacturer"],
            model=draft["model"],
            sources=draft["sources"],
            declarations=draft["declarations"],
            dry_run=True,
            verbose=True,
        )


class V102PanColumnTests(unittest.TestCase):

    def test_supplier_pan_separate_units_require_literal_model_scoped_evidence(self) -> None:
        ratings = ("Manufacturer=Example\nModel=Lot-485\nPNom=485\nVmp=40.00\nImp=12.125\n"
                   "Voc=48.80\nIsc=12.805\nHeight_mm=2140\nWidth_mm=1130\n")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "Dispatch.PAN"
            path.write_text(ratings + "Units:\nW, V, A, mm. Coefficients in percent per C.\n", encoding="utf-8")
            draft = extract_datasheet_draft(component_type="PAN", datasheet_path=path, model="Lot-485")
        self.assertEqual(draft["status"], "ready", draft)
        source = draft["sources"]["datasheet_extract"]
        self.assertEqual(source["kind"], "site")
        self.assertFalse(draft["metadata"]["pan_provenance"]["manufacturer_evidence_fields"])
        for item in draft["declarations"]:
            self.assertIn(item["excerpt"], source["text"])
            self.assertIn("Units:", item["excerpt"])
        self.assertFalse(_preview(draft)["issues"])
        source["text"] = ratings
        self.assertTrue(_preview(draft)["issues"])
        for suffix in ("", "Units: W, kV, A, mm.", "Model=Lot-490\nUnits: W, V, A, mm."):
            draft = extract_datasheet_draft(component_type="PAN", datasheet_text=ratings + suffix, model="Lot-485")
            self.assertIn("Vmp", draft["missing_required_fields"])
        fields, _ = extract_pan(ratings.replace("Vmp=40.00", "Vmp=40.00\n[V]"), "Lot-485")
        self.assertEqual(fields["Vmp"][2:], ("Vmp=40.00\n[V]", "40.00", "V"))

    def test_joint_identity_selects_450_w_and_preview_exposes_review(self) -> None:
        fields, metadata = extract_pan(
            VERTEX,
            "Vertex S+ TSM-NEG9R.28 450 W",
            manufacturer="Trina Solar",
        )
        self.assertEqual(fields["PNom"][0], 450.0)
        self.assertEqual(fields["Voc"][0], 49.2)
        self.assertEqual(metadata["column_selection"]["candidate_columns"], [1])
        self.assertNotIn("CORE1", metadata["detected_models"])
        self.assertNotIn("W/m2K", metadata["detected_models"])

        draft = extract_datasheet_draft(
            component_type="PAN",
            datasheet_text=VERTEX,
            manufacturer="Trina Solar",
            model="Vertex S+ TSM-NEG9R.28 450 W",
        )
        self.assertEqual(draft["status"], "ready", draft)
        self.assertEqual(draft["extracted_fields"]["PNom"]["value"], 450.0)
        provenance = draft["metadata"]["pan_provenance"]
        self.assertEqual(provenance["field_status"]["NCelS"], "inferred")
        self.assertEqual(provenance["field_status"]["NCelP"], "inferred")
        self.assertEqual(provenance["field_status"]["NDiode"], "defaulted_requires_review")
        self.assertEqual(provenance["field_status"]["VMaxUL"], "defaulted_requires_review")
        self.assertEqual(provenance["field_status"]["Technol"], "manufacturer_material_evidence")

        preview = _preview(draft)
        self.assertEqual(preview["issues"], [], preview)
        self.assertEqual(preview["source_evidence"]["field_status"]["Technol"], "cited_exact_model")
        for field in ("NCelS", "NCelP", "NDiode", "VMaxUL"):
            self.assertEqual(preview["source_evidence"]["field_status"][field], "defaulted")
        self.assertTrue(any("1500 V maximum system limit is not UL certification" in item
                            for item in preview["source_evidence"]["limitations"]))
        self.assertEqual(preview["source_evidence"]["technology_fit"]["fitted_source"], "default_mono_si")

    def test_missing_power_duplicate_power_and_wrong_unit_fail_closed(self) -> None:
        fields, metadata = extract_pan(VERTEX, "TSM-NEG9R.28", manufacturer="Trina Solar")
        self.assertEqual(fields, {})
        self.assertTrue(any("Nominal power" in item for item in metadata["ambiguities"]))

        duplicate = VERTEX.replace(
            "Vertex S+ TSM-NEG9R.28 445 W | Vertex S+ TSM-NEG9R.28 450 W",
            "Vertex S+ TSM-NEG9R.28 450 W | Vertex S+ TSM-NEG9R.28 450 W",
        ).replace("Pmax | 445 W | 450 W", "Pmax | 450 W | 450 W")
        duplicate_fields, duplicate_meta = extract_pan(
            duplicate, "Vertex S+ TSM-NEG9R.28 450 W", manufacturer="Trina Solar"
        )
        self.assertEqual(duplicate_fields, {})
        self.assertTrue(duplicate_meta["ambiguities"])

        repeated = VERTEX.replace(
            "Model | Vertex S+ TSM-NEG9R.28 445 W | Vertex S+ TSM-NEG9R.28 450 W",
            "Model | TSM-NEG9R.28 | TSM-NEG9R.28",
        )
        repeated_fields, repeated_meta = extract_pan(
            repeated, "Vertex S+ TSM-NEG9R.28 450 W", manufacturer="Trina Solar"
        )
        self.assertEqual(repeated_fields["PNom"][0], 450.0)
        self.assertEqual(repeated_meta["selected_model_column"], 1)

        wrong_role = VERTEX.replace(
            "Model | Vertex S+ TSM-NEG9R.28 445 W | Vertex S+ TSM-NEG9R.28 450 W",
            "Model | CORE1 | W/m2K",
        )
        wrong_fields, wrong_meta = extract_pan(wrong_role, "CORE1")
        self.assertEqual(wrong_fields, {})
        self.assertFalse({"CORE1", "W/m2K"} & set(wrong_meta["detected_models"]))

        parsed = extract_datasheet_draft(
            component_type="PAN",
            datasheet_text=VERTEX,
            manufacturer="Trina Solar",
            model="Vertex S+ TSM-NEG9R.28 445 W",
        )
        self.assertEqual(parsed["extracted_fields"]["PNom"]["value"], 445.0)
        self.assertNotEqual(parsed["extracted_fields"]["Voc"]["value"], 49.2)


if __name__ == "__main__":
    unittest.main()

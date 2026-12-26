import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.api import projects
from pvsyst_auto.components._ond_text import extract_ond
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from pvsyst_auto.workflows._schedule_csv import read_schedule_csv


OND_BASE = """Acme 69S
Nominal AC Power: 75 kW
Grid Voltage: 480 V 3-phase
MPPT Voltage Range: 295-500 V
Maximum DC Voltage: 600 V
Max Efficiency: 97.0%
"""


def ond_text(topology: str) -> str:
    return OND_BASE + topology + "\n"


class OndTopologyTests(unittest.TestCase):
    def preview(self, text: str):
        with tempfile.TemporaryDirectory() as root, patch.object(projects, "components", return_value=ComponentStore(Path(root))):
            return projects.pvsyst_build_sourced_component(
                "OND", "v102-topology.OND", "Acme", "69S", datasheet_text=text, verbose=True,
            )

    def test_semantic_one_socket_derives_bound_twelve_inputs(self):
        text = ond_text("Independent MPPTs per unit: 12, each with one socket")
        fields, metadata = extract_ond(text, "69S")
        self.assertEqual(fields["NbMPPT"][0], 12)
        self.assertEqual(metadata["topology"]["socket_count"], 1)
        draft = extract_datasheet_draft(component_type="OND", datasheet_text=text, manufacturer="Acme", model="69S")
        self.assertEqual({declaration["field"] for declaration in draft["declarations"]},
                         {"PNomConv", "VOutConv", "VMppMin", "VMPPMax", "VAbsMax", "EfficMax", "phases", "NbMPPT"})
        self.assertEqual(draft["metadata"]["derived_fields"]["NbInputs"]["value"], 12)
        built = self.preview(text)
        self.assertEqual(built["issues"], [], built)
        self.assertEqual(built["requested_fields"]["NbInputs"], "12.0")
        self.assertNotIn("NbInputs", built["defaulted_fields"])
        self.assertEqual(built["topology_derivation"]["derived_inputs"], 12)

    def test_alternate_model_does_not_steal_two_socket_column(self):
        text = ond_text(
            "Model | Other-69S | 69S\n"
            "Independent MPPTs per unit | 12, each with two sockets | 12, each with one socket"
        )
        fields, metadata = extract_ond(text, "69S")
        self.assertEqual(fields["NbMPPT"][0], 12)
        self.assertEqual(metadata["topology"]["socket_count"], 1)

    def test_total_and_per_tracker_conflict_blocks_instead_of_defaulting(self):
        text = ond_text(
            "Independent MPPTs per unit: 12, each with two sockets\n"
            "Total DC inputs: 12 inputs"
        )
        fields, metadata = extract_ond(text, "69S")
        self.assertNotIn("NbInputs", fields)
        self.assertIn("NbInputs", metadata["ambiguous_fields"])
        built = self.preview(text)
        self.assertTrue(any("Total inputs disagree" in issue["message"] for issue in built["issues"]))
        self.assertNotIn("NbInputs", built.get("defaulted_fields", {}))

    def test_explicit_mppt_and_input_units_are_independent_citations(self):
        fields, _ = extract_ond(ond_text("12 MPPT / 12 inputs"), "69S")
        self.assertEqual(fields["NbMPPT"][4], "MPPT")
        self.assertEqual(fields["NbInputs"][4], "inputs")
        built = self.preview(ond_text("12 MPPT / 12 inputs"))
        self.assertFalse(built["issues"])
        for field in ("NbMPPT", "NbInputs"):
            self.assertEqual(float(built["requested_fields"][field]), 12)
            self.assertNotIn(field, built["defaulted_fields"])


class ScheduleCsvTests(unittest.TestCase):
    def test_semicolon_schedule_binds_through_design_sources(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        path = root / "UserData" / "schedule.csv"
        path.parent.mkdir(exist_ok=True)
        spec = {"design_sources": {"inspect_only": True, "sources": [
            {"id": "schedule", "kind": "schedule", "path": "UserData/schedule.csv"}
        ]}}
        source = 'field;value\nsite name;"West;Roof"\nlatitude;35 °\n'
        path.write_text(source, encoding="utf-8")
        report = resolve_design_facts(root, spec)[1]
        self.assertFalse(report["issues"], report["issues"])
        self.assertIn("West;Roof", [fact["value"] for fact in report["facts"]])
        for invalid, reason in (("field;value\nlatitude;35;extra\n", "row 2"),
                                ("field;note;value\nmode;ok;12\nbad;row\n", "row 3.*expected 3")):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    read_schedule_csv(invalid)
                path.write_text(invalid, encoding="utf-8")
                self.assertRegex(str(resolve_design_facts(root, spec)[1]["issues"]), reason)

    def test_semicolon_schedule_supports_quotes_and_positions(self):
        delimiter, rows = read_schedule_csv('field;note;value\nmode;"north;east";12\n')
        self.assertEqual(delimiter, ";")
        self.assertEqual(rows[1], (2, ["mode", "north;east", "12"]))
        comma_delimiter, comma_rows = read_schedule_csv('field,note,value\nmode,"north,east",12\n')
        self.assertEqual(comma_delimiter, ",")
        self.assertEqual(comma_rows[1][0], 2)


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pvsyst_auto.workflows._input_resolution import resolve_project_inputs


class IntakeConflictTests(unittest.TestCase):
    def resolve(self, documents):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "UserData").mkdir()
        sources = []
        for index, (name, text) in enumerate(documents):
            (root / "UserData" / name).write_text(text, encoding="utf-8")
            sources.append({"id": f"source{index}", "path": f"UserData/{name}", "kind": "design"})
        _, report = resolve_project_inputs(SimpleNamespace(workspace=root), {
            "design_sources": {"sources": sources, "inspect_only": True}
        })
        return report

    def test_same_line_coordinates_are_facts_with_citations(self):
        report = self.resolve([("site.txt", "Latitude: 51.234 N, Longitude: 4.567 E, Elevation: 12 m\n")])
        facts = {fact["field"]: fact for fact in report["facts"]}
        self.assertEqual(facts["weather.latitude"]["value"], 51.234)
        self.assertEqual(facts["weather.longitude"]["value"], 4.567)
        self.assertEqual(facts["weather.altitude"]["value"], 12)
        self.assertEqual(facts["weather.latitude"]["source"]["line"], 1)
        self.assertEqual(facts["weather.latitude"]["source"]["source_id"], "source0")
        self.assertFalse(report["issues"], report["issues"])

    def test_exact_fit_and_one_incorrect_schedule_total(self):
        text = ("20 strings x 500 W\nMinimum DC capacity: 160 kWp\n15-20 modules/string\n"
                "2s modules across at 1 m with 0.020 m gaps\nMaximum row width: 32.62 m\n")
        self.assertFalse(self.resolve([("width.txt", text)])["conflicts"])
        report = self.resolve([("wrong.txt", "16 strings x 17 modules x 560 W = 142.800 kWp\n")])
        self.assertTrue(any("152.32 kWp" in item["message"] for item in report["conflicts"]))

    def test_coordinates_do_not_suppress_unrelated_malformed_tables(self):
        text = "Latitude: 50 N, Longitude: 10 E\n| field | value |\n| string_count | 20 | extra |\n"
        self.assertIn("width", str(self.resolve([("broken.txt", text)])["issues"]))

    def test_x1_quantity_and_row_geometry_conflict_is_blocking_and_cited(self):
        report = self.resolve([("x1.txt", "20 strings x 455 W\nMinimum DC capacity: 170 kWp\n15-20 modules/string\n2s modules across at 1.134 m with 0.020 m gaps\nMaximum row width: 37.2 m\n")])
        self.assertTrue(any(item["field"] == "row_width_limit_m" for item in report["conflicts"]))
        message = next(item["message"] for item in report["conflicts"] if item["field"] == "row_width_limit_m")
        for text in ("16 modules/string", "145.6 kWp", "19 modules/string", "170 kWp", "6.632 m"):
            self.assertIn(text, message)
        self.assertTrue(any(fact["field"] == "string_length_min" and fact["value"] == 15 for fact in report["facts"]))
        self.assertTrue(any(fact["field"] == "string_length_max" and fact["value"] == 20 for fact in report["facts"]))

    def test_x2_circuit_state_and_schedule_alternatives_conflict(self):
        report = self.resolve([
            ("line.txt", "Circuit PA-36, Q7, MPPT 2, B: connected\n16 strings x 17 modules x 560 W = 152.320 kWp\n"),
            ("schedule.txt", "15 strings x 17 modules x 560 W = 142.800 kWp\n"),
            ("terminal.csv", "circuit,status\nPA-36,capped\n"),
        ])
        self.assertTrue(any(item["field"] == "wiring_status" for item in report["conflicts"]))
        self.assertTrue(any(item["field"] == "target_dc_kw" for item in report["conflicts"]))
        status_facts = [fact for fact in report["facts"] if fact["field"] == "wiring_status"]
        self.assertEqual({fact["scope"]["circuit_id"] for fact in status_facts}, {"PA-36"})
        self.assertIn("mppt", status_facts[0]["scope"])

    def test_consistent_states_and_repeated_quantities_do_not_conflict(self):
        report = self.resolve([
            ("line.txt", "Circuit PA-36, Q7, MPPT 2, B: connected\n16 strings x 17 modules x 560 W = 152.320 kWp\n"),
            ("schedule.txt", "16 strings x 17 modules x 560 W = 152.320 kWp\n"),
            ("terminal.csv", "circuit,status\nPA-36,connected\n"),
        ])
        self.assertFalse([item for item in report["conflicts"] if item["field"] in {"wiring_status", "target_dc_kw"}])


if __name__ == "__main__":
    unittest.main()

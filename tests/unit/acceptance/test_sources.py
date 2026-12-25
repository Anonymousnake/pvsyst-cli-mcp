"""Synthetic document acceptance through the component and design extraction APIs."""
import unittest
from pathlib import Path

from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.workflows.design_facts import resolve_design_facts

from .source_checks import assert_readings, resolved_facts


_PANEL = """Gannet solar modules, 144 half-cut cells
Dimensions: 2090 x 1040 x 35 mm
Electrical characteristics (STC)
Model | Crest-450 | Crest-450R
Voc | 49.1 V | 49.7 V
Isc | 11.62 A | 11.74 A
Pmax | 450 W | 455 W
Vmp | 41 V | 41.4 V
Imp | 10.98 A | 11.0 A
"""


class PanelEvidenceTests(unittest.TestCase):
    def test_each_sibling_has_its_own_stc_declarations(self):
        for model, column, expected in (
            ("Crest-450", 0, {"PNom": (450, "W"), "Voc": (49.1, "V"), "ISC": (11.62, "A"),
                              "Vmp": (41, "V"), "Imp": (10.98, "A")}),
            ("Crest-450R", 1, {"PNom": (455, "W"), "Voc": (49.7, "V"), "ISC": (11.74, "A"),
                               "Vmp": (41.4, "V"), "Imp": (11, "A")}),
        ):
            with self.subTest(model=model):
                draft = extract_datasheet_draft(component_type="PAN", datasheet_text=_PANEL, model=model)
                self.assertEqual(draft["status"], "ready", draft["physics_issues"])
                self.assertEqual(draft["metadata"]["selected_model"], model)
                self.assertEqual(draft["selected_model_column"], column)
                assert_readings(self, draft["extracted_fields"], expected)
                declarations = {item["field"]: item for item in draft["declarations"]}
                self.assertEqual(len(declarations), len(draft["declarations"]))
                assert_readings(self, declarations, expected)
                for field in expected:
                    citation = declarations[field]
                    self.assertEqual(draft["sources"][citation["source_id"]]["model"], model)
                    self.assertIn(citation["excerpt"], _PANEL)
                    self.assertIn(citation["source_value_text"], citation["excerpt"])
                    self.assertEqual(citation["source_unit_text"], expected[field][1])
                    self.assertEqual(float(citation["source_value_text"]), expected[field][0])

    def test_missing_or_unlisted_selector_never_picks_a_sibling(self):
        for model in (None, "Crest-450X"):
            with self.subTest(model=model):
                draft = extract_datasheet_draft(component_type="PAN", datasheet_text=_PANEL, model=model)
                self.assertEqual(draft["status"], "ambiguous_model")
                self.assertEqual(draft["metadata"]["detected_models"], ["Crest-450", "Crest-450R"])
                self.assertIsNone(draft["selected_model_column"])
                self.assertFalse(draft["declarations"])

    def test_unsupported_citation_is_distinct_from_missing_power(self):
        for row, status in (("Pmax (W) | 450 | 455", "incomplete_citations"),
                            ("Pmax | 450 W | TBD", "incomplete")):
            with self.subTest(row=row):
                text = _PANEL.replace("Pmax | 450 W | 455 W", row)
                draft = extract_datasheet_draft(component_type="PAN", datasheet_text=text, model="Crest-450R")
                self.assertEqual(draft["status"], status)
                self.assertEqual(draft["missing_required_fields"], ["PNom"])
                declarations = {item["field"]: item for item in draft["declarations"]}
                self.assertNotIn("PNom", declarations)
                assert_readings(self, declarations, {"Voc": (49.7, "V")})
                if status == "incomplete_citations":
                    self.assertEqual(draft["missing_bindable_fields"], ["PNom"])
                    assert_readings(self, draft["extracted_fields"], {"PNom": (455, "W")})
                else:
                    self.assertNotIn("PNom", draft["extracted_fields"])


_LIMITS = """| Section | Duty | Unit | Tor-28H | Tor-28 | Basis |
| Output | Maximum apparent | kVA | 34 | 31 | converter |
| Output | Maximum active | kW | 32 | 30 | unity PF |
| Input | Absolute ceiling | V DC | 1200 | 1050 | all ports |
"""
_RATINGS = _LIMITS + "| Output | Nominal active | W | 29500 | 28000 | rated nameplate |"
_NOMINAL = "inverter.nominal_ac_kw"
_FLEET = "inverter.total_nominal_ac_kw"


class InverterEvidenceTests(unittest.TestCase):
    def inspect_bundle(self, rating, *, table=_RATINGS, reverse=False, **selectors):
        sources = [
            {"id": "plate", "kind": "datasheet", "equipment": "inverter", "text": table},
            {"id": "plan", "kind": "schedule", "text": "Inverter count: 2\nDC cable length: 125 ft"},
            {"id": "stamp", "kind": "design", "text": f"Inverter model: Tor-28H\nRated AC power: {rating}"},
        ]
        if reverse:
            sources.reverse()
        config = {"sources": sources, "inspect_only": True, "inverter_model": "Tor-28H", **selectors}
        _, report = resolve_design_facts(Path.cwd(), {"design_sources": config})
        resolved = resolved_facts(self, report, sources)
        self.assertEqual(report["selection"]["inverter"], "Tor-28H")
        common = {
            "inverter.model": ("Tor-28H", ""), "inverter.max_ac_kw": (32, "kW"),
            "inverter.max_dc_voltage_v": (1200, "V"), "inverter_count": (2, ""), "dc_wire_length_m": (38.1, "m"),
        }
        assert_readings(self, resolved, common)
        self.assertEqual(resolved.keys() - {_NOMINAL, _FLEET}, common.keys())
        expected_rows = [
            ("plate", 1, "inverter.model"), ("plate", 3, "inverter.max_ac_kw"),
            ("plate", 4, "inverter.max_dc_voltage_v"), ("plan", 1, "inverter_count"),
            ("plan", 2, "dc_wire_length_m"), ("stamp", 1, "inverter.model"), ("stamp", 2, _NOMINAL),
        ]
        if table == _RATINGS:
            expected_rows.append(("plate", 5, _NOMINAL))
        rows = []
        for fact in report["facts"]:
            if fact["field"] == _FLEET:
                self.assertIs(fact, resolved.get(_FLEET))
                continue
            origin = fact["source"]
            self.assertIsInstance(origin, dict, fact["field"])
            rows.append((origin["source_id"], origin["line"], fact["field"]))
            if origin["source_id"] == "plate":
                self.assertEqual(origin["column"], "Tor-28H")
        self.assertCountEqual(rows, expected_rows)
        return report, resolved

    def assert_ratings(self, report, stamp):
        evidence = {fact["source"]["source_id"]: fact for fact in report["facts"] if fact["field"] == _NOMINAL}
        for source, expected in (("plate", ("29500", "W", 29.5)), ("stamp", stamp)):
            fact = evidence[source]
            self.assertEqual(fact["scope"]["model"], "Tor-28H")
            self.assertEqual(fact["unit"], "kW")
            self.assertEqual((fact["raw_value"], fact["raw_unit"], fact["value"]), expected)
        return {source: fact["id"] for source, fact in evidence.items()}

    def assert_fleet(self, resolved, nominal, total):
        assert_readings(self, resolved, {_NOMINAL: (nominal, "kW"), _FLEET: (total, "kW")})
        self.assertEqual(resolved[_FLEET]["status"], "derived")
        dependencies = [resolved["inverter_count"]["id"], resolved[_NOMINAL]["id"]]
        self.assertCountEqual(resolved[_FLEET]["depends_on"], dependencies)

    def test_second_column_cannot_be_attributed_to_a_sibling_note(self):
        sources = [
            {"id": "plate", "kind": "datasheet", "equipment": "inverter", "text": _RATINGS},
            {"id": "other", "kind": "design", "text": "Inverter model: Tor-28H\nRated AC power: 29.5 kW"},
        ]
        config = {"sources": sources, "inspect_only": True, "inverter_model": "Tor-28"}
        _, report = resolve_design_facts(Path.cwd(), {"design_sources": config})
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["conflicts"], [])
        resolved = resolved_facts(self, report, sources)
        assert_readings(self, resolved, {"inverter.model": ("Tor-28", ""), _NOMINAL: (28, "kW"),
                                         "inverter.max_ac_kw": (30, "kW"), "inverter.max_dc_voltage_v": (1050, "V")})
        origin = resolved[_NOMINAL]["source"]
        self.assertEqual((origin["source_id"], origin["column"], origin["line"]), ("plate", "Tor-28", 5))
        origin["source_id"] = "other"
        with self.assertRaisesRegex(AssertionError, _NOMINAL):
            resolved_facts(self, report, sources)

    def test_equivalent_watts_and_megawatts_corroborate_in_either_order(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                report, resolved = self.inspect_bundle("0.0295 MW", reverse=reverse)
                self.assertEqual(report["issues"], [])
                self.assertEqual(report["conflicts"], [])
                self.assert_ratings(report, ("0.0295", "MW", 29.5))
                self.assert_fleet(resolved, 29.5, 59)

    def test_disagreement_blocks_fleet_until_explicitly_resolved(self):
        for choice, nominal, total in ((None, None, None), ("plate", 29.5, 59), ("stamp", 28, 56)):
            for reverse in (False, True):
                with self.subTest(choice=choice, reverse=reverse):
                    selectors = {"inverter_rating_source": choice} if choice else {}
                    report, resolved = self.inspect_bundle("28 kW", reverse=reverse, **selectors)
                    references = self.assert_ratings(report, ("28", "kW", 28))
                    conflict, = report["conflicts"]
                    self.assertEqual(conflict["field"], _NOMINAL)
                    self.assertCountEqual(conflict["facts"], references.values())
                    if choice is None:
                        self.assertEqual([item["field"] for item in report["issues"]], [_NOMINAL])
                        self.assertNotIn("selected", conflict)
                        self.assertNotIn(_NOMINAL, resolved)
                        self.assertNotIn(_FLEET, resolved)
                    else:
                        self.assertEqual(report["issues"], [])
                        self.assertIn(_NOMINAL, [item["field"] for item in report["warnings"]])
                        self.assertEqual(conflict["selected"], references[choice])
                        self.assertEqual(resolved[_NOMINAL]["id"], references[choice])
                        self.assert_fleet(resolved, nominal, total)

    def test_neither_apparent_nor_maximum_power_establishes_nominal(self):
        for rating, status in (("TBD", "unknown"), ("29.5 kVA", "invalid")):
            with self.subTest(rating=rating):
                report, resolved = self.inspect_bundle(rating, table=_LIMITS)
                issues = [item["field"] for item in report["issues"]]
                self.assertEqual(issues, [_NOMINAL] if status == "invalid" else [])
                if status == "unknown":
                    self.assertIn(_NOMINAL, [item["field"] for item in report["questions"]])
                fact, = [item for item in report["facts"] if item["field"] == _NOMINAL]
                self.assertEqual((fact["status"], fact["raw_value"], fact["value"]), (status, rating, None))
                self.assertEqual(fact["source"]["source_id"], "stamp")
                self.assertNotIn(_NOMINAL, resolved)
                self.assertNotIn(_FLEET, resolved)

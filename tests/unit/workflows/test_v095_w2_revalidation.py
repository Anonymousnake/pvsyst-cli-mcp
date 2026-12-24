"""Offline checks for equipment-backed design facts and physical port mapping."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
from pvsyst_auto.workflows._project_intake import bind_equipment, decision_brief
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests.unit.core.test_components import OND, PAN


_IDENTITY = """Module manufacturer: Lab
Module model: 440W
Inverter manufacturer: Lab
Inverter model: 50kW
"""
_RATINGS = """Module STC power: 440 Wp
Voc: 49.6 V
Vmp: 42.1 V
Isc: 11.05 A
Imp: 10.45 A
Inverter nominal AC power: 50 kW
Maximum AC power: 50 kW
Maximum DC voltage: 1500 V
MPPT minimum voltage: 200 V
MPPT maximum voltage: 1000 V
MPPT count: 2
"""
_WIRING = """Modules per string: 18
String S1 -> INV1/MPPT2
String S2 -> INV1/MPPT1
String S3 -> INV1/MPPT2
"""


def _config(text, *, match=False):
    return {"match_components": match, "sources": [{"id": "schedule", "kind": "schedule", "text": text}]}


def _resolved(report):
    by_id = {fact["id"]: fact for fact in report["facts"]}
    return {field: by_id[ref] for field, ref in report["resolved"].items()}


class EquipmentRevalidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.pan = self.root / "ComposPV" / "PVmodules" / "Panel.PAN"
        self.ond = self.root / "ComposPV" / "Inverters" / "Converter.OND"
        self.pan.parent.mkdir(parents=True)
        self.ond.parent.mkdir(parents=True)
        self.pan.write_text(PAN, encoding="utf-8")
        self.ond.write_text(OND.replace("End of PVObject pvGInverter", "  NbMPPT=2\nEnd of PVObject pvGInverter"), encoding="utf-8")

    def _resolve(self, text, *, explicit=False, **spec):
        config = _config(_IDENTITY + (_RATINGS if explicit else "") + text, match=not explicit)
        return resolve_project_inputs(SimpleNamespace(workspace=self.root), {"design_sources": config, **spec})

    def test_zero_prior_ratings_match_and_rebind_with_stable_citations(self):
        config = _config(_IDENTITY + _WIRING, match=True)
        spec, report = resolve_design_facts(self.root, {"design_sources": config})
        decision_brief(spec, report)
        self.assertNotIn("target_dc_kw", report["resolved"])
        self.assertNotIn("inverter.nominal_ac_kw", report["resolved"])
        bind_equipment(self.root, config, spec, report)
        self.assertEqual(report["issues"], [])
        self.assertEqual(spec["target_dc_kw"], 23.76)
        self.assertEqual(spec["subarrays"][0]["strings_per_mppt"], [1, 2])
        resolved = _resolved(report)
        for field, expected, unit, path in (
            ("module.pnom_wp", 440, "Wp", self.pan), ("module.imp_a", 10.45, "A", self.pan),
            ("inverter.nominal_ac_kw", 50, "kW", self.ond), ("inverter.max_dc_voltage_v", 1500, "V", self.ond),
        ):
            fact = resolved[field]
            self.assertEqual((fact["value"], fact["unit"], fact["status"]), (expected, unit, "native_component"))
            self.assertEqual(fact["source"], {"kind": "workspace_component", "path": path.name,
                                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            self.assertEqual(report["decisions"][field], {"fact": fact["id"], "level": "B"})
        for field, expected, dependencies in (
            ("target_dc_kw", 23.76, ["module_count", "module.pnom_wp"]),
            ("inverter.total_nominal_ac_kw", 50, ["inverter_count", "inverter.nominal_ac_kw"]),
            ("dc_ac_ratio", 0.4752, ["target_dc_kw", "inverter.total_nominal_ac_kw"]),
        ):
            fact = resolved[field]
            self.assertEqual(fact["value"], expected)
            self.assertEqual(fact["depends_on"], [resolved[key]["id"] for key in dependencies])
            self.assertEqual(report["decisions"][field], {"fact": fact["id"], "level": "C"})
        self.assertFalse({row["field"] for row in report["questions"]} & resolved.keys())
        before = deepcopy((spec, report))
        bind_equipment(self.root, config, spec, report)
        decision_brief(spec, report)
        self.assertEqual((spec, report), before)

    def test_equipment_paths_use_the_same_resolved_workspace_root(self):
        alias = self.root / "ComposPV" / ".."
        config = _config(_IDENTITY + _WIRING, match=True)
        spec, report = resolve_design_facts(alias, {"design_sources": config})
        bind_equipment(alias, config, spec, report)
        self.assertEqual(report["issues"], [])
        self.assertEqual([spec[role]["file_name"] for role in ("module", "inverter")], [self.pan.name, self.ond.name])

    def test_matched_and_explicit_ratings_produce_same_checks(self):
        text = _WIRING.replace(": 18", ": 32") + (
            "String S4 -> INV1/MPPT3\nMax operating current per MPPT: 20 A\n"
            "Max short circuit current per MPPT: 22 A\nAvailable area: 100 m2\n"
            "AC capacity: 40 kW\nGrid export limit: 39 kW\n"
        )
        explicit_spec, explicit = self._resolve(text, explicit=True)
        matched_spec, matched = self._resolve(text)
        self.assertNotIn("subarrays", explicit_spec)
        self.assertNotIn("subarrays", matched_spec)
        self.assertNotIn("subarrays", matched["applied"])
        self.assertEqual(matched["issues"], explicit["issues"])
        self.assertEqual(matched["topology"], explicit["topology"])
        self.assertEqual(matched["decision_summary"]["unresolved"], sorted({
            "inverter.mppt_max_operating_current_a", "inverter.mppt_max_short_circuit_current_a",
            "inverter.mppt_max_v", "inverter.max_dc_voltage_v", "used_mppt_count",
            "ac_capacity_kw", "grid_export_limit_kw", "available_area_m2",
        }))
        self.assertEqual([(item["rule"], item["field"]) for item in matched["conflict_impacts"]],
                         [(item["rule"], item["field"]) for item in explicit["conflict_impacts"]])
        self.assertEqual(len(matched["conflicts"]), 8)
        ids = {fact["id"] for fact in matched["facts"]}
        for conflict in matched["conflicts"]:
            self.assertTrue(set(conflict["facts"]) <= ids)
            self.assertGreaterEqual(len(conflict["facts"]), 2)

    def test_partial_rating_and_grid_reduction_denominators(self):
        text = "Module STC power: 440 Wp\nModule count: 3000\nInverter count: 25\nGrid export limit: 1000 kW\n"
        config = _config(_IDENTITY + text, match=True)
        spec, report = self._resolve(text)
        resolved = _resolved(report)
        self.assertEqual(resolved["module.pnom_wp"]["source"]["source_id"], "schedule")
        self.assertEqual(resolved["dc_ac_ratio"]["value"], 1.056)
        self.assertEqual(len([fact for fact in report["facts"] if fact["field"] == "target_dc_kw"]), 1)
        impact, = report["conflict_impacts"]
        self.assertEqual(impact["rule"], "inverter_ac_vs_grid_limit")
        self.assertEqual(impact["metrics"]["excess_pct"], 25.0)
        self.assertEqual(impact["impact_scenarios"][0]["ac_reduction_pct"], 20.0)
        self.assertEqual(report["top_decision_question"]["field"], "grid_export_limit_kw")
        before = deepcopy((spec, report))
        bind_equipment(self.root, config, spec, report)
        self.assertEqual((spec, report), before)

    def test_late_dc_conflict_does_not_leave_approved_target_or_ratio(self):
        text = "DC capacity: 60 kWp\nModule count: 100\nInverter count: 1\nInverter nominal AC power: 50 kW\n"
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                spec, report = self._resolve(text, explicit=explicit, purpose="as_built")
                self.assertNotIn("target_dc_kw", spec)
                self.assertNotIn("target_dc_kw", report["applied"])
                self.assertNotIn("target_dc_kw", report["decisions"])
                self.assertNotIn("dc_ac_ratio", report["resolved"])
                self.assertEqual(report["decision_summary"]["unresolved"], ["target_dc_kw"])
                spec, report = self._resolve(text, explicit=explicit, purpose="new_design")
                self.assertEqual(report["issues"], [])
                self.assertEqual(spec["target_dc_kw"], 60)
                self.assertEqual(report["capacity_difference_kw"], -16)
                self.assertEqual(len([row for row in report["warnings"] if row["field"] == "target_dc_kw"]), 1)

    def test_nonmatching_rating_cannot_be_silently_overwritten(self):
        config = _config(_IDENTITY + "Inverter nominal AC power: 55 kW\nInverter count: 2\n", match=True)
        spec, report = resolve_design_facts(self.root, {"design_sources": config})
        bind_equipment(self.root, config, spec, report)
        self.assertNotIn("file_name", spec["inverter"])
        self.assertEqual(_resolved(report)["inverter.total_nominal_ac_kw"]["value"], 110)
        self.assertEqual(report["decision_summary"]["unresolved"], ["inverter"])
        before = deepcopy(report)
        bind_equipment(self.root, config, spec, report)
        self.assertEqual(report, before)

    def test_refresh_replaces_reference_warning_and_preserves_existing_warnings_once(self):
        for supplied in ("", "Module STC power: 440 Wp\n"):
            with self.subTest(supplied=supplied):
                _, report = self._resolve(_WIRING + supplied + "DC capacity: 200 kWp\n", purpose="new_design")
                warnings = {item["field"]: item["message"] for item in report["warnings"]}
                self.assertEqual(len(report["warnings"]), 2)
                self.assertIn("440 Wp", warnings["string_connection"])
                self.assertIn("23.76 kWp", warnings["target_dc_kw"])

    def test_too_few_matched_ports_withdraws_only_automatic_wiring(self):
        text = _WIRING + "String S4 -> INV1/MPPT3\nDC wiring equivalent resistance: 5 mΩ\n"
        spec, report = self._resolve(text)
        self.assertEqual(report["decision_summary"]["unresolved"], ["used_mppt_count"])
        self.assertNotIn("subarrays", spec)
        self.assertNotIn("dc_wiring", spec.get("losses", {}))
        self.assertIn("losses.dc_wiring", {row["field"] for row in report["questions"]})
        explicit = [{"label": "A", "n_mod_serie": 18, "n_string_ch": 4, "n_inverter": 1,
                     "n_inv_mppt": 3, "strings_per_mppt": [1, 2, 1]}]
        spec, report = self._resolve(text, subarrays=explicit)
        self.assertEqual(spec["subarrays"], explicit)
        self.assertEqual(report["decision_summary"]["unresolved"], ["used_mppt_count"])

    def test_declared_ac_capacity_is_not_a_grid_limit(self):
        for rating, grid, expected in (
            (99, None, []), (101, None, []), (98.99, None, ["ac_capacity_kw"]),
            (101.01, 110, ["ac_capacity_kw"]), (100, 90, ["grid_export_limit_kw"]),
            (125, 100, ["ac_capacity_kw", "grid_export_limit_kw"]),
        ):
            with self.subTest(rating=rating, grid=grid):
                text = f"Installed AC capacity: 100 kW\nInverter count: 1\nInverter nominal AC power: {rating} kW\n"
                if grid:
                    text += f"Grid export limit: {grid} kW\n"
                spec, report = resolve_design_facts(self.root, {"design_sources": _config(_IDENTITY + text)})
                decision_brief(spec, report)
                self.assertEqual(report["decision_summary"]["unresolved"], expected)
                self.assertEqual(len(report["conflict_impacts"]), len(expected))
                if "ac_capacity_kw" in expected:
                    self.assertEqual(report["top_decision_question"]["field"], "ac_capacity_kw")
                    self.assertEqual(report["top_decision_question"]["priority"], "blocker")
                    self.assertEqual(report["conflict_impacts"][0]["metrics"]["tolerance_kw"], 1)
                    self.assertEqual(report["conflicts"][0]["facts"], [report["resolved"][field] for field in
                                     ("ac_capacity_kw", "inverter.total_nominal_ac_kw")])


class PortOrderTests(unittest.TestCase):
    def _resolve(self, labels, explicit=None):
        lines = ["Modules per string: 18"]
        for label, count in labels:
            for index in range(count):
                lines.append(f"String S{label}_{index} -> INV1/MPPT{label}")
        spec = {"design_sources": _config("\n".join(lines))}
        if explicit:
            spec["subarrays"] = [{"n_mod_serie": 18, "n_string_ch": sum(explicit), "n_inverter": 1,
                                  "n_inv_mppt": len(explicit), "strings_per_mppt": explicit}]
        result, report = resolve_design_facts(Path("."), spec)
        decision_brief(result, report)
        return result, report

    def test_ten_ports_use_the_same_numeric_order_for_both_paths(self):
        labels = [(str(index), 2 if index == 10 else 1) for index in range(10, 0, -1)]
        allocation = [1] * 9 + [2]
        for explicit in (None, allocation):
            spec, report = self._resolve(labels, explicit)
            self.assertEqual(report["issues"], [])
            self.assertEqual(list(report["topology"]["mppt_allocation"]), [f"inv1/{index}" for index in range(1, 11)])
            self.assertEqual(spec["subarrays"][0]["strings_per_mppt"], allocation)
        _, report = self._resolve(labels, [1, 2] + [1] * 8)
        self.assertEqual(report["decision_summary"]["unresolved"], ["subarrays.0.strings_per_mppt"])

    def test_uncertain_port_order_requires_confirmation_for_both_paths(self):
        for last in ("3", "A", "01", "0"):
            for explicit in (None, [2, 1]):
                with self.subTest(last=last, explicit=explicit):
                    spec, report = self._resolve([("1", 1), (last, 2)], explicit)
                    self.assertEqual(report["issues"], [])
                    self.assertTrue(any("Confirm physical MPPT order" in row["message"] for row in report["questions"]))
                    self.assertEqual(bool(spec.get("subarrays")), bool(explicit))

    def test_feeder_summary_corroborates_or_conflicts_without_double_counting(self):
        for count in (1, 2):
            text = f"String S1 -> INV1/MPPT1\nfeeder_summary: INV1/MPPT 1: {count}\n"
            _, report = resolve_design_facts(Path("."), {"design_sources": _config(text)})
            if count == 1:
                fact = _resolved(report)["string_count"]
                self.assertEqual(fact["value"], 1)
                self.assertEqual(len(fact["depends_on"]), 2)
            else:
                self.assertEqual(report["conflicts"][0]["field"], "feeder_summary")
                self.assertNotIn("string_count", report["resolved"])

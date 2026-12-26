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

    def test_equipment_paths_use_the_same_resolved_workspace_root(self):
        alias = self.root / "ComposPV" / ".."
        config = _config(_IDENTITY + _WIRING, match=True)
        spec, report = resolve_design_facts(alias, {"design_sources": config})
        bind_equipment(alias, config, spec, report)
        self.assertEqual(report["issues"], [])
        self.assertEqual([spec[role]["file_name"] for role in ("module", "inverter")], [self.pan.name, self.ond.name])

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

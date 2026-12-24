"""DXF evidence must cover the selected boundary and count each excluded region once."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.api import simulation
from pvsyst_auto.api.schemas import SingleDesignRequest
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests.unit.workflows.test_v093_multisource_extraction import _ascii_dxf, _lwpoly, _resolved_values


def _box(layer, left, bottom, right, top):
    return _lwpoly(layer, [(left, bottom), (right, bottom), (right, top), (left, top)])


class DxfGeometryAreaTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.pad = _box("Plots", 0, 0, 18, 12)

    def source(self, entities):
        drawing = self.workspace / "sheet.dxf"
        drawing.write_text(_ascii_dxf(entities), encoding="ascii")
        return {"id": "drawing", "kind": "layout", "path": drawing.name}

    def resolve(self, entities, *, boundary="Plots", other_sources=()):
        source = self.source(entities)
        source["dxf_layers"] = {"boundary": boundary, "exclusions": "Ducts"}
        _, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": [source, *other_sources]}})
        return report

    def inspect(self, entities, boundary=None):
        source = self.source(entities)
        if boundary is not None:
            source["dxf_layers"] = {"boundary": boundary}
        request = SingleDesignRequest.model_validate({"design_sources": {
            "inspect_only": True, "sources": [source], "select_sources": {"available_area_m2": "drawing"},
        }})
        store = SimpleNamespace(workspace=self.workspace)
        with (
            patch.object(simulation, "variant_store", return_value=store),
            patch.object(simulation, "cli", side_effect=AssertionError),
        ):
            return simulation.pvsyst_simulate_design(request, dry_run=True)

    def test_public_inspection_cannot_select_incomplete_drawing_area(self):
        main = _box("ROOF_MAIN", 0, 0, 14, 10)
        remote = _box("ROOF_MAIN", 26, 0, 32, 6)
        side = _box("ROOF_SIDE", 26, 0, 32, 6)
        open_side = side.replace("70\n1\n", "70\n0\n", 1)
        both = ["ROOF_MAIN", "ROOF_SIDE"]
        cases = [
            ("automatic", [main, remote], None),
            ("reversed", [remote, main], "ROOF_MAIN"),
            ("touching", [main, _box("ROOF_MAIN", 14, 1, 18, 6)], "ROOF_MAIN"),
            ("both layers", [side, main], both),
            ("missing layer", [main], both),
            ("open layer", [main, open_side], both),
        ]
        for label, entities, selection in cases:
            with self.subTest(label=label):
                result = self.inspect(entities, selection)
                self.assertEqual(result["status"], "blocked")
                self.assertIn("design_sources.sources.drawing", {issue["field"] for issue in result["issues"]})
                report = result["design_facts"]
                self.assertNotIn("dxf_summary", report["sources"][0])
                self.assertEqual(report["facts"], [])
                self.assertEqual(report["resolved"], {})

    def test_public_inspection_can_select_one_smaller_building(self):
        main = _box("ROOF_MAIN", 0, 0, 14, 10)
        side = _box("ROOF_SIDE", 26, 0, 32, 6)
        result = self.inspect([main, side], [" roof_side "])
        self.assertEqual(result["status"], "inspected")
        values = _resolved_values(result["design_facts"])
        self.assertEqual(values["available_area_m2"], 36)
        self.assertEqual(values["roof_length_m"], 6)
        self.assertEqual(values["roof_width_m"], 6)

    def test_disjoint_pads_on_selected_layer_emit_no_site_facts(self):
        small_pad = _box("Plots", 25, 0, 33, 7)
        note = {"id": "notes", "kind": "layout", "text": "Tilt: 17 deg"}
        for selection, polygons in (("Plots", [self.pad, small_pad]), (["Plots"], [small_pad, self.pad])):
            with self.subTest(selection=selection):
                report = self.resolve(polygons, boundary=selection, other_sources=[note])
                self.assertTrue(report["issues"])
                issue = report["issues"][0]
                self.assertEqual(issue["field"], "design_sources.sources.drawing")
                self.assertIn("incomplete", issue["message"].casefold())
                self.assertIn("non-nested", issue["message"])
                self.assertIn("dxf_layers.boundary", issue["message"])
                self.assertNotIn("dxf_summary", report["sources"][0])
                self.assertEqual(_resolved_values(report), {"tilt": 17.0})
                self.assertEqual([fact["source"]["source_id"] for fact in report["facts"]], ["notes"])

    def test_rejected_boundary_cannot_leave_partial_site_facts(self):
        crossing = _lwpoly("Plots", [(24, 1), (30, 6), (24, 6), (30, 1)])
        report = self.resolve([self.pad, crossing])
        self.assertTrue(report["issues"])
        self.assertIn("invalid boundary", report["issues"][0]["message"])
        self.assertNotIn("dxf_summary", report["sources"][0])
        self.assertEqual(report["facts"], [])

    def test_wrong_boundary_layer_cannot_substitute_an_unmapped_polygon(self):
        report = self.resolve([self.pad], boundary="Other")
        self.assertTrue(report["issues"])
        self.assertIn("dxf_layers.boundary", report["issues"][0]["message"])
        self.assertNotIn("dxf_summary", report["sources"][0])
        self.assertEqual(report["facts"], [])

    def test_single_selected_pad_preserves_facts_despite_unrelated_geometry(self):
        report = self.resolve([self.pad, _box("Annex", 25, 0, 33, 7), _box("OBSTACLE", 2, 2, 3, 3)])
        self.assertEqual(report["issues"], [])
        self.assertEqual(_resolved_values(report), {
            "gross_area_m2": 216, "exclusion_area_m2": 0, "available_area_m2": 216,
            "roof_length_m": 18, "roof_width_m": 12, "obstacle_count": 1,
        })

    def test_net_area_subtracts_only_the_in_boundary_union(self):
        inside = _box("Ducts", 1, 1, 6, 5)
        cases = [
            ("contained", [inside], 20),
            ("disjoint", [inside, _box("Ducts", 8, 2, 11, 5)], 29),
            ("exterior", [_box("Ducts", 28, 4, 30, 9)], 0),
            ("touching outside", [_box("Ducts", 18, 4, 22, 9)], 0),
            ("touching inside", [_box("Ducts", 14, 4, 18, 9)], 20),
            ("partly outside", [_box("Ducts", 16, 3, 21, 8)], 10),
            ("duplicate", [inside, inside], 20),
            ("nested", [inside, _box("Ducts", 2, 2, 4, 4)], 20),
            ("overlap", [inside, _box("Ducts", 4, 3, 9, 7)], 36),
        ]
        for label, keepouts, excluded in cases:
            with self.subTest(label=label):
                report = self.resolve([self.pad, *keepouts])
                self.assertEqual(report["issues"], [])
                for values in (_resolved_values(report), report["sources"][0]["dxf_summary"]):
                    self.assertEqual(values["gross_area_m2"], 216)
                    self.assertEqual(values["exclusion_area_m2"], excluded)
                    self.assertEqual(values["available_area_m2"], 216 - excluded)

    def test_keepout_crossing_concave_notch_is_clipped_to_polygon_not_bounds(self):
        boundary = _lwpoly("Plots", [(0, 0), (12, 0), (12, 4), (5, 4), (5, 11), (0, 11)])
        report = self.resolve([boundary, _box("Ducts", 3, 2, 9, 7)])
        self.assertEqual(report["issues"], [])
        values = _resolved_values(report)
        self.assertEqual(values["gross_area_m2"], 83)
        self.assertEqual(values["exclusion_area_m2"], 18)
        self.assertEqual(values["available_area_m2"], 65)

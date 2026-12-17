"""Coordinate provenance of the rooftop planner and final true-north scene."""
from __future__ import annotations

from copy import deepcopy
import math
from pathlib import Path
import unittest

from pvsyst_auto.scene._roof_audit import build_roof_coordinate_audit
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout

L_ROOF = [[0, 0], [30, 0], [30, 8], [10, 8], [10, 20], [0, 20]]
PANEL = {"width_m": 1.134, "length_m": 1.722, "nom_power": 450}
AC = {"kind": "building", "name": "AC", "origin_m": [5, 4, 4],
      "length_m": 2, "width_m": 1, "height_m": 1}


def plan(config, **kw):
    return plan_roof_auto_layout(workspace=Path("."), auto_layout=config,
                                 module_geometry=PANEL, modules_per_string=5, **kw)


def audit(p, anchor, verbose=False):
    return build_roof_coordinate_audit(
        house=p["house"], layout=p["layout"], obstacles=p["obstacles"],
        auto_layout_transform=p["coordinate_transform"], source_azimuth_deg=anchor, verbose=verbose,
    )


def apply(affine, xy):
    return [a*xy[0] + b*xy[1] + t for a, b, t in affine["matrix_2x3"]]


class RoofCoordinateAuditTests(unittest.TestCase):
    def test_l_roof_offset_obstacle_no_double_turn(self):
        cfg = {"roof": {"roof_polygon": L_ROOF}, "azimuth_deg": 18.5}
        before = deepcopy((cfg, AC))
        p = plan(cfg, existing_obstacles=[AC])
        self.assertEqual((cfg, AC), before)
        snapshot = deepcopy(p)
        frame, result = audit(p, 198.5)
        self.assertEqual(p, snapshot)
        self.assertEqual(p["summary"]["coordinate_transform"], p["coordinate_transform"])
        self.assertNotIn("coordinate_transform", p["layout"])
        center = [80/6, 56/6]
        self.assertEqual(frame["rotation_center_xy"], center)
        self.assertEqual(frame["rot_delta_deg"], 18.5)
        self.assertEqual(frame["turn_enu_deg"], -18.5)
        self.assertLess(frame["roundtrip_max_error_m"], 1e-6)
        for xy in [*L_ROOF, AC["origin_m"][:2]]:
            placed = apply(frame["forward"], xy)
            self.assertLess(math.dist(apply(frame["inverse"], placed), xy), 1e-6)
        self.assertLess(math.dist(placed, p["obstacles"][0]["origin_m"][:2]), 1e-6)
        # R(-a)(c + R(a)(p-c)) = p + R(-a)c - c.
        x, y = center
        a = math.radians(18.5)
        dx = math.cos(a)*x + math.sin(a)*y - x
        dy = -math.sin(a)*x + math.cos(a)*y - y
        for row, bbox in [
            (result["roof_meshes"][0], [dx, dy, 0, dx+30, dy+20, 4]),
            (result["obstacles"][0], [dx+5, dy+4, 4, dx+7, dy+5, 5]),
        ]:
            for got, expected in zip(row["bbox_enu_m"], bbox):
                self.assertLess(abs(got - expected), 1.5e-6)
            for angle in row["headings_true_north_deg"]:
                self.assertLess(abs(math.remainder(angle, 90)), 1e-4)
            self.assertNotIn("edges", row)
        table = result["pv_tables"][0]
        self.assertIn(108.5, [round(h, 5) for h in table["headings_true_north_deg"]])
        self.assertEqual(len(result["pv_tables"]), len(p["layout"]["tables"]))

    def test_existing_offset_mesh_and_flush_basis(self):
        for rise in (0.0, 5.0):
            house = {"kind": "mesh", "meshes": [{
                "name": "Deck", "vertices": [[100, 40, 5], [130, 40, 5], [130, 60, 5+rise], [100, 60, 5+rise]],
                "triangles": [[0, 1, 2], [0, 2, 3]],
            }]}
            mode = "roof_flush" if rise else "roof_flat_tilted"
            p = plan({"mode": mode, "roof": {"roof_mesh": "Deck"}, "azimuth_deg": 18.5}, existing_house=house)
            frame, _ = audit(p, 180)
            self.assertEqual(frame["origin_3d_xy"], [100, 40])
            self.assertAlmostEqual(frame["uv_center_xy"][1], math.hypot(20, rise)/2)
            self.assertEqual(frame["rotation_center_xy"], [115, 50])
            self.assertEqual(frame["world_center_xy"], [115, 50])
            if rise:
                self.assertEqual(frame["rot_delta_deg"], 0.0)
                self.assertEqual(frame["plane_basis"]["v_coordinate"], "along_slope")
                self.assertGreater(frame["plane_basis"]["v_hat"][2], 0)
            else:
                self.assertLess(math.dist(apply(frame["forward"], [100, 40]),
                                          p["house"]["meshes"][0]["vertices"][0][:2]), 1e-6)

    def test_optimized_and_dome(self):
        for mode in ("roof_flat_tilted", "roof_flat_dome"):
            p = plan({"mode": mode, "roof": {"length_m": 30, "width_m": 20, "roof_azimuth_deg": 11.5},
                      "azimuth_deg": 27.3, "auto_optimize_azimuth": True, "offset_search_steps": 1})
            chosen = p["summary"]["azimuth_optimization"]["best_azimuth_deg"]
            frame, result = audit(p, 180 + p["orientations"][0]["azimuth_deg"], verbose=True)
            self.assertTrue(frame["auto_optimized"])
            if mode == "roof_flat_dome":
                self.assertEqual(frame["dome_axis_azimuth_deg"], chosen)
                chosen = (chosen + 90) % 360 - 180
                self.assertEqual(frame["east_azimuth_deg"], chosen)
                east = result["pv_tables"][0]["edges"][0]["heading_true_north_deg"]
                west = result["pv_tables"][-1]["edges"][0]["heading_true_north_deg"]
                self.assertAlmostEqual(abs(east-west), 180)
            self.assertEqual(frame["applied_azimuth_deg"], chosen)
            self.assertEqual(frame["rot_delta_deg"], chosen - 11.5)

    def test_explicit_vertical_and_coplanar_seam(self):
        wall = {"kind": "mesh", "name": "Wall", "vertices": [[1, 2, 0], [4, 2, 0], [4, 2, 3], [1, 2, 3]],
                "triangles": [[0, 1, 2], [0, 2, 3]]}
        kwargs = dict(house={"meshes": []}, layout={"tables": []}, obstacles=[wall], source_azimuth_deg=180)
        frame, compact = build_roof_coordinate_audit(**kwargs)
        self.assertEqual(frame["mode"], "explicit_scene")
        self.assertEqual(frame["enu_frame"], {"east": "+X", "north": "+Y", "up": "+Z"})
        rec = compact["obstacles"][0]
        self.assertEqual(rec["bbox_enu_m"], [1, 2, 0, 4, 2, 3])
        self.assertEqual(rec["headings_true_north_deg"], [90, 270])
        self.assertNotIn("edges", rec)
        _, full = build_roof_coordinate_audit(**kwargs, verbose=True)
        edges = full["obstacles"][0]["edges"]
        self.assertEqual(len(edges), 4)
        self.assertEqual(sum(edge["heading_true_north_deg"] is None for edge in edges), 2)

    def test_normalized_profile_spans_and_local_rotation(self):
        # The shared PAN is represented only by spans in table_profiles.
        profile = {
            "name": "Reverse", "orientation": "landscape", "module_rows": 2, "module_columns": 3,
            "row_spacing_m": 0.1, "column_spacing_m": 0.2, "origin_m": [2, 3, 4],
            "rotation_deg": -90, "tilt_deg": 30, "column_span_m": 6.4, "slope_span_m": 2.1,
        }
        frame, result = build_roof_coordinate_audit(
            house={"meshes": []}, layout={"tables": [profile]}, obstacles=None,
            source_azimuth_deg=90, verbose=True,
        )
        self.assertEqual(frame["turn_enu_deg"], 90)
        # ENU origin (-3,2,4), world rotation = 90 - 90, not a second local turn.
        expected = [-3, 2, 4, 3.4, 2 + 2.1*math.cos(math.radians(30)), 5.05]
        self.assertLess(math.dist(result["pv_tables"][0]["bbox_enu_m"], expected), 1e-10)
        self.assertNotIn("module_geometry", profile)

    def test_exact_vertical_tolerance_and_heading_wrap(self):
        mesh = {"name": "Near vertical", "vertices": [[0, 0, 0], [1e-6, 0, 2], [0, -1, 2]],
                "triangles": [[0, 1, 2]]}
        _, result = build_roof_coordinate_audit(
            house={"meshes": [mesh]}, layout={}, obstacles=None, verbose=True,
        )
        roof = result["roof_meshes"][0]
        self.assertIsNone(roof["edges"][0]["heading_true_north_deg"])
        self.assertTrue(all(0 <= h < 360 for h in roof["headings_true_north_deg"]))

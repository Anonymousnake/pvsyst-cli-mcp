"""Offline v0.85 arbitrary roof-flush orientation contracts."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.scene._roof_multi_orient import (
    cluster_orientations,
    construct_oriented_slab,
    construct_oriented_sheet,
    prepare_multi_orientation_planes,
)
from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout


def _rect(x: float, y: float, w: float, h: float):
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]


class V085MultiOrientationRoofTests(unittest.TestCase):
    def setUp(self):
        self.geom = {"name": "M", "width_m": 1.134, "length_m": 2.278, "nom_power": 550.0}

    def test_greedy_clusters_with_half_degree_tolerance(self):
        planes = [
            {"name": "A", "poly": _rect(0, 0, 10, 10), "roof": {"roof_tilt_deg": 18, "roof_azimuth_deg": 0}},
            {"name": "B", "poly": _rect(12, 0, 10, 10), "roof": {"roof_tilt_deg": 18.4, "roof_azimuth_deg": 0.4}},
            {"name": "C", "poly": _rect(24, 0, 10, 10), "roof": {"roof_tilt_deg": 18.6, "roof_azimuth_deg": 90}},
        ]
        clusters = cluster_orientations(planes)
        self.assertEqual(len(clusters), 2)
        prepared, _ = prepare_multi_orientation_planes(planes)
        self.assertEqual([p["orientation_id"] for p in prepared], [1, 1, 2])
        self.assertTrue(all(p["tags"]["sheet_upward"] for p in prepared))

    def test_upward_sheet_and_watertight_slab(self):
        from pvsyst_auto.scene.roof_geometry import extract_mesh_roof_surface

        east = {"name": "East", "poly": _rect(0, 0, 12, 8),
                "roof": {"roof_tilt_deg": 15, "roof_azimuth_deg": -90, "eave_height_m": 4}}
        west = {"name": "West", "poly": _rect(0, 0, 12, 8),
                "roof": {"roof_tilt_deg": 15, "roof_azimuth_deg": 90, "eave_height_m": 4}}
        sheet = construct_oriented_sheet(east)
        ctx_e = extract_mesh_roof_surface([sheet], roof_mesh_name=sheet["name"])
        self.assertAlmostEqual(ctx_e["rotation_deg"], 90.0, places=2)
        ctx_w = extract_mesh_roof_surface([construct_oriented_sheet(west)], roof_mesh_name="RoofSurface_West")
        self.assertAlmostEqual(ctx_w["rotation_deg"], -90.0, places=2)
        for a, b, c in sheet["triangles"]:
            va, vb, vc = (sheet["vertices"][i] for i in (a, b, c))
            self.assertGreater((vb[0]-va[0])*(vc[1]-va[1]) -
                               (vb[1]-va[1])*(vc[0]-va[0]), 0)
        slab = construct_oriented_slab(east)
        self.assertEqual(len(slab["vertices"]), 2 * len(sheet["vertices"]))
        edges = {}
        for face in slab["triangles"]:
            for a, b in zip(face, face[1:] + face[:1]):
                edge = tuple(sorted((a, b)))
                edges[edge] = edges.get(edge, 0) + 1
        self.assertTrue(edges and all(n == 2 for n in edges.values()))

    def test_three_orientations_merge_with_tags_and_subarrays(self):
        with TemporaryDirectory() as d:
            cfg = {
                "mode": "roof_flush", "max_tables": 24, "orientation": "landscape",
                "planes": [
                    {"name": "South", "roof_polygon": _rect(0, 0, 20, 14),
                     "eave_height_m": 6, "roof_tilt_deg": 18, "roof_azimuth_deg": 0},
                    {"name": "East", "roof_polygon": _rect(24, 0, 14, 18),
                     "eave_height_m": 6, "roof_tilt_deg": 12, "roof_azimuth_deg": -90},
                    {"name": "West", "roof_polygon": _rect(-18, 0, 14, 18),
                     "eave_height_m": 6, "roof_tilt_deg": 15, "roof_azimuth_deg": 90},
                ],
            }
            out = plan_multiplane_roof_auto_layout(
                workspace=Path(d), auto_layout=cfg, module_geometry=self.geom, modules_per_string=10
            )
        summary = out["summary"]
        self.assertTrue(summary["multi_orientation"])
        self.assertEqual(summary["orientation_count"], 3)
        self.assertFalse(summary["gable"])
        self.assertFalse(summary["stepped"])
        self.assertEqual(len(out["subarrays"]), 3)
        self.assertEqual({t["orientation_id"] for t in out["layout"]["tables"]}, {1, 2, 3})
        self.assertEqual(summary["total_modules"], sum(s["n_string_ch"] for s in out["subarrays"]) * 10)

    def test_stepped_overlap_marks_lower_plane_and_excludes_area(self):
        planes = [
            {"name": "Low", "poly": _rect(0, 0, 20, 20),
             "roof": {"roof_tilt_deg": 10, "roof_azimuth_deg": 0, "eave_height_m": 4}},
            {"name": "High", "poly": _rect(10, 10, 20, 20),
             "roof": {"roof_tilt_deg": 20, "roof_azimuth_deg": 90, "eave_height_m": 8}},
        ]
        prepared, _ = prepare_multi_orientation_planes(planes)
        self.assertTrue(prepared[0]["tags"]["stepped"])
        self.assertTrue(prepared[0]["roof"]["exclusion_zones"])


if __name__ == "__main__":
    unittest.main()

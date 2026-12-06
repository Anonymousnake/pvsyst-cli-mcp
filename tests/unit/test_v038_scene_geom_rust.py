"""Dual-backend Rust vs pure-Python parity tests for v0.38.0:
3D Scene, CAD `.PVC`, Exclusion Geometry & Vector Layout Rust Kernels (`scene_geom.rs`).
"""
from __future__ import annotations

import math
import os
import unittest
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.scene._scene_geom_rust import (
    batch_rect_overlaps_polygons,
    batch_table_corners_3d,
    check_polygons_self_intersecting,
    convex_hull_2d_fast,
    extract_pvc_top_quads_batch,
    triangulate_polygon_2d_fast,
)
from pvsyst_auto.scene.exclusions import validate_exclusion_zones
from pvsyst_auto.scene.roof_geometry import ensure_ccw, triangulate_polygon_2d


class TestV038SceneGeomRust(unittest.TestCase):
    def test_triangulation_and_convex_hull_parity(self) -> None:
        # Concave L-shaped + notched roof polygon (24 vertices)
        poly = [
            (0.0, 0.0), (40.0, 0.0), (40.0, 12.0), (28.0, 12.0),
            (28.0, 6.0), (20.0, 6.0), (20.0, 18.0), (35.0, 18.0),
            (35.0, 30.0), (12.0, 30.0), (12.0, 22.0), (0.0, 22.0),
        ]
        ccw = ensure_ccw(poly)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            t_rs = triangulate_polygon_2d_fast(ccw)
            t_rs_pub = triangulate_polygon_2d(poly)
            h_rs = convex_hull_2d_fast(poly + [(10.0, 10.0), (15.0, 15.0)])
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            t_py = triangulate_polygon_2d_fast(ccw)
            t_py_pub = triangulate_polygon_2d(poly)
            h_py = convex_hull_2d_fast(poly + [(10.0, 10.0), (15.0, 15.0)])

        self.assertEqual(t_rs, t_py)
        self.assertEqual(t_rs_pub, t_py_pub)
        self.assertEqual(len(t_rs), len(ccw) - 2)
        self.assertEqual(h_rs, h_py)
        self.assertGreaterEqual(len(h_rs), 4)

    def test_batch_rect_overlaps_and_self_intersection_parity(self) -> None:
        excls = [
            [(10.0, 10.0), (25.0, 10.0), (22.0, 24.0), (12.0, 20.0)],
            [(50.0, 5.0), (65.0, 5.0), (65.0, 18.0), (50.0, 18.0)],
            [(0.0, 0.0), (5.0, 5.0), (0.0, 5.0), (5.0, 0.0)],  # bowtie self-intersecting
            [(0.0, 0.0), (4.0, 0.0), (2.0, 0.0), (2.0, 4.0)],  # fold-back collinear
        ]
        rects = [
            (0.0, 8.0, 0.0, 8.0),       # clear
            (12.0, 16.0, 12.0, 16.0),   # inside excl 0
            (25.0, 30.0, 10.0, 15.0),   # edge-touching only -> False
            (64.5, 70.0, 10.0, 14.0),   # partial overlap excl 1
            (55.0, 52.0, 12.0, 8.0),    # reversed rect coords inside excl 1 -> True
            (10.0, 10.0, 10.0, 15.0),   # zero-width -> False
        ]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            ov_rs = batch_rect_overlaps_polygons(rects, excls[:2])
            si_rs = check_polygons_self_intersecting(excls)
            val_rs = validate_exclusion_zones(excls[:2])
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            ov_py = batch_rect_overlaps_polygons(rects, excls[:2])
            si_py = check_polygons_self_intersecting(excls)
            val_py = validate_exclusion_zones(excls[:2])

        self.assertEqual(ov_rs, ov_py)
        self.assertEqual(ov_rs, [False, True, False, True, True, False])
        self.assertEqual(si_rs, si_py)
        self.assertEqual(si_rs, [False, False, True, True])
        self.assertEqual(val_rs, val_py)

    def test_batch_table_corners_and_pvc_top_quads_parity(self) -> None:
        specs = [
            (0, 10.0, 20.0, 5.0, 12.0, 4.0, 22.0, 15.0, 3.5, 2, 0.0, False),   # fixed
            (0, 10.0, 20.0, 5.0, 12.0, 4.0, 22.0, -10.0, -2.0, 7, 0.0, False), # fixed center-origin
            (1, 30.0, 40.0, 8.0, 2.2, 42.0, 4.5, 5.0, 0.0, 7, 0.0, False),     # tracker
            (2, 50.0, 60.0, 2.0, 10.0, 2.0, 10.0, 0.0, 1.0, 2, 0.2, False),    # dome front
            (2, 50.0, 60.0, 2.0, 10.0, 2.0, 10.0, 0.0, 1.0, 2, 0.2, True),     # dome back
            (3, 70.0, 80.0, 3.0, 12.0, 4.0, 25.0, 10.0, 0.0, 0, 0.0, False),   # dxf center-origin
        ]
        # Build synthetic 3D tilted PV box meshes for .PVC top-quad extraction
        box_pts = [
            (-5.0, -2.0, 0.0), (5.0, -2.0, 0.0), (5.0, 2.0, 1.4), (-5.0, 2.0, 1.4),
            (-5.0, -2.0, -0.1), (5.0, -2.0, -0.1), (5.0, 2.0, 1.3), (-5.0, 2.0, 1.3),
        ]
        box_tris = [(0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6)]
        ang = math.radians(18.0)
        ca, sa = math.cos(ang), math.sin(ang)
        mat = [ca, -sa, 0.0, 120.0, sa, ca, 0.0, 250.0, 0.0, 0.0, 1.0, 15.0, 0.0, 0.0, 0.0, 1.0]
        meshes = [(box_pts, box_tris, mat) for _ in range(16)]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            rs_mod = get_rust_core()
            if os.environ.get("PVSYST_TEST_INSTALLED") == "1":
                self.assertIsNotNone(rs_mod, "Rust extension must be active when PVSYST_TEST_INSTALLED=1")
            if rs_mod is not None:
                for sym in (
                    "triangulate_polygon_2d_rs",
                    "batch_rect_overlaps_polygons_rs",
                    "check_polygons_self_intersecting_rs",
                    "batch_table_corners_3d_rs",
                    "convex_hull_2d_rs",
                    "extract_pvc_top_quads_rs",
                ):
                    self.assertTrue(hasattr(rs_mod, sym), f"Missing Rust symbol {sym}")
            c_rs = batch_table_corners_3d(specs)
            q_rs = extract_pvc_top_quads_batch(meshes)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            c_py = batch_table_corners_3d(specs)
            q_py = extract_pvc_top_quads_batch(meshes)

        self.assertEqual(len(c_rs), len(c_py))
        for qr, qp in zip(c_rs, c_py):
            for pr, pp in zip(qr, qp):
                for a, b in zip(pr, pp):
                    self.assertAlmostEqual(a, b, places=10)
        for (qr, nr), (qp, np_) in zip(q_rs, q_py):
            for pr, pp in zip(qr, qp):
                for a, b in zip(pr, pp):
                    self.assertAlmostEqual(a, b, places=10)
            for a, b in zip(nr, np_):
                self.assertAlmostEqual(a, b, places=10)

    def test_r1_signed_zero_hull_and_collinear_subdivided_pvc_rack(self) -> None:
        # P2 regression: -0.0000004 rounds to -0.0; must NOT break monotone chain and drop (0, 0)
        obs_pts = [(0.0, 0.0), (5.0, 0.0), (5.0, 10.0), (0.0, 10.0), (-0.0000004, 5.0)]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            h_rs = convex_hull_2d_fast(obs_pts)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            h_py = convex_hull_2d_fast(obs_pts)
        self.assertEqual(h_rs, h_py)
        self.assertIn((0.0, 0.0), h_rs)
        self.assertEqual(len(h_rs), 4)

        # P1 regression: tilted rectangular rack with 2 extra collinear edge midpoints under X translation
        # must extract the exact 4 true geometric corners (8 m x 4.472 m, 26.565 deg tilt) identically in both backends
        subdiv_pts = [
            (0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (8.0, 0.0, 0.0),
            (8.0, 4.0, 2.0), (4.0, 4.0, 2.0), (0.0, 4.0, 2.0),
        ]
        subdiv_tris = [(0, 1, 4), (0, 4, 5), (1, 2, 3), (1, 3, 4)]
        mat_shift = [1.0, 0.0, 0.0, 0.2, 0.0, 1.0, 0.0, 20.0, 0.0, 0.0, 1.0, 3.0, 0.0, 0.0, 0.0, 1.0]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            q_rs, n_rs = extract_pvc_top_quads_batch([(subdiv_pts, subdiv_tris, mat_shift)])[0]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            q_py, n_py = extract_pvc_top_quads_batch([(subdiv_pts, subdiv_tris, mat_shift)])[0]
        self.assertEqual(len(q_rs), 4)
        for pr, pp in zip(q_rs, q_py):
            for a, b in zip(pr, pp):
                self.assertAlmostEqual(a, b, places=10)
        # Edge lengths must be 8.0 m and sqrt(20) = 4.472136 m (not 6 m flat!)
        edges = sorted(math.dist(q_rs[i], q_rs[(i + 1) % 4]) for i in range(4))
        self.assertAlmostEqual(edges[0], math.sqrt(20.0), places=5)
        self.assertAlmostEqual(edges[2], 8.0, places=5)
        self.assertAlmostEqual(math.degrees(math.acos(n_rs[2])), math.degrees(math.atan2(2.0, 4.0)), places=4)

        # R2 P1 regression: 45-deg rotated subdivided rack rounded to 0.1 mm (producing 5+ hull vertices)
        # must still recover exact 4 true corners (8.0 m x 4.472 m, 26.565 deg tilt), never edge midpoint
        a45 = math.radians(45.0)
        c45, s45 = math.cos(a45), math.sin(a45)
        rot_pts = [(round(c45 * x - s45 * y, 4), round(s45 * x + c45 * y, 4), z) for x, y, z in subdiv_pts]
        ident = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                qr, nr = extract_pvc_top_quads_batch([(rot_pts, subdiv_tris, ident)])[0]
                ed = sorted(math.dist(qr[i], qr[(i + 1) % 4]) for i in range(4))
                self.assertAlmostEqual(ed[0], math.sqrt(20.0), places=3)
                self.assertAlmostEqual(ed[2], 8.0, places=3)
                self.assertAlmostEqual(math.degrees(math.acos(nr[2])), math.degrees(math.atan2(2.0, 4.0)), places=3)

        # R2 P2 regression: thin 8 mm flat slab (both faces within 10 mm band) must select ONLY upper face (z=1.008)
        slab_pts = [
            (0.0, 0.0, 1.000), (8.0, 0.0, 1.000), (8.0, 4.0, 1.000), (0.0, 4.0, 1.000),
            (0.0, 0.0, 1.008), (8.0, 0.0, 1.008), (8.0, 4.0, 1.008), (0.0, 4.0, 1.008),
        ]
        slab_tris = [(4, 5, 6), (4, 6, 7), (0, 2, 1), (0, 3, 2)]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                qs, _ns = extract_pvc_top_quads_batch([(slab_pts, slab_tris, ident)])[0]
                for pt in qs:
                    self.assertAlmostEqual(pt[2], 1.008, places=6)

    def test_validation_parity_both_backends(self) -> None:
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    triangulate_polygon_2d_fast([(0.0, 0.0), (1.0, 0.0)])
                with self.assertRaises(ValueError):
                    triangulate_polygon_2d_fast([(0.0, 0.0), (0.0, 1.0), (1.0, 0.0)])  # CW
                with self.assertRaises(ValueError):
                    batch_rect_overlaps_polygons([(0.0, 1.0, 0.0, 1.0)], [], tol=-0.1)
                with self.assertRaises(ValueError):
                    batch_table_corners_3d([(9, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 0.0, 2, 0.0, False)])
                with self.assertRaises(ValueError):
                    extract_pvc_top_quads_batch([([(0.0, 0.0, 0.0)], [(0, 5, 0)], [1.0] * 16)])


if __name__ == "__main__":
    unittest.main()

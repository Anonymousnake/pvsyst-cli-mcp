"""Dual-backend Rust vs pure-Python parity & geometry tests for v0.35.0:
2D Polygon Offset, Exact Boolean Clipping (Intersection / Difference / Union),
and Spatial-Grid Full-Site General-Arrangement (GA) Clash & Clearance Audit.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.scene._geom_clash import (
    audit_site_layout_clashes,
    clip_polygon_2d,
    offset_polygon_2d,
)


class TestV035GeomClash(unittest.TestCase):
    def test_polygon_offset_and_boolean_clipping_parity(self) -> None:
        # Concave L-shaped site polygon (100x80 minus top-right 40x30 notch -> area = 6800 m2)
        l_poly = [[0.0, 0.0], [100.0, 0.0], [100.0, 50.0], [60.0, 50.0], [60.0, 80.0], [0.0, 80.0]]
        # Road corridor rectangle slicing horizontally through the middle (y in [20, 30] -> area inside = 1000 m2)
        road_cut = [[-5.0, 20.0], [105.0, 20.0], [105.0, 30.0], [-5.0, 30.0]]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            off_in_rs = offset_polygon_2d(l_poly, -2.0)
            off_out_rs = offset_polygon_2d(l_poly, 3.0)
            off_col_rs = offset_polygon_2d([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]], -6.0)
            diff_rs = clip_polygon_2d(l_poly, road_cut, mode="difference")
            inter_rs = clip_polygon_2d(l_poly, road_cut, mode="intersection")
            union_rs = clip_polygon_2d([[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]], [[10.0, 0.0], [30.0, 0.0], [30.0, 20.0], [10.0, 20.0]], mode="union")
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            off_in_py = offset_polygon_2d(l_poly, -2.0)
            off_out_py = offset_polygon_2d(l_poly, 3.0)
            off_col_py = offset_polygon_2d([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]], -6.0)
            diff_py = clip_polygon_2d(l_poly, road_cut, mode="difference")
            inter_py = clip_polygon_2d(l_poly, road_cut, mode="intersection")
            union_py = clip_polygon_2d([[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]], [[10.0, 0.0], [30.0, 0.0], [30.0, 20.0], [10.0, 20.0]], mode="union")

        if has_rs:
            self.assertEqual(diff_rs["backend"], "rust_geom_clip")
        self.assertEqual(diff_py["backend"], "python_geom_clip")

        # Offset exact parity & over-inset collapse returns empty []
        self.assertEqual(len(off_in_rs), len(off_in_py))
        for p_rs, p_py in zip(off_in_rs, off_in_py):
            self.assertAlmostEqual(p_rs[0], p_py[0], places=6)
            self.assertAlmostEqual(p_rs[1], p_py[1], places=6)
        self.assertEqual(len(off_out_rs), len(off_out_py))
        self.assertEqual(off_col_rs, [])
        self.assertEqual(off_col_py, [])

        # Boolean areas: L-poly (6800) - road (1000) = 5800 split cleanly into 2 disjoint polygons!
        self.assertAlmostEqual(diff_rs["area_m2"], 5800.0, places=2)
        self.assertEqual(diff_rs["area_m2"], diff_py["area_m2"])
        self.assertEqual(len(diff_rs["polygons"]), 2)
        self.assertEqual(len(diff_py["polygons"]), 2)
        self.assertAlmostEqual(inter_rs["area_m2"], 1000.0, places=2)
        self.assertEqual(inter_rs["area_m2"], inter_py["area_m2"])
        # Union of [0..20]x[0..20] and [10..30]x[0..20] = 600 m2 single polygon
        self.assertAlmostEqual(union_rs["area_m2"], 600.0, places=2)
        self.assertEqual(union_rs["area_m2"], union_py["area_m2"])
        self.assertEqual(len(union_rs["polygons"]), 1)

    def test_full_site_ga_clash_audit_all_6_categories_and_parity(self) -> None:
        site = [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]]
        excl = [[[40.0, 40.0], [50.0, 40.0], [50.0, 50.0], [40.0, 50.0]]]
        roads = [((0.0, 70.0), (100.0, 70.0), 2.5)]
        pads = [((80.0, 20.0), 3.0, 2.0)]
        trenches = [((20.0, 10.0), (20.0, 30.0), 0.4)]

        # Construct 7 tables exercising every single GA compliance rule cleanly:
        # 0: clean table
        # 1 & 2: table-table gap violation (0.05m < 0.25m)
        # 3: boundary setback violation (x=1.0 < 3.0m setback)
        # 4: exclusion clash (inside [40..50]x[40..50])
        # 5: road corridor clash (y=68.5 within 2.5 + 0.5 = 3.0m of road y=70)
        # 6: equipment pad clash (touching pad at (80, 20) +/- (3, 2))
        # 7: cable trench crossing pile centerline (x=20, y=15..17)
        quads = [
            ((10.0, 82.0), (18.0, 82.0), (18.0, 84.0), (10.0, 84.0), 0),
            ((30.0, 10.0), (38.0, 10.0), (38.0, 12.0), (30.0, 12.0), 1),
            ((38.05, 10.0), (46.05, 10.0), (46.05, 12.0), (38.05, 12.0), 2),
            ((1.0, 50.0), (9.0, 50.0), (9.0, 52.0), (1.0, 52.0), 3),
            ((42.0, 44.0), (48.0, 44.0), (48.0, 46.0), (42.0, 46.0), 4),
            ((30.0, 66.0), (38.0, 66.0), (38.0, 68.5), (30.0, 68.5), 5),
            ((78.0, 22.2), (86.0, 22.2), (86.0, 24.2), (78.0, 24.2), 6),
            ((16.0, 15.0), (24.0, 15.0), (24.0, 17.0), (16.0, 17.0), 7),
        ]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            r_rs = audit_site_layout_clashes(
                table_quads=quads, site_polygon=site, boundary_setback_m=3.0,
                exclusion_polygons=excl, exclusion_clearance_m=0.5,
                road_segments=roads, road_clearance_m=0.5,
                pad_boxes=pads, pad_clearance_m=1.0,
                trench_segments=trenches, min_table_gap_m=0.25,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            r_py = audit_site_layout_clashes(
                table_quads=quads, site_polygon=site, boundary_setback_m=3.0,
                exclusion_polygons=excl, exclusion_clearance_m=0.5,
                road_segments=roads, road_clearance_m=0.5,
                pad_boxes=pads, pad_clearance_m=1.0,
                trench_segments=trenches, min_table_gap_m=0.25,
            )

        if has_rs:
            self.assertEqual(r_rs["backend"], "rust_ga_clash_audit")
        self.assertEqual(r_py["backend"], "python_ga_clash_audit")
        self.assertFalse(r_rs["compliance_pass"])
        self.assertEqual(r_rs["counts_by_category"], r_py["counts_by_category"])
        self.assertEqual(r_rs["clashing_table_ids"], r_py["clashing_table_ids"])
        self.assertEqual(r_rs["clashes"], r_py["clashes"])
        self.assertEqual(r_rs["clean_table_count"], 1)  # Only table 0 is completely clean
        for cat in ("table_table_gap", "site_boundary_setback", "exclusion_zone", "road_corridor", "equipment_pad", "cable_trench"):
            self.assertGreaterEqual(r_rs["counts_by_category"][cat], 1, msg=f"Missing clash for {cat}")

        # Validation parity
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    offset_polygon_2d([[0.0, 0.0], [1.0, 0.0]], 1.0)
                with self.assertRaises(ValueError):
                    clip_polygon_2d(site, site, mode="xor")
                with self.assertRaises(ValueError):
                    audit_site_layout_clashes(table_quads=quads, min_table_gap_m=-1.0)
                with self.assertRaises(ValueError):
                    audit_site_layout_clashes(table_quads=quads, road_segments=[((0.0, 0.0), (10.0, 0.0), float("nan"))])
                with self.assertRaises(ValueError):
                    audit_site_layout_clashes(table_quads=quads, pad_boxes=[((5.0, 5.0), -1.0, 2.0)])

    def test_r1_geometry_regressions(self) -> None:
        # 1. Overlapping tables at min_table_gap_m=0 MUST fail compliance
        ov_quads = [
            ((0.0, 0.0), (8.0, 0.0), (8.0, 2.0), (0.0, 2.0), 0),
            ((4.0, 0.0), (12.0, 0.0), (12.0, 2.0), (4.0, 2.0), 1),
        ]
        # 2. Cyclically rotated quad vertices must produce identical trench clash detection
        rot_quad = [((8.0, 0.0), (8.0, 2.0), (0.0, 2.0), (0.0, 0.0), 0)]
        trench = [((4.0, -1.0), (4.0, 3.0), 0.3)]
        # 3. Concave offset: U-shape outward notch merge (simple ring) & 10x10+2m spur inward survival
        u_shape = [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [6.0, 10.0], [6.0, 4.0], [4.0, 4.0], [4.0, 10.0], [0.0, 10.0]]
        spur_body = [[0.0, 0.0], [10.0, 0.0], [10.0, 4.0], [16.0, 4.0], [16.0, 6.0], [10.0, 6.0], [10.0, 10.0], [0.0, 10.0]]
        # 4. Corner-touching union emits 2 separate simple loops (reusable with full 8 m2 area!)
        sq1 = [[0.0, 0.0], [2.0, 0.0], [2.0, 2.0], [0.0, 2.0]]
        sq2 = [[2.0, 2.0], [4.0, 2.0], [4.0, 4.0], [2.0, 4.0]]
        encl = [[-1.0, -1.0], [5.0, -1.0], [5.0, 5.0], [-1.0, 5.0]]
        # 5. Disjoint union ordering parity (larger polygon first)
        small = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
        big = [[10.0, 0.0], [14.0, 0.0], [14.0, 4.0], [10.0, 4.0]]

        results = {}
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                a0 = audit_site_layout_clashes(table_quads=ov_quads, min_table_gap_m=0.0)
                self.assertFalse(a0["compliance_pass"])
                self.assertEqual(a0["counts_by_category"]["table_table_gap"], 1)

                at = audit_site_layout_clashes(table_quads=rot_quad, trench_segments=trench)
                self.assertEqual(at["counts_by_category"]["cable_trench"], 1)

                u_out = offset_polygon_2d(u_shape, 2.0)
                self.assertGreaterEqual(len(u_out), 4)
                sp_in = offset_polygon_2d(spur_body, -1.5)
                self.assertGreaterEqual(len(sp_in), 4)

                u_touch = clip_polygon_2d(sq1, sq2, mode="union")
                self.assertEqual(len(u_touch["polygons"]), 2)
                reused_area = sum(clip_polygon_2d(lp, encl, mode="intersection")["area_m2"] for lp in u_touch["polygons"])
                self.assertAlmostEqual(reused_area, 8.0, places=2)

                u_disj = clip_polygon_2d(small, big, mode="union")
                results[dis] = (len(u_out), len(sp_in), u_disj["polygons"])
        self.assertEqual(results["0"][2], results["1"][2])


if __name__ == "__main__":
    unittest.main()

"""Offline checks for constructible roof routes and installed tray quantities."""

from io import BytesIO, TextIOWrapper
from itertools import pairwise
from math import dist
import unittest
from unittest.mock import patch

from pvsyst_auto.extensions.routing_network import (
    CrossingPoint, KeepOutZone, RoutableNetwork3D, VerticalShaft,
    load_module_placements, shared_tray_summary,
)


class RoutingTests(unittest.TestCase):
    def test_clearance_and_authorized_bridge(self):
        a, b = (0, 0, 32), (12, 0, 32)
        zones = (KeepOutZone("G", "gutter", (3, -4), (4, 4)),
                 KeepOutZone("B", "obstacle", (7, -1), (9, 2)))
        net = RoutableNetwork3D(zones, extra_points=(a, b))
        route = net.route_path(a, b, source_id="s", target_id="t", kind="dc")
        self.assertGreater(route.horizontal_m, dist(a, b))
        for p, q in pairwise(route.waypoints_m):
            self.assertTrue(p[0] == q[0] or p[1] == q[1])
            for zone in zones:
                self.assertTrue(any(
                    max(p[i], q[i]) <= zone.min_xy[i] - 0.25 or min(p[i], q[i]) >= zone.max_xy[i] + 0.25
                    for i in (0, 1)
                ))
        wall = (6.90, 0, 32)
        edge = net.route_path(wall, b, source_id="s", target_id="t", kind="dc")
        self.assertEqual(edge.waypoints_m, (wall, (6.75, 0, 32), (6.75, -1.25, 32), (12, -1.25, 32), b))
        with self.assertRaisesRegex(ValueError, "route endpoint inside a keep-out"):
            net.route_path((8, 0, 32), b, source_id="s", target_id="t", kind="dc")
        bridge = CrossingPoint("C", (3.5, 0, 32), "G")
        net = RoutableNetwork3D(zones, (bridge,), extra_points=(a, b))
        short = net.route_path(a, b, source_id="s", target_id="t", kind="dc")
        self.assertEqual(short.uses_crossing_ids, ("C",))
        self.assertLess(short.one_way_m, route.one_way_m)
        self.assertAlmostEqual(short.one_way_m, short.horizontal_m + 0.5 + short.bend_count * 0.35)

    def test_roof_layers_and_shafts(self):
        a, b = (1, 0, 36.7), (8, 0, 4)
        points = (a, (2, 0, 32.1), (3, 0, 33.1), b)
        room = VerticalShaft("room", (0, 0, 36.5), (0, 0, 32.6))
        drop = VerticalShaft("drop", (6, 0, 32.6), (6, 0, 4))
        net = RoutableNetwork3D(shafts=(drop,), extra_points=points)
        with self.assertRaisesRegex(ValueError, "vertical elevation drop requires a declared vertical shaft"):
            net.route_path(a, b, source_id="s", target_id="t", kind="ac")
        net = RoutableNetwork3D(shafts=(room, drop), extra_points=points)
        path = net.route_path(a, b, source_id="s", target_id="t", kind="ac")
        self.assertEqual(path.uses_shaft_ids, ("room", "drop"))
        self.assertAlmostEqual(path.vertical_m, 36.5 - 4 + 2)
        self.assertAlmostEqual(shared_tray_summary([path])["vertical_riser_m"], 32.5)

    def test_off_grid_stubs_share_a_corner_without_backtracking(self):
        net = RoutableNetwork3D(tray_anchors=[(1, 12, 32)])
        path = net.route_path((0, 0, 32), (3, 1, 32), source_id="s", target_id="t", kind="dc")
        self.assertEqual((path.horizontal_m, path.bend_count), (4, 1))
        with self.assertRaises(ValueError):
            net.route_path((0, 0, 5), (3, 1, 5), source_id="s", target_id="t", kind="dc")

    def test_reverse_tray_reuse_preserves_metres(self):
        a, b, c, d = (0, 0, 0), (10, 0, 0), (10, 1, 0), (0, 1, 0)
        net = RoutableNetwork3D(extra_points=(a, b, c, d))
        first = net.route_path(a, b, source_id="a", target_id="b", kind="dc")
        second = net.route_path(c, d, source_id="c", target_id="d", kind="ac", used_edges=set(first.edge_keys))
        self.assertEqual(second.waypoints_m, (c, b, a, d))
        self.assertAlmostEqual(second.one_way_m, 12.7)
        summary = shared_tray_summary((first, second))
        self.assertEqual(summary["shared_tray_m"], 12)
        self.assertEqual(summary["max_circuits_in_tray"], 2)

    def test_free_shaft_cannot_replace_a_bend(self):
        shaft = VerticalShaft("S", (5, 0, 32), (5, 0, 30))
        net = RoutableNetwork3D(shafts=(shaft,), shared_tray_discount=1)
        path = net.route_path((0, 0, 32), (5, 5, 32), source_id="s", target_id="t", kind="dc",
                              used_edges={(shaft.bottom_m, shaft.top_m)})
        self.assertEqual((path.uses_shaft_ids, path.bend_count), ((), 1))

    def test_module_placements(self):
        csv = ("编号,分区,西南角X_m,西南角Y_m,投影宽_m,投影长_m,下沿面西南角标高_m,长边方向,顺坡倾角_deg,功率_Wp\n"
               "M1,A,1,2,2,4,32,Y,10,550\n")
        data = BytesIO(csv.encode("utf-8-sig"))
        with patch("pathlib.Path.open", lambda path, **options: TextIOWrapper(data, **options)):
            module, = load_module_placements("roof.csv")
        row = dict(id="M1", zone="A", center_m=[2, 4, 32], width_m=2, length_m=4,
                   orientation_axis="Y", tilt_deg=10, azimuth_deg=0, pmax_wp=550)
        self.assertEqual(load_module_placements([row]), (module,))
        for rows in ([row, row], [dict(row, pmax_wp=0)], [dict(row, center_m=[0, 1, float("nan")])]):
            with self.assertRaises(ValueError):
                load_module_placements(rows)

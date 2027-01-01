"""Offline checks for constructible roof routes and installed tray quantities."""

from io import BytesIO, TextIOWrapper
from itertools import pairwise
from math import dist
import unittest
from unittest.mock import patch

from pvsyst_auto.extensions.routing import plan_siting_candidate
from pvsyst_auto.extensions.routing_network import (
    CrossingPoint, KeepOutZone, RoutableNetwork3D, VerticalShaft,
    load_module_placements, shared_tray_summary,
)
from pvsyst_auto.extensions.routing_sizing import size_circuit_cable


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

        duct = KeepOutZone("D", "duct", (1, 1), (2, 2), z_range_m=(3, 4))
        leads = RoutableNetwork3D([duct])
        self.assertTrue(leads.segment_blocked((0, 0, 2), (3, 3, 5)))
        self.assertFalse(leads.segment_blocked((0, 0, 3), (3, 1, 3)))
        self.assertFalse(leads.segment_blocked((0, 0, 2), (3, 3, 2)))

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

    def _plan(self, points, sites=(-3,), candidate=None, **settings):
        modules = [dict(id=f"M{i}", zone=zone, center_m=[x, y, 0], width_m=1, length_m=2, pmax_wp=420)
                   for i, (x, y, zone) in enumerate(points)]
        row = dict(inverter_idx=1, mppt=1, subarray_id=1, orientation_id=1, parallel_strings=1,
                   modules_per_string=len(modules), module_count=len(modules))
        spec = dict(modules=modules, mppt_schedule=[row], **settings,
                    candidate_sites=[dict(id=str(x), point_m=[x, 0, 0]) for x in sites])
        return plan_siting_candidate(spec, candidate=candidate, pan_vmp_v=40, pan_imp_a=10, ac_power_kw=25)

    def test_two_pole_siting_and_electrical_loop(self):
        plan = self._plan([(0, 0, "A"), (2, 0, "A"), (6, 0, "A")], sites=(-1, 2))
        site = plan["siting"]["INV1"]
        self.assertEqual((site["site_id"], site["dc_pair_mean_estimate_m"]), ("2", 3))
        row, = plan["string_schedule"]
        self.assertEqual((row["pole_plus_m"], row["pole_minus_m"]), (2, 4))
        self.assertEqual([p["source_id"] for p in plan["polylines"]], ["INV1-M1-S1+", "INV1-M1-S1-", "M1"])
        self.assertAlmostEqual(row["jumper_extension_m"], 2.8)
        loop = row["pole_plus_m"] + row["pole_minus_m"] + row["jumper_extension_m"]
        self.assertEqual((row["loop_m"], row["one_way_m"]), (loop, loop / 2))
        resistance = 22.5 * loop / row["section_mm2"]
        self.assertAlmostEqual(row["resistance_mohm"], resistance)
        self.assertAlmostEqual(row["purchase_m"], loop * 1.08)
        self.assertEqual(plan["native_wiring"]["dc_by_subarray_mohm"]["1"][0], round(resistance, 3))
        with self.assertRaisesRegex(ValueError, "pass either one_way_m or loop_m, not both"):
            size_circuit_cable(kind="dc", one_way_m=0, loop_m=loop, design_current_a=10, system_voltage_v=120)

    def test_cross_zone_and_same_zone_jumpers_share_a_gutter_bridge(self):
        plan = self._plan([(0, 0, "A"), (2, 0, "B"), (2, 2, "A"), (0, 2, "A")],
                          keep_outs=[dict(id="G", kind="gutter", min_xy=(0.8, -5), max_xy=(1.2, 5))],
                          crossings=[dict(id="C", point_m=[1, 1, 0], obstacle_id="G")])
        row, = plan["string_schedule"]
        first, across, last = row["jumpers"]
        self.assertEqual([(j["cross_zone"], j["uses_crossing_ids"]) for j in (first, across, last)],
                         [(True, ["C"]), (True, []), (False, ["C"])])
        self.assertEqual((first["from_module_id"], first["to_module_id"], first["edge_gap_m"]), ("M0", "M1", 1))
        self.assertGreater(first["routed_m"], first["center_distance_m"])
        self.assertAlmostEqual(first["extension_m"], first["routed_m"] - first["usable_lead_m"])
        bom = plan["bom"]
        self.assertEqual((bom["dc_jumper_count"], bom["crossing_count"], bom["shared_tray_m"]), (3, 1, 9))
        self.assertAlmostEqual(bom["dc_jumper_extension_m"], 8.8)
        self.assertEqual(plan["lifecycle_inputs"]["dc_one_way_m"], bom["dc_loop_m"] / 2)
        self.assertAlmostEqual(bom["cable_cost_usd"], (3 + 5.35 + 8.8) * 1.08 * 0.65)
        self.assertIn("出厂引线", "".join(plan["unverified_items"]))

    def test_adjacent_modules_need_no_extension_unless_reach_is_exceeded(self):
        points = [(0, 0, "A"), (2.2, 0, "A")]
        row, = self._plan(points, module_lead_usable_m=None, module_lead_reach_m=None)["string_schedule"]
        self.assertEqual((row["jumper_count"], row["jumper_extension_m"]), (0, 0.0))
        plan = self._plan(points, candidate=dict(module_lead_reach_m=1.8, module_lead_usable_m=1.5))
        self.assertAlmostEqual(plan["bom"]["dc_jumper_extension_m"], 0.7)
        origins = {p["parameter"]: p["kind"] for p in plan["provenance"]}
        self.assertEqual(origins["routing.module_lead_reach_m"], "user_assumption")
        self.assertNotIn("出厂引线", "".join(plan["unverified_items"]))
        self.assertEqual(self._plan(points, module_lead_usable_m=0)["bom"]["dc_jumper_extension_m"], 2.2)
        bom = self._plan([(0, 0, "A"), (1.2, 0, "B"), (1.2, 2, "B"), (0, 2, "A")])["bom"]
        self.assertEqual((bom["dc_jumper_count"], bom["shared_tray_m"]), (0, 5))

    def test_module_lead_source_priority_and_traceability(self):
        points = [(0, 0, "A"), (2.0, 0, "B")]
        default = self._plan(points)
        self.assertEqual((default["module_lead"]["usable_m"], default["module_lead"]["source_tier"],
                          default["module_lead"]["nominal_total_m"]), (1.2, "system_default", None))
        self.assertIn("出厂引线", "".join(default["unverified_items"]))
        sheet = dict(model="JKM580N-72HL4-BDV", nominal_pos_mm=400, nominal_neg_mm=200,
                     customizable=True, source="Jinko.pdf")
        from_sheet = self._plan(points, module_lead=sheet)
        lead = from_sheet["module_lead"]
        self.assertEqual((lead["nominal_pos_m"], lead["nominal_neg_m"], lead["nominal_total_m"],
                          lead["usable_m"], lead["source_tier"]), (0.4, 0.2, 0.6, 0.6, "model_datasheet"))
        self.assertGreater(from_sheet["bom"]["dc_jumper_extension_m"], default["bom"]["dc_jumper_extension_m"])
        origins = {p["parameter"]: (p["kind"], p["source"]) for p in from_sheet["provenance"]}
        self.assertEqual(origins["routing.module_lead.nominal_m"], ("document_fact", "Jinko.pdf"))
        self.assertEqual(origins["routing.module_lead_usable_m"], ("document_fact", "Jinko.pdf"))
        self.assertIn("定制", "".join(from_sheet["unverified_items"]))
        deducted = self._plan(points, module_lead=dict(sheet, usable_deduction_m=0.1))
        self.assertEqual((deducted["module_lead"]["nominal_total_m"], deducted["module_lead"]["usable_m"]), (0.6, 0.5))
        explicit = self._plan(points, module_lead=sheet, module_lead_usable_m=1.0)
        self.assertEqual((explicit["module_lead"]["nominal_total_m"], explicit["module_lead"]["usable_m"],
                          explicit["module_lead"]["source_tier"]), (0.6, 1.0, "user_explicit"))
        exp_origins = {p["parameter"]: (p["kind"], p["source"]) for p in explicit["provenance"]}
        self.assertEqual((exp_origins["routing.module_lead.nominal_m"], exp_origins["routing.module_lead_usable_m"]),
                         (("document_fact", "Jinko.pdf"), ("user_assumption", "用户输入")))
        with self.assertRaisesRegex(ValueError, "PAN model"):
            plan_siting_candidate(
                dict(modules=[dict(id="M0", zone="A", center_m=[0, 0, 0], width_m=1, length_m=2, pmax_wp=580)],
                     mppt_schedule=[dict(inverter_idx=1, mppt=1, subarray_id=1, orientation_id=1,
                                         parallel_strings=1, modules_per_string=1, module_count=1)],
                     candidate_sites=[dict(id="S1", point_m=[2, 0, 0])], module_lead=sheet),
                pan_model="OtherModel", pan_vmp_v=40, pan_imp_a=10, ac_power_kw=10,
            )

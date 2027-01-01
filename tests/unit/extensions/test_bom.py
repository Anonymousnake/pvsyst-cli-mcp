"""Offline quantity, provenance and routing boundary checks."""

from collections import UserString
from dataclasses import FrozenInstanceError, replace
from io import StringIO
import math
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.extensions import routing_sizing as routing
from pvsyst_auto.extensions.bom import CableRun, ElectricalBom, RouteSegment, summarize_bom


class ElectricalBomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = (
            ("site", "site", "warehouse", "project", "plant"),
            ("total", "total_quantity", 46, "project", "plant"),
            ("panel-a", "equipment", "A", "module", "A"),
            ("panel-b", "equipment", "B", "module", "B"),
            ("unit-x", "equipment", "X", "inverter", "X"),
            ("unit-y", "equipment", "Y", "inverter", "Y"),
            ("survey", "geometry", "outline", "plane", "deck"),
        )
        facts = tuple(domain.CandidateFact(
            key, "cell:" + key, "register", "rev", field, str(value), value,
            domain.FIELD_SPECS[field].unit, field, "declared", subject, scope,
        ) for key, field, value, scope, subject in rows)
        ledger = domain.EvidenceLedger(
            (domain.Source("register", "rev", "a" * 64, "b" * 64),), facts, "design", "plant",
            tuple(fact.fact_id for fact in facts), domain.HoldSet(()),
        )
        wiring = domain.ProposedWiring(domain.Topology("proposal", (
            domain.StringAssignment("s4", "deck", "B", 16, "west", 1),
            domain.StringAssignment("s2", "deck", "A", 10, "east", 2),
            domain.StringAssignment("s1", "deck", "A", 12, "east", 1),
            domain.StringAssignment("s3", "deck", "B", 8, "south", 1),
        )))
        holds = ledger.holds
        spec = domain.ProjectSpec(
            ledger, "ci_roof", domain.PhysicalIntent("warehouse", "site", "c" * 64, 46, "total", False),
            (domain.Plane("deck", 15, 0, 90, "survey"),),
            (domain.Equipment("module", "B", "d" * 64, "panel-b"),
             domain.Equipment("module", "A", "e" * 64, "panel-a"),
             domain.Equipment("inverter", "Y", "f" * 64, "unit-y"),
             domain.Equipment("inverter", "X", "0" * 64, "unit-x")), wiring, None, holds,
        )
        cls.plan = domain.ModelPlan(
            spec, (domain.Inverter("south", "Y", 3), domain.Inverter("west", "X", 2),
                   domain.Inverter("east", "X", 2)), (domain.Loss("dc_wiring", 0.01),), ("E_Grid",),
            (domain.Finding("pass", "layout", ("survey",), "fits"),), holds,
        )

    def test_counts_use_assigned_modules_and_physical_inverters(self):
        bom = ElectricalBom(self.plan)
        self.assertEqual(bom.modules_by_model, (("A", 22), ("B", 24)))
        self.assertEqual(bom.inverters_by_model, (("X", 2), ("Y", 1)))
        self.assertEqual((bom.module_count, bom.inverter_count, bom.string_count), (46, 3, 4))
        self.assertEqual(bom.module_count, self.plan.spec.intent.module_count)
        self.assertEqual(bom.model_id, self.plan.model_id)
        self.assertIs(bom.holds, self.plan.holds)
        self.assertEqual(hash(bom), hash(ElectricalBom(self.plan)))
        with self.assertRaises(FrozenInstanceError):
            bom.holds = domain.HoldSet(())
        with self.assertRaises(TypeError):
            bom.modules_by_model[0][1] = 0

    def test_same_physical_id_does_not_mask_new_model_restrictions(self):
        finding = domain.Finding("hard_infeasible", "east", ("unit-x",), "outside input rating")
        hold = domain.Hold("hard_infeasible", "east", "inverter", ("launch",), ("unit-x",), "Revise wiring")
        restricted = replace(self.plan, findings=(finding,), holds=self.plan.holds | domain.HoldSet((hold,)))
        bom = ElectricalBom(restricted)
        self.assertEqual(bom.model_id, self.plan.model_id)
        self.assertNotEqual(bom, ElectricalBom(self.plan))
        self.assertIs(bom.holds, restricted.holds)
        self.assertTrue(bom.holds.prohibits("launch"))
        changed = replace(self.plan, losses=(domain.Loss("dc_wiring", 0.02),))
        self.assertNotEqual(bom.model_id, ElectricalBom(changed).model_id)

    def test_summary_decodes_routes_and_keeps_partial_lengths(self):
        route = dict(kind="ac", source_id="east", target_id="panel", start_m=[0, 0, 0], end_m=[3, 0, 4])
        segment = RouteSegment("ac", "east", "panel", (0, 0, 0), (3, 0, 4))
        run = CableRun(segment, (segment.start_m, segment.end_m), 5.0)
        with patch("pvsyst_auto.extensions.bom._route", return_value=(run,)) as router:
            summary = summarize_bom(self.plan, routes=[route])
        router.assert_called_once_with((segment,), None)
        self.assertEqual(summary["cable_runs"][0]["points_m"], [[0, 0, 0], [3, 0, 4]])
        self.assertEqual((summary["routed_by_kind"]["ac"], summary["ac_cable_m"]), (5, None))
        for bad in ({}, dict(route, end_m=[0, 0]), dict(route, row_first="false")):
            with self.assertRaises(ValueError):
                summarize_bom(self.plan, routes=[bad])

    def test_no_segments_means_unmeasured_not_zero(self):
        bom = ElectricalBom(self.plan)
        self.assertEqual(bom.cable_runs, ())
        self.assertIsNone(bom.dc_cable_m)
        self.assertIsNone(bom.ac_cable_m)
        self.assertEqual(bom.missing_string_ids, ("s1", "s2", "s3", "s4"))
        self.assertEqual(bom.missing_ac_inverter_ids, ("east", "south", "west"))
        self.assertEqual(bom.missing_home_run_ids, ())
        for kind in ("direct", "combiner", "home_run", "ac"):
            self.assertIsNone(bom.routed_m(kind))
        for kind in ("unknown", UserString("ac")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                bom.routed_m(kind)

    def test_route_identifiers_are_portable_text_and_zero_is_canonical(self):
        segment = RouteSegment("ac", "east", "board", (-0.0, 0, 0), (3, 0, 4))
        for identity in ("../board", "file:board", "board\x00", "board\udfff", "board\nbackup"):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                replace(segment, target_id=identity)
        self.assertEqual(math.copysign(1, segment.start_m[0]), 1)
        with self.assertRaises(ValueError):
            replace(segment, end_m=(0, 10**400, 0))

    def test_cable_run_rejects_invalid_lengths_and_mutable_or_unbound_points(self):
        segment = RouteSegment("direct", "s1", "east", (0, 0, 0), (3, 0, 4))
        points = (segment.start_m, segment.end_m)
        for length in (True, math.nan, math.inf, -1.0, 0.0, 2.0):
            with self.subTest(length=length), self.assertRaises(ValueError):
                CableRun(segment, points, length)
        for invalid in (list(points), (list(points[0]), points[1]), (), points[:1], points[::-1], points * 2):
            with self.subTest(points=invalid), self.assertRaises(ValueError):
                CableRun(segment, invalid, 5.0)
        with self.assertRaises(ValueError):
            CableRun(None, points, 5.0)
        self.assertEqual(CableRun(segment, points, 5.0).points_m, points)

    def test_rejects_diagonal_shortcuts_wrong_bends_and_unit_drift(self):
        segment = RouteSegment("direct", "s1", "east", (0, 0, 0), (3, 4, 0))
        start, end = segment.start_m, segment.end_m
        for points, length in (((start, end), 5.0), ((start, (0, 4, 0), end), 7.0),
                               ((start, (3, 0, 0), end), 7000.0)):
            with self.subTest(points=points, length=length), self.assertRaises(ValueError):
                CableRun(segment, points, length)

    def test_rejects_mutable_malformed_or_untyped_inputs(self):
        segment = RouteSegment("direct", "s1", "east", (0, 0, 0), (3, 4, 5))
        for point in ([1, 2, 3], (1, 2), (True, 1, 2), (0, 0, math.nan), (0, math.inf, 0), (0, 0, 2**53 + 1)):
            with self.subTest(point=point), self.assertRaises(ValueError):
                replace(segment, start_m=point)
        for changes in ({"kind": "unknown"}, {"target_id": " "}, {"source_id": 3}, {"row_first": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(segment, **changes)
        for routes in ([segment], ("not a route",), None):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                ElectricalBom(self.plan, routes)
        with self.assertRaises(ValueError):
            ElectricalBom(self.plan.spec)

    def test_rejects_unbound_duplicate_or_discontinuous_circuits_before_routing(self):
        feed = RouteSegment("combiner", "s1", "box", (0, 0, 0), (1, 2, 3))
        home = RouteSegment("home_run", "box", "east", (1, 2, 3), (4, 5, 6))
        direct = RouteSegment("direct", "s1", "east", (0, 0, 0), (4, 5, 6))
        ac = RouteSegment("ac", "east", "panel", (4, 5, 6), (8, 9, 0))
        cases = (
            (replace(feed, source_id="missing"),), (feed, direct), (feed, home, home), (home,),
            (replace(direct, target_id="west"),), (feed, replace(home, target_id="west")),
            (feed, replace(feed, source_id="s2")), (feed, replace(feed, source_id="s3")),
            (feed, replace(home, start_m=(0, 0, 0))), (direct, replace(ac, start_m=(1, 0, 0))),
            (ac, ac), (replace(ac, source_id="absent"),),
        )
        for segments in cases:
            with self.subTest(segments=segments), self.assertRaises(ValueError):
                ElectricalBom(self.plan, segments)


class RoutingSizingTests(unittest.TestCase):
    def test_mppt_counts_and_serpentine_zone_purity(self):
        csv = "逆变器,MPPT,子阵,坡向编号,每串块数,并联路数,组件数\n1,1,1,1,3,2,6\n1,2,2,2,6,1,6"
        with patch("pathlib.Path.open", return_value=StringIO(csv)):
            rows = routing.load_mppt_schedule("MPPT.csv")
        modules = [dict(id=i, zone="AB"[i // 6], center_m=(i % 3, i // 3, 0), pmax_wp=420)
                   for i in reversed(range(12))]
        strings = routing.cluster_modules_to_strings(modules, rows)
        self.assertEqual([(s["mppt"], s["zone"], s["module_ids"]) for s in strings],
                         [(1, "A", (0, 1, 2)), (1, "A", (5, 4, 3)), (2, "B", (6, 7, 8, 11, 10, 9))])
        self.assertEqual(strings[2]["intra_string_jumper_m"], 5)
        with self.assertRaisesRegex(ValueError, "orientations"):
            routing.cluster_modules_to_strings(modules, [rows[0], dict(rows[1], mppt=1)])
        with self.assertRaisesRegex(ValueError, "module_count"):
            routing.load_mppt_schedule([dict(rows[0], module_count=5)])

        staggered = [dict(id=i, zone="W" if i < 7 else "W-ext", pmax_wp=420,
                          center_m=(i % 3, 3 * (i // 3) + (0, 0.2, 0.1)[i % 3], 0)) for i in range(9)]
        row = dict(rows[0], parallel_strings=3, module_count=9)
        chains = routing.cluster_modules_to_strings(staggered, [row], zone_orientation_map={"W": 1, "W-ext": 1})
        self.assertEqual([(s["zone"], s["module_ids"]) for s in chains],
                         [("W", (0, 1, 2)), ("W", (5, 4, 3)), ("W+W-ext", (6, 7, 8))])

    def test_siting_reserves_the_only_near_slot_for_the_larger_saving(self):
        strings = [dict(inverter_id="A", home_run_start_m=(4, 0, 0)),
                   dict(inverter_id="B", first_module_m=(0, 0, 0), last_module_m=(1, 0, 0))]
        sites = [dict(id="near", point_m=(2, 0, 0), max_inverters=1), dict(id="hub", point_m=(8, 0, 0))]
        sites.extend({"id": key, "point_m": (4, 0, 0), key: False}
                     for key in ("accessible", "ventilated", "maintenance_clearance_ok"))

        def place(candidates, mode, pcc=5):
            return routing.select_inverter_positions(
                strings, candidates, inverter_ids=("A", "B"), mode=mode, pcc_point_m=(pcc, 0, 0),
                route_distance_fn=lambda a, b: 2 * abs(a[0] - b[0]),
            )

        central = place(sites, "centralized")
        distributed = place(sites, "distributed")
        self.assertEqual([p["site_id"] for p in central.values()], ["hub", "hub"])
        self.assertEqual([p["site_id"] for p in distributed.values()], ["hub", "near"])
        self.assertEqual(distributed["B"]["dc_route_estimate_m"], 2)
        self.assertEqual(distributed["B"]["ac_route_estimate_m"], 6)
        self.assertEqual(strings[1]["home_run_start_m"], (1, 0, 0))
        self.assertEqual(place(sites, "distributed", pcc=8)["B"]["site_id"], "hub")
        with self.assertRaisesRegex(ValueError, "capacity"):
            place(sites[:1], "distributed")

    def test_sizing_electrical_limits_purchase_metres_and_loss_cost(self):
        pv = dict(kind="dc", design_current_a=13, system_voltage_v=700)
        dc = routing.size_circuit_cable(**pv, one_way_m=100)
        self.assertEqual((dc["loop_m"], dc["purchase_m"], dc["resistance_mohm"]), (200, 216, 750))
        self.assertAlmostEqual(dc["estimated_lifetime_loss_usd"], 13**2 * 0.75 * 0.45 * 1300 / 1000 * 0.1 * 10.5)
        self.assertLessEqual(dc["voltage_drop_pct"], 2)
        self.assertGreater(dc["section_mm2"], routing.size_circuit_cable(**pv, one_way_m=20)["section_mm2"])
        economic = routing.size_circuit_cable(**pv, one_way_m=100, energy_price_usd_kwh=0.5)
        self.assertGreater(economic["section_mm2"], dc["section_mm2"])
        ac = routing.size_circuit_cable(kind="ac", one_way_m=100, design_current_a=350, system_voltage_v=400)
        self.assertEqual((ac["parallel_runs"], ac["cores"], ac["purchase_m"], ac["total_core_m"]), (2, 4, 216, 864))
        self.assertLess(ac["derated_ampacity_a"], 350 * 1.25)
        self.assertGreaterEqual(ac["derated_ampacity_a"] * 2, 350 * 1.25)
        self.assertAlmostEqual(ac["voltage_drop_pct"], math.sqrt(3) * 350 * 0.0215 * 100 / 240 / 400 * 100)
        self.assertAlmostEqual(ac["power_loss_w"], 3 * 350**2 * 0.0215 * 100 / 240)
        with self.assertRaises(ValueError):
            routing.size_circuit_cable(**pv, one_way_m=100, max_vdrop_pct=0.01)

    def test_native_single_deduction_uniform_and_unequal_routes(self):
        def mapped(length):
            strings = [dict(subarray_id=1, module_count=20, **routing.size_circuit_cable(
                kind="dc", one_way_m=m, design_current_a=10, system_voltage_v=700)) for m in (20, length)]
            ac = dict(inverter_id="A", one_way_m=length, material="copper", section_mm2=120, parallel_runs=2)
            return routing.aggregate_native_wiring(strings, [ac], pan_vmp_v=35, pan_imp_a=10)

        short, long = mapped(20), mapped(60)
        self.assertTrue(long["single_deduction_verified"])
        self.assertEqual(short["dc_by_subarray_mohm"][1], (112.5, round(112.5 / 35000, 6)))
        self.assertEqual(long["dc_by_subarray_mohm"][1], ((225 + 675) / 4, round(225 / 35000, 6)))
        self.assertEqual([r["ac_by_inverter"][0]["length_m"] for r in (short, long)], [20, 60])
        self.assertEqual(long["ac_by_inverter"][0]["parallel_runs"], 2)
        feeder = mapped(28.64)["ac_by_inverter"][0]
        cable = domain.CableSpec(feeder["length_m"], feeder["material"], feeder["section_mm2"])
        self.assertEqual(cable.length_m, 28.6)

"""Basic cable inventory against the compiled Manhattan kernel."""

from dataclasses import replace
import inspect
import math
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.extensions.bom import ElectricalBom, RouteSegment
from pvsyst_auto.native import kernel


class BomKernelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        topology = domain.Topology("installed", (
            domain.StringAssignment("north", "field", "panel", 10, "inv-1", 1),
            domain.StringAssignment("south", "field", "panel", 10, "inv-1", 1),
            domain.StringAssignment("single", "field", "panel", 12, "inv-2", 1),
        ))
        rows = (
            ("site", "site", "farm", "project", "site"),
            ("count", "total_quantity", 32, "project", "site"),
            ("module", "equipment", "panel", "module", "panel"),
            ("inverter", "equipment", "unit", "inverter", "unit"),
            ("survey", "geometry", "parcel", "plane", "field"),
            ("wiring", "installed_wiring", topology.topology_id, "project", "site"),
        )
        facts = tuple(domain.CandidateFact(
            key, "sheet:" + key, "record", "rev", field, str(value), value, domain.FIELD_SPECS[field].unit,
            field, "installed" if key == "wiring" else "declared", subject, scope,
        ) for key, field, value, scope, subject in rows)
        holds = domain.HoldSet((domain.Hold(
            "quotation_restricted", "field", "plane", ("quote",), ("survey",), "Confirm cable survey",
        ),))
        ledger = domain.EvidenceLedger(
            (domain.Source("record", "rev", "a" * 64, "b" * 64),), facts, "as_built", "site", (),
            tuple(fact.fact_id for fact in facts), (), (), (), (), (), holds,
        )
        spec = domain.ProjectSpec(
            ledger, "fixed_ground", domain.PhysicalIntent("farm", "site", "c" * 64, 32, "count", False),
            (domain.Plane("field", 15, 0, 32, "survey"),),
            (domain.Equipment("module", "panel", "d" * 64, "module"),
             domain.Equipment("inverter", "unit", "e" * 64, "inverter")),
            domain.InstalledWiring(topology, ("wiring",)), None, holds,
        )
        cls.plan = domain.ModelPlan(
            spec, (domain.Inverter("inv-1", "unit", 1), domain.Inverter("inv-2", "unit", 1)),
            (domain.Loss("dc_wiring", 0.01),), ("E_Grid",),
            (domain.Finding("pass", "layout", ("survey",), "fits"),), holds,
        )
        cls.north = RouteSegment("combiner", "north", "box", (0, 0, 0), (3, 4, 0))
        cls.south = RouteSegment("combiner", "south", "box", (3, 0, 3), (3, 4, 0), False)
        cls.home = RouteSegment("home_run", "box", "inv-1", (3, 4, 0), (3, 4, 2))
        cls.direct = RouteSegment("direct", "single", "inv-2", (0, 0, 1), (3, 4, 11), False)
        cls.ac_first = RouteSegment("ac", "inv-1", "board", (3, 4, 2), (3, 4, 11))
        cls.ac_second = RouteSegment("ac", "inv-2", "board", (3, 4, 11), (3, 4, 11))

    def test_batch_matches_kernel_and_conserves_one_way_metres(self):
        self.assertTrue(inspect.isbuiltin(kernel.route_manhattan_3d_batch_rs))
        segments = (self.north, self.home, self.ac_second, self.south, self.direct, self.ac_first)
        bom = ElectricalBom(self.plan, segments)
        self.assertEqual(bom, ElectricalBom(self.plan, segments[::-1]))
        self.assertEqual(bom.model_id, self.plan.model_id)
        self.assertIs(bom.holds, self.plan.holds)
        self.assertEqual(len(bom.cable_runs), 6)
        expected = kernel.route_manhattan_3d_batch_rs([
            (*route.start_m, *route.end_m, route.row_first) for route in segments
        ])
        actual = {run.segment: (list(run.points_m), run.length_m) for run in bom.cable_runs}
        self.assertEqual(actual, dict(zip(segments, expected, strict=True)))
        direct_m = math.hypot(4, 5) + math.hypot(3, 5)
        self.assertAlmostEqual(bom.routed_m("direct"), direct_m)
        self.assertEqual(bom.routed_m("combiner"), 7 + 5)
        self.assertEqual(bom.routed_m("home_run"), 2)
        self.assertAlmostEqual(bom.dc_cable_m, 7 + 5 + 2 + direct_m)
        self.assertEqual(bom.ac_cable_m, 9)
        self.assertEqual((bom.missing_string_ids, bom.missing_home_run_ids, bom.missing_ac_inverter_ids),
                         ((), (), ()))

    def test_partial_coverage_keeps_known_zero_and_withholds_incomplete_totals(self):
        partial = ElectricalBom(self.plan, (self.north, self.ac_second))
        self.assertIsNone(partial.ac_cable_m)
        self.assertEqual(partial.routed_m("ac"), 0.0)
        self.assertEqual(partial.missing_ac_inverter_ids, ("inv-1",))
        self.assertEqual(partial.missing_string_ids, ("single", "south"))
        self.assertEqual(partial.routed_m("combiner"), 7)
        self.assertIsNone(partial.dc_cable_m)
        feeds = (self.north, self.south, self.direct)
        no_trunk = ElectricalBom(self.plan, feeds)
        self.assertEqual(no_trunk.missing_string_ids, ())
        self.assertEqual(no_trunk.missing_home_run_ids, ("box",))
        self.assertIsNone(no_trunk.routed_m("home_run"))
        self.assertIsNone(no_trunk.dc_cable_m)
        dc_only = ElectricalBom(self.plan, (*feeds, self.home))
        self.assertIsNotNone(dc_only.dc_cable_m)
        self.assertIsNone(dc_only.ac_cable_m)

    def test_terrain_and_bend_order_determine_intermediate_elevation(self):
        vertices = [(0, 0, 1), (10, 0, 11), (0, 10, 21)]
        terrain = kernel.TerrainGridIndex(vertices, kernel.triangulate_2d_rs(vertices))
        for row_first, bend, expected in (
            (True, (3, 0, 4), math.hypot(3, 3) + math.hypot(4, 7)),
            (False, (0, 4, 9), math.hypot(4, 8) + math.hypot(3, 2)),
        ):
            with self.subTest(row_first=row_first):
                segment = replace(self.direct, row_first=row_first)
                bom = ElectricalBom(self.plan, (segment,), terrain=terrain)
                self.assertEqual(bom.cable_runs[0].points_m, (segment.start_m, bend, segment.end_m))
                self.assertAlmostEqual(bom.routed_m("direct"), expected)

    def test_uses_unrounded_length_and_rejects_kernel_overflow(self):
        short = replace(self.direct, start_m=(0, 0, 0), end_m=(0, 0, 0.00025))
        bom = ElectricalBom(self.plan, (short,))
        self.assertEqual(bom.routed_m("direct"), 0.00025)
        huge = replace(self.direct, start_m=(-1e308, 0, 0), end_m=(1e308, 0, 0))
        with self.assertRaisesRegex(ValueError, "invalid routed length"):
            ElectricalBom(self.plan, (huge,))

    def test_all_direct_zero_lengths_are_complete_without_combiners(self):
        origin = (0, 0, 0)
        segments = tuple(RouteSegment("direct", item.string_id, item.inverter_id, origin, origin)
                         for item in self.plan.spec.wiring.topology.strings)
        bom = ElectricalBom(self.plan, segments)
        self.assertEqual(bom.dc_cable_m, 0.0)
        self.assertIsNone(bom.routed_m("home_run"))
        self.assertEqual(bom.missing_home_run_ids, ())
        self.assertIsNone(bom.ac_cable_m)
        self.assertIs(bom.holds, self.plan.holds)

    def test_near_axis_threshold_and_half_millimetre_rounding_preserve_kernel_lengths(self):
        for offset, vertex_count in ((0.999e-6, 2), (1e-6, 3)):
            with self.subTest(offset=offset):
                segment = replace(self.direct, start_m=(0, -0.0005, 0.0005), end_m=(offset, 2.0005, 1.0005))
                run, = ElectricalBom(self.plan, (segment,)).cable_runs
                self.assertEqual(len(run.points_m), vertex_count)
                self.assertEqual(run.points_m[0], (0, -0.001, 0.001))
                self.assertGreater(run.length_m, 2)

    def test_wrong_batch_cardinality_or_order_cannot_rebind_lengths(self):
        segments = (self.north, self.south)
        results = kernel.route_manhattan_3d_batch_rs([
            (*segment.start_m, *segment.end_m, segment.row_first) for segment in segments
        ])
        for broken in (results[:-1], results + results, results[::-1]):
            with self.subTest(results=broken), patch.object(kernel, "route_manhattan_3d_batch_rs", return_value=broken):
                with self.assertRaises(ValueError):
                    ElectricalBom(self.plan, segments)

    def test_finite_run_lengths_cannot_overflow_the_inventory(self):
        spec = self.plan.spec
        strings = tuple(domain.StringAssignment(f"feed-{index}", "field", "panel", 1, "inv-1", 1)
                        for index in range(1100))
        wiring = replace(spec.wiring, topology=domain.Topology("installed", strings))
        values = {"count": len(strings), "wiring": wiring.topology.topology_id}
        facts = tuple(replace(fact, normalized=values[fact.fact_id], raw=str(values[fact.fact_id]))
                      if fact.fact_id in values else fact for fact in spec.ledger.facts)
        spec = replace(spec, ledger=replace(spec.ledger, facts=facts), wiring=wiring,
                       intent=replace(spec.intent, module_count=len(strings)),
                       planes=(replace(spec.planes[0], module_capacity=len(strings)),))
        plan = replace(self.plan, spec=spec, inverters=self.plan.inverters[:1])
        segments = tuple(RouteSegment("direct", item.string_id, "inv-1", (1.7e305, 0, 0), (0, 0, 0))
                         for item in strings)
        with self.assertRaisesRegex(ValueError, "cable total"):
            ElectricalBom(plan, segments)

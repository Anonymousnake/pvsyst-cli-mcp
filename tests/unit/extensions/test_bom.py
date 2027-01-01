"""Offline quantity, provenance and routing boundary checks."""

from collections import UserString
from dataclasses import FrozenInstanceError, replace
import math
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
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

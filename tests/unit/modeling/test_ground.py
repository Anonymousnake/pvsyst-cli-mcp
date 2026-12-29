"""Synthetic cited evidence and fixed-shed geometry, independent of a compiled extension."""

from dataclasses import replace
import math
import sys
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto import domain
from pvsyst_auto.modeling.ground import GroundOptions, plan_ground_layout
from pvsyst_auto.modeling.reconcile import ReconciliationIntent, reconcile
from pvsyst_auto.modeling.shading import annual_shading, directional_shading


def observation(identity, field, value, scope="project", subject="campus", condition="declared"):
    return domain.CandidateFact(identity, "sheet:" + identity, "register", "A", field, str(value), value,
                                domain.FIELD_SPECS[field].unit, field, condition, subject, scope)


class ReconciliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = domain.Source("register", "A", "a" * 64, "b" * 64)
        cls.facts = (
            observation("site", "site", "farm"),
            observation("total", "total_quantity", 12),
            observation("module", "equipment", "M", "module", "M"),
            observation("inverter", "equipment", "I", "inverter", "I"),
            observation("survey", "geometry", "layout", "plane", "south"),
            observation("owner", "authorization", "permit", condition="approved"),
        )
        cls.batch = domain.ExtractionBatch((cls.source,), cls.facts, ("page 1",))
        cls.topology = domain.Topology("row", (domain.StringAssignment("run", "south", "M", 12, "ac", 1),))
        cls.intent = ReconciliationIntent(
            "design", "campus", "fixed_ground", (("register", "A"),), 3, ("baseline", "other"),
            domain.PhysicalIntent("farm", "site", "e" * 64, 12, "total", False),
            (domain.Plane("south", 30, 0, 12, "survey"),),
            (domain.Equipment("module", "M", "c" * 64, "module"),
             domain.Equipment("inverter", "I", "d" * 64, "inverter")),
            domain.ProposedWiring(cls.topology, ("owner",), None), authority_ids=("owner",),
            locked_fields=("equipment",),
        )

    def test_cited_spec_and_commercial_only_gap(self):
        ledger, spec, policy = reconcile(self.batch, self.intent, ())
        self.assertIsInstance(spec, domain.ProjectSpec)
        self.assertEqual(spec.intent, self.intent.physical_intent)
        self.assertEqual(ledger.gaps, ("tariff",))
        self.assertEqual(ledger.diagnostics, self.batch.diagnostics)
        self.assertEqual(ledger.holds, spec.holds)
        self.assertEqual(spec.holds, policy.holds)
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertTrue(policy.holds.prohibits("quote"))
        self.assertEqual((policy.budget, policy.allowed_candidates), (3, ("baseline", "other")))
        self.assertEqual(policy.locked_fields, ("equipment",))
        for record in (ledger, spec, policy):
            self.assertEqual(domain.decode_record(domain.encode_record(record)), record)

    def test_normalized_equivalents_preserve_every_citation_and_raw_token(self):
        watts = observation("watts", "rated_power", 400, "module", "M", "STC")
        other = replace(watts, fact_id="sheet", locator="sheet:2", raw="0.4 kW")
        close = replace(watts, fact_id="close", locator="sheet:3", normalized=400.008, raw="400.008 W")
        batch = replace(self.batch, facts=(*self.facts, watts, other, close))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertEqual(ledger.conflicts[0].code, "equivalent")
        self.assertEqual(ledger.cite("sheet", "rated_power").raw, "0.4 kW")
        self.assertTrue({"watts", "sheet", "close"} <= set(ledger.resolved_ids))
        reordered = replace(batch, facts=batch.facts[::-1])
        self.assertEqual(reconcile(reordered, self.intent, ()), (ledger, spec, policy))
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            replace(other, unit="kW")

    def test_explicit_revision_not_lexical_or_input_order(self):
        old_source = replace(self.source, revision="Z", sha256="f" * 64)
        old_total = replace(self.facts[1], revision="Z", fact_id="superseded", normalized=30)
        batch = domain.ExtractionBatch((old_source, self.source), (old_total, *self.facts))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertEqual(ledger.sources, (self.source,))
        self.assertNotIn("superseded", ledger.resolved_ids)
        self.assertEqual(spec.intent.module_count, 12)
        self.assertFalse(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "stale source"):
            reconcile(batch, replace(self.intent, active_revisions=(("register", "missing"),)), ())
        with self.assertRaisesRegex(ValueError, "duplicate"):
            replace(self.intent, active_revisions=(("register", "A"), ("register", "Z")))
        second = replace(old_source, source_id="schedule")
        with self.assertRaisesRegex(ValueError, "every source"):
            reconcile(replace(self.batch, sources=(second, self.source)), self.intent, ())

    def test_local_and_out_of_scope_totals_never_close_plant_gap(self):
        local = observation("per-string", "local_quantity", 12, "string", "run")
        foreign = observation("other-total", "total_quantity", 12, subject="other")
        facts = tuple(fact for fact in self.facts if fact.field != "total_quantity")
        ledger, spec, policy = reconcile(replace(self.batch, facts=(*facts, local, foreign)), self.intent, ())
        self.assertIsNone(spec)
        self.assertIn("total_quantity", ledger.gaps)
        self.assertNotIn("other-total", ledger.resolved_ids)
        self.assertEqual(ledger.derivations, ())
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertTrue(policy.holds.prohibits("recommend"))

    def test_approved_capacity_does_not_authorize_export_control(self):
        capacity = observation("approval", "approved_capacity", 10, condition="approved")
        batch = replace(self.batch, facts=(*self.facts, capacity))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertEqual(ledger.cite("approval", "approved_capacity").normalized, 10)
        self.assertIsNone(spec.intent.export_limit_kw)
        limit = observation("limit", "export_limit", 0, condition="approved")
        batch = replace(batch, facts=(*batch.facts, limit))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertIn("export_limit", ledger.gaps)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        physical = replace(self.intent.physical_intent, export_limit_kw=0, export_fact_id="limit")
        ledger, spec, policy = reconcile(batch, replace(self.intent, physical_intent=physical), ())
        self.assertEqual(spec.intent.export_limit_kw, 0)
        self.assertFalse(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "wrong citation kind"):
            forged = replace(physical, export_fact_id="approval", export_limit_kw=10)
            reconcile(batch, replace(self.intent, physical_intent=forged), ())

    def test_grid_conflict_requires_correction_even_across_source_columns(self):
        for field in ("approved_capacity", "export_limit"):
            with self.subTest(field=field):
                first = observation("first", field, 12, condition="approved")
                second = replace(first, fact_id="second", model_column="permit", normalized=10)
                batch = replace(self.batch, facts=(*self.facts, first, second))
                ledger, spec, policy = reconcile(batch, self.intent, ())
                conflict, = ledger.conflicts
                self.assertIsNone(spec)
                self.assertEqual(conflict.code, "grid_authority")
                self.assertTrue(policy.holds.prohibits("launch"))
                self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
                choice = domain.EvidenceChoice("pick", conflict.conflict_id, "first", "project", "owner", "new")
                with self.assertRaisesRegex(ValueError, "non-waivable"):
                    reconcile(batch, self.intent, (choice,))

    def test_equivalent_export_units_and_independent_approval_keep_all_citations(self):
        approved = observation("approved", "approved_capacity", 15, condition="approved")
        limit = observation("limit", "export_limit", 10, condition="approved")
        watts = replace(limit, fact_id="watts", raw="10000 W", locator="cell:4")
        batch = replace(self.batch, facts=(*self.facts, approved, limit, watts))
        physical = replace(self.intent.physical_intent, export_limit_kw=10, export_fact_id="watts")
        intent = replace(self.intent, physical_intent=physical)
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertEqual(spec.intent.export_limit_kw, 10)
        self.assertEqual(ledger.conflicts[0].candidate_ids, ("limit", "watts"))
        self.assertEqual(ledger.cite("approved", "approved_capacity").normalized, 15)
        self.assertTrue({"limit", "watts", "approved"} <= set(ledger.resolved_ids))
        self.assertFalse(policy.holds.prohibits("launch"))

    def test_declared_total_cannot_override_installed_inventory(self):
        installed = observation("counted", "total_quantity", 15, condition="installed")
        batch = replace(self.batch, facts=(*self.facts, installed))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertIsNone(spec)
        self.assertEqual(ledger.conflicts[0].code, "installed_contradiction")
        self.assertIn("total_quantity", ledger.gaps)
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertTrue({"counted", "total"}.isdisjoint(ledger.resolved_ids))

    def test_choice_scope_supersession_and_all_equivalents(self):
        original = self.facts[4]
        duplicate = replace(original, fact_id="duplicate", locator="page:2")
        alternative = replace(original, fact_id="new", normalized="layout-2", raw="layout-2")
        batch = replace(self.batch, facts=(*self.facts, duplicate, alternative))
        pending, spec, policy = reconcile(batch, self.intent, ())
        conflict, = pending.conflicts
        self.assertIsNone(spec)
        self.assertEqual(conflict.code, "selectable")
        self.assertTrue(policy.holds.prohibits("launch"))
        first = domain.EvidenceChoice("first", conflict.conflict_id, "new", "plane", "owner", "updated")
        last = replace(first, decision_id="last", candidate_id="survey", supersedes="first")
        ledger, spec, policy = reconcile(batch, self.intent, (first, last))
        self.assertTrue({"survey", "duplicate"} <= set(ledger.resolved_ids))
        self.assertNotIn("new", ledger.resolved_ids)
        self.assertEqual(ledger.evidence_id, pending.evidence_id)
        self.assertNotEqual(ledger.ledger_id, pending.ledger_id)
        self.assertIsNotNone(spec)
        self.assertFalse(policy.holds.prohibits("launch"))
        for invalid in (last, replace(first, scope="project"), replace(first, candidate_id="site"),
                        replace(first, authority_id="not-cited"), replace(first, conflict_id="stale")):
            with self.subTest(choice=invalid), self.assertRaises(ValueError):
                reconcile(batch, self.intent, (invalid,))

    def test_installed_and_safety_contradictions_cannot_be_chosen(self):
        installed = replace(self.facts[4], condition="installed")
        power = observation("power", "rated_power", 400, "module", "M", "STC")
        for fact, value, code in ((installed, "other", "installed_contradiction"), (power, 300, "safety")):
            with self.subTest(code=code):
                facts = tuple(item for item in self.facts if item.fact_id != fact.fact_id)
                batch = replace(self.batch, facts=(*facts, fact, replace(fact, fact_id="other", normalized=value)))
                ledger, spec, policy = reconcile(batch, self.intent, ())
                conflict, = ledger.conflicts
                self.assertEqual(conflict.code, code)
                self.assertIsNone(spec)
                self.assertTrue(policy.holds.prohibits("launch"))
                choice = domain.EvidenceChoice("id", conflict.conflict_id, "other", fact.scope, "owner", "pick")
                with self.assertRaisesRegex(ValueError, "non-waivable"):
                    reconcile(batch, self.intent, (choice,))

    def test_choice_cannot_follow_reused_authority_id_into_another_revision(self):
        permit = replace(self.source, source_id="permit")
        authority = replace(self.facts[-1], source_id="permit")
        alternate = replace(self.facts[4], fact_id="alternate", normalized="plan-b", raw="plan-b")
        batch = domain.ExtractionBatch((self.source, permit), (*self.facts[:-1], authority, alternate))
        intent = replace(self.intent, active_revisions=(("register", "A"), ("permit", "A")))
        conflict, = reconcile(batch, intent, ())[0].conflicts
        choice = domain.EvidenceChoice("select", conflict.conflict_id, "survey", "plane", "owner", "approved")
        self.assertIsNotNone(reconcile(batch, intent, (choice,))[1])
        revised = replace(permit, revision="B", sha256="f" * 64)
        updated = replace(authority, revision="B", normalized="new permit", raw="new permit")
        changed = domain.ExtractionBatch((self.source, revised), (*self.facts[:-1], updated, alternate))
        current = replace(intent, active_revisions=(("permit", "B"), ("register", "A")))
        with self.assertRaisesRegex(ValueError, "stale|non-waivable"):
            reconcile(changed, current, (choice,))

    def test_installed_geometry_disagreement_across_columns_needs_source_correction(self):
        first = replace(self.facts[4], condition="installed")
        other = replace(first, fact_id="other", model_column="drawing", normalized="other layout")
        batch = replace(self.batch, facts=(*self.facts[:4], first, other, self.facts[-1]))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertIsNone(spec)
        self.assertEqual(ledger.conflicts[0].code, "installed_contradiction")
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertTrue({"survey", "other"}.isdisjoint(ledger.resolved_ids))

    def test_unselected_plane_does_not_supply_or_block_selected_geometry(self):
        other = replace(self.facts[4], applicability="annex", fact_id="annex")
        disputed = replace(other, fact_id="annex-other", normalized="layout-2")
        batch = replace(self.batch, facts=(*self.facts, other, disputed))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertIsNotNone(spec)
        self.assertIn(other, ledger.facts)
        self.assertTrue({"annex", "annex-other"}.isdisjoint(ledger.resolved_ids))
        self.assertFalse(policy.holds.prohibits("launch"))
        missing = replace(self.intent.planes[0], geometry_fact_id="annex")
        ledger, spec, policy = reconcile(batch, replace(self.intent, planes=(missing,)), ())
        self.assertIsNone(spec)
        self.assertIn("geometry", ledger.gaps)
        self.assertTrue(policy.holds.prohibits("launch"))

    def test_unrelated_wiring_evidence_does_not_fill_missing_binding(self):
        record = observation("existing", "installed_wiring", self.topology.topology_id, condition="installed")
        batch = replace(self.batch, facts=(*self.facts, record))
        installed = domain.InstalledWiring(self.topology, ("missing",))
        proposal = domain.ProposedWiring(self.topology, ("missing",), None)
        for purpose, wiring, gap in (("as_built", installed, "installed_wiring"),
                                     ("design", proposal, "authorization")):
            with self.subTest(purpose=purpose):
                intent = replace(self.intent, purpose=purpose, wiring=wiring)
                ledger, spec, policy = reconcile(batch, intent, ())
                self.assertIsNone(spec)
                self.assertIn(gap, ledger.gaps)
                self.assertTrue(policy.holds.prohibits("launch"))
                self.assertEqual(ledger.holds, policy.holds)

    def test_tariff_alternatives_do_not_block_physical_spec(self):
        rate = observation("rate", "tariff", 0.10, "commercial")
        other = replace(rate, fact_id="alt-rate", normalized=0.12)
        batch = replace(self.batch, facts=(*self.facts, rate, other))
        intent = replace(self.intent, required_evidence=("native_readback", "settlement"))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertTrue(policy.holds.prohibits("compare"))
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertIsNotNone(spec)
        choice = domain.EvidenceChoice("pick", ledger.conflicts[0].conflict_id, "rate", "commercial", "owner", "signed")
        chosen, spec, policy = reconcile(batch, intent, (choice,))
        self.assertEqual(chosen.gaps, ())
        self.assertEqual(spec.holds, domain.HoldSet(()))

    def test_as_built_evidence_and_child_lineage(self):
        record = observation("as-built", "installed_wiring", self.topology.topology_id, condition="installed")
        batch = replace(self.batch, facts=(*self.facts, record))
        installed = domain.InstalledWiring(self.topology, ("as-built",))
        intent = replace(self.intent, purpose="as_built", wiring=installed, authority_ids=())
        original = reconcile(batch, intent, ())[1]
        self.assertEqual(original.wiring, installed)
        parent = domain.ParentLineage(original.spec_id, self.topology.topology_id)
        child = domain.ProposedWiring(replace(self.topology, name="child"), ("owner",), parent.topology_id)
        revised = replace(self.intent, purpose="revision", wiring=child, parent=parent)
        spec = reconcile(batch, revised, ())[1]
        self.assertEqual(spec.parent, parent)
        self.assertNotEqual(original.wiring.topology.topology_id, spec.wiring.topology.topology_id)
        ledger, spec, policy = reconcile(batch, replace(revised, parent=None), ())
        self.assertIn("parent_lineage", ledger.gaps)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))

    def test_incomplete_intent_and_inconsistent_inventory(self):
        intent = ReconciliationIntent("design", "campus", "fixed_ground", (("register", "A"),), 0, ("one",))
        ledger, spec, policy = reconcile(replace(self.batch, facts=()), intent, ())
        self.assertIsNone(spec)
        self.assertTrue({"total_quantity", "site", "authorization", "wiring", "equipment"} <= set(ledger.gaps))
        self.assertTrue(policy.holds.prohibits("launch"))
        too_small = replace(self.intent.planes[0], module_capacity=11)
        with self.assertRaisesRegex(ValueError, "plane inventory"):
            reconcile(self.batch, replace(self.intent, planes=(too_small,)), ())
        with self.assertRaisesRegex(ValueError, "mandatory_readback"):
            reconcile(self.batch, replace(self.intent, required_evidence=("IL_Imax",)), ())

    def test_missing_citation_and_disputed_authority_are_not_promoted(self):
        missing = replace(self.intent.physical_intent, export_limit_kw=4, export_fact_id="absent")
        ledger, spec, policy = reconcile(self.batch, replace(self.intent, physical_intent=missing), ())
        self.assertIsNone(spec)
        self.assertIn("export_limit", ledger.gaps)
        self.assertTrue(policy.holds.prohibits("launch"))
        contradictory = observation("refused", "authorization", "denied", condition="approved")
        batch = replace(self.batch, facts=(*self.facts, contradictory))
        ledger, spec, policy = reconcile(batch, self.intent, ())
        self.assertIsNone(spec)
        self.assertEqual(ledger.authority_ids, ())
        self.assertIn("authorization", ledger.gaps)
        self.assertTrue(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "authority citation"):
            reconcile(batch, replace(self.intent, authority_ids=("site",)), ())

    def test_explicit_authorized_policy_binds_independent_basis(self):
        basis = observation("basis", "zero_loss_comparison_basis", "yield", condition="approved")
        batch = replace(self.batch, facts=(*self.facts, basis))
        change = domain.AuthorizedChange("geometry", "owner", "d" * 64)
        request = replace(self.intent, changes=(change,), authority_ids=("owner", "basis"),
                          zero_loss_comparison_basis=domain.ZeroLossBasis("basis", "compare yield"))
        ledger, spec, policy = reconcile(batch, request, ())
        self.assertEqual(policy.changes, (change,))
        self.assertEqual(policy.zero_loss_comparison_basis, request.zero_loss_comparison_basis)
        self.assertEqual(spec.ledger.ledger_id, ledger.ledger_id)
        with self.assertRaisesRegex(ValueError, "locked change"):
            reconcile(batch, replace(request, locked_fields=("geometry",)), ())

    def test_roof_scope_requires_exact_section_or_limited_authority(self):
        roof = replace(self.intent, family="ci_roof")
        ledger, spec, policy = reconcile(self.batch, roof, ())
        self.assertIsNone(spec)
        self.assertIn("roof_authority_missing", {hold.code for hold in ledger.holds.holds})
        self.assertTrue(policy.holds.prohibits("launch"))
        study = observation("study", "study_only_authority", "preview", "plane", "south", "study_only")
        batch = replace(self.batch, facts=(*self.facts, study))
        plane = replace(roof.planes[0], roof_authority_id="study")
        request = replace(roof, planes=(plane,), authority_ids=("owner", "study"))
        ledger, spec, policy = reconcile(batch, request, ())
        self.assertIsNotNone(spec)
        self.assertFalse(ledger.holds.prohibits("launch"))
        for use in ("recommend", "construct", "quote"):
            self.assertTrue(policy.holds.prohibits(use))
        with self.assertRaisesRegex(ValueError, "does not cover plane"):
            wrong = replace(study, applicability="east")
            reconcile(replace(batch, facts=(*self.facts, wrong)), request, ())


class GroundLayoutTests(unittest.TestCase):
    parcel = ((0, 0), (8, 0), (8, 7), (0, 7))
    cutout = ((3, 0), (5, 0), (5, 7), (3, 7))
    options = GroundOptions(30, 0, 3, 1, 2, 1, 0.5, setback_m=1)

    def test_closed_polygon_exclusions_projection_rise_and_corner_frame(self):
        kernel = Mock()
        front = 1 + math.sqrt(3)
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 2, front)]
        corners = [(1, front, 0.5), (3, front, 0.5), (3, 1, 1.5), (1, 1, 1.5)]
        kernel.batch_table_corners_3d_rs.return_value = [corners]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            tables = plan_ground_layout((*self.parcel, self.parcel[0]), (self.cutout,), options=self.options)
        self.assertEqual(tables, (tuple(corners),))
        args = kernel.plan_ground_polygon_layout_rs.call_args.args
        self.assertEqual(args[:7], (self.parcel, (self.cutout,), 0, 3, 1, 0, 1))
        self.assertAlmostEqual(args[7], math.sqrt(3))
        self.assertAlmostEqual(args[9], 1.0)
        kernel.batch_table_corners_3d_rs.assert_called_once_with(((0, 2, front, 0.5, 2, 2, 30, 0, 0, 0, 0, False),))

    def test_landscape_rows_gaps_slope_and_column_limit(self):
        options = replace(self.options, module_orientation="landscape", module_rows=2, spacing_y_m=0.1,
                          spacing_x_m=0.02, base_slope_deg=-10, max_table_columns=2)
        self.assertAlmostEqual(options.shed_depth_m, 2.1)
        self.assertEqual(options.cell_width_m, 2)
        self.assertAlmostEqual(options.projected_depth_m, 2.1 * math.cos(math.radians(30)))
        kernel = Mock()
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 3, 6.04, 4, 3)]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}), self.assertRaisesRegex(ValueError, "column"):
            plan_ground_layout(self.parcel, (), options=options)
        self.assertEqual(kernel.plan_ground_polygon_layout_rs.call_args.args[-1], 2)

    def test_nonphysical_options_rejected_before_dispatch(self):
        for changes in ({"pitch_m": 1.7}, {"module_width_m": -1}, {"module_rows": True}, {"module_rows": 0},
                        {"max_table_columns": 0}, {"max_table_columns": True}, {"spacing_x_m": -1},
                        {"spacing_y_m": -1}, {"ground_clearance_m": -0.1}, {"setback_m": -0.1},
                        {"tilt_deg": 90}, {"azimuth_deg": 200}, {"base_slope_deg": 46},
                        {"module_length_m": math.inf}, {"pitch_m": math.nan}, {"module_orientation": "either"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.options, **changes)

    def test_invalid_boundary_and_exclusions(self):
        for polygon in ((), ((0, 0), (1, 0), (2, 0)), ((0, 0), (1, 1), (2, 0), (0, 0), (0, 3)),
                        ((0, 0), (6, 4), (0, 4), (4, 0)), ((0, 0), (math.nan, 1), (1, 0)),
                        ((0, 0), (2, 0), (1, 0), (1, 1)), ((0, 0), (0, 1), (True, 0))):
            with self.subTest(polygon=polygon):
                with self.assertRaises(ValueError):
                    plan_ground_layout(polygon, (), options=self.options)
                with self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (polygon,), options=self.options)

    def test_refuse_empty_or_incomplete_native_layout(self):
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = []
            with self.assertRaisesRegex(ValueError, "no tables fit"):
                plan_ground_layout(self.parcel, (self.parcel,), options=self.options)
            kernel.batch_table_corners_3d_rs.assert_not_called()
            kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 2, 3)]
            for corners in ([], [[(1, 1, 0)] * 4], [[(1, 1, math.inf)] * 4]):
                kernel.batch_table_corners_3d_rs.return_value = corners
                with self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (), options=self.options)

    def test_notch_crossing_and_wholly_enclosed_exclusion_are_not_silently_accepted(self):
        notch = ((0, 0), (8, 0), (8, 6), (0, 6), (0, 0.4), (5, 0.4), (5, 0.25), (0, 0.25))
        island = ((0.3, 0.3), (0.4, 0.3), (0.4, 0.4), (0.3, 0.4))
        options = replace(self.options, tilt_deg=0, setback_m=0, max_table_columns=2)
        kernel = Mock()
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 1, 2)]
        quad = ((0, 2, 0.5), (2, 2, 0.5), (2, 0, 0.5), (0, 0, 0.5))
        kernel.batch_table_corners_3d_rs.return_value = [quad]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            with self.assertRaisesRegex(ValueError, "crosses parcel"):
                plan_ground_layout(notch, (), options=options)
            for exclusion in (self.parcel, island, island[::-1]):
                with self.assertRaisesRegex(ValueError, "overlaps exclusion"):
                    plan_ground_layout(self.parcel, (exclusion,), options=options)
            self.assertEqual(plan_ground_layout(self.parcel[::-1], (), options=options), (quad,))

    def test_native_repeated_or_misplaced_quads_are_not_additional_capacity(self):
        options = replace(self.options, tilt_deg=0)
        kernel = Mock()
        row = (1, 1, 2, 2, 2, 3)
        quad = ((1, 3, 0.5), (3, 3, 0.5), (3, 1, 0.5), (1, 1, 0.5))
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = [row, (1, 2, 2, 2, 2, 3)]
            kernel.batch_table_corners_3d_rs.return_value = [quad, quad]
            with self.assertRaisesRegex(ValueError, "overlapping"):
                plan_ground_layout(self.parcel, (), options=options)
            kernel.plan_ground_polygon_layout_rs.return_value = [row]
            kernel.batch_table_corners_3d_rs.return_value = [quad[::-1]]
            with self.assertRaisesRegex(ValueError, "orientation"):
                plan_ground_layout(self.parcel, (), options=options)

    def test_setback_and_native_inventory_are_checked_independently(self):
        options = replace(self.options, tilt_deg=0)
        kernel = Mock()
        kernel.batch_table_corners_3d_rs.return_value = [[(0, 3, 0.5), (2, 3, 0.5), (2, 1, 0.5), (0, 1, 0.5)]]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 1, 3)]
            with self.assertRaisesRegex(ValueError, "setback"):
                plan_ground_layout(self.parcel, (), options=options)
            for row in ((1, 1, True, 1, 1, 3), (1, 1, 1, 2, 1, 3), (1, 1, 2, 2, math.nan, 3), (1, 1)):
                kernel.plan_ground_polygon_layout_rs.return_value = [row]
                with self.subTest(row=row), self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (), options=options)


class ShadingTests(unittest.TestCase):
    table = ((0, 0, 0), (2, 0, 0), (2, 2, 0), (0, 2, 0))
    cover = ((-5, -5, 2), (5, -5, 2), (0, 6, 2))

    @classmethod
    def setUpClass(cls):
        cls.weather = domain.WeatherSeries("a" * 64, tuple(range(0, 8760 * 3600, 3600)), 3600,
                                           (800,) * 8760, (20,) * 8760, (100,) * 8760)

    def test_annual_percent_is_not_fraction_and_tables_are_distinct(self):
        kernel = Mock()
        other = tuple((west + 3, south, height) for west, south, height in self.table)
        kernel.raycast_scene_annual_shading_rs.return_value = ([50, 0], [[0.5] * 24, [0] * 24], 25)
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            result = annual_shading((self.table, other), self.weather, latitude_deg=35, obstacles=(self.cover,))
        self.assertEqual(result, 0.25)
        kernel.raycast_scene_annual_shading_rs.assert_called_once_with(
            35, self.weather.ghi_w_m2, self.weather.dhi_w_m2,
            ((*self.table, 0), (*other, 1)), (self.cover,), 5, True,
        )

    def test_directional_samples_share_only_their_own_object_id(self):
        kernel = Mock()
        kernel.raycast_bvh_shading_rs.return_value = [0.4]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            result = directional_shading((self.table,), ((0, 0, 2),), obstacles=(self.cover,))
        self.assertEqual(result, (0.4,))
        triangles, samples, directions = kernel.raycast_bvh_shading_rs.call_args.args
        self.assertEqual([triangle[-1] for triangle in triangles], [-1, 0, 0])
        self.assertEqual(samples[0], ((1, 1, 0.002), 0))
        self.assertEqual(len(samples), 5)
        self.assertEqual(directions, [(0, 0, 1)])

    def test_degenerate_scene_and_rays_fail_before_dispatch(self):
        for ray in ((0, 0, 0), (0, 1, 0), (0, 0, -1), (math.inf, 0, 1), (0, 1)):
            with self.subTest(ray=ray), self.assertRaises(ValueError):
                directional_shading((self.table,), (ray,), obstacles=())
        for tables in ((), (self.table, self.table[::-1]), ((self.table[0],) * 4,),
                       (((0, 0, 0), (1, 1, 0), (0, 1, 0), (1, 0, 0)),),
                       ((*self.table[:3], (0, 2, 1)),), ((*self.table[:3], (0, 2, math.nan)),)):
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                annual_shading(tables, self.weather, latitude_deg=35, obstacles=())
        with self.assertRaisesRegex(ValueError, "degenerate"):
            annual_shading((self.table,), self.weather, latitude_deg=35, obstacles=(((0, 1, 1),) * 3,))

    def test_incomplete_or_diffuse_only_weather_is_not_zero_loss(self):
        short = domain.WeatherSeries("b" * 64, (0,), 3600, (100,), (20,), (20,))
        night = tuple(800 if hour % 24 == 0 else 0 for hour in range(8760))
        for weather in (short, replace(self.weather, dhi_w_m2=None),
                        replace(self.weather, dhi_w_m2=(900,) * 8760),
                        replace(self.weather, dhi_w_m2=self.weather.ghi_w_m2),
                        replace(self.weather, ghi_w_m2=night, dhi_w_m2=(0,) * 8760),
                        replace(self.weather, timestamps_utc=tuple(stamp + 3600 for stamp in self.weather.timestamps_utc))):
            with self.assertRaises(ValueError):
                annual_shading((self.table,), weather, latitude_deg=35, obstacles=())
        with self.assertRaisesRegex(ValueError, "latitude"):
            annual_shading((self.table,), self.weather, latitude_deg=90, obstacles=())

    def test_reject_incomplete_or_out_of_bounds_native_shading(self):
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            for result in (None, ([], [], 0), ([5], [[0] * 23], 5), ([5], [[0] * 24], 101),
                           ([math.nan], [[0] * 24], 5), ([5], [[0] * 24], 0), ([0], [[math.nan] * 24], 0)):
                kernel.raycast_scene_annual_shading_rs.return_value = result
                with self.assertRaises(ValueError):
                    annual_shading((self.table,), self.weather, latitude_deg=35, obstacles=())
            kernel.raycast_bvh_shading_rs.return_value = [-0.01]
            with self.assertRaisesRegex(ValueError, "fraction"):
                directional_shading((self.table,), ((0, 0, 1),), obstacles=())

    def test_sparse_daylight_clear_and_covered_are_valid_endpoints(self):
        flux = tuple(500 if hour == 12 else 0 for hour in range(8760))
        weather = replace(self.weather, ghi_w_m2=flux, dhi_w_m2=(0,) * 8760)
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            for fraction in (0, 1):
                obstacles = (self.cover,) if fraction else ()
                percent = 100 * fraction
                kernel.raycast_scene_annual_shading_rs.return_value = ([percent], [[fraction] * 24], percent)
                result = annual_shading((self.table,), weather, latitude_deg=35, obstacles=obstacles)
                self.assertEqual(result, fraction)
            with self.assertRaisesRegex(ValueError, "incident beam"):
                annual_shading((self.table,), weather, latitude_deg=89, obstacles=())
            self.assertEqual(kernel.raycast_scene_annual_shading_rs.call_count, 2)

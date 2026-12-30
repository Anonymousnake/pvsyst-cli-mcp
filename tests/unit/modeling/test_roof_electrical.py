"""Source checks use known kernel responses; the compiled lane exercises the same cases."""

from dataclasses import FrozenInstanceError, replace
import math
import sys
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto import domain
from pvsyst_auto.modeling.electrical import validate_electrical
from pvsyst_auto.modeling.roof import (
    RoofOptions, cluster_roof_orientations, plan_roof_layout, roof_holds, validate_roof_revision,
)
from pvsyst_auto.modeling.wiring import propose_wiring
from pvsyst_auto.native.codecs import decode_component
from tests.support.electrical import KernelCase, known_kernel


DECK = domain.Plane("deck", 10, 0, 48, "survey", "section")
ANNEX = domain.Plane("annex", 15, 90, 24, "annex-survey", "study")
CLEAR = domain.HoldSet(())
INVERTERS = (domain.Inverter("unit", "Inverter", 2),)
OPTIONS = RoofOptions(1, 2, 0, 0, 0, 0, 8, "flush")
BOUNDARY = ((0, 0), (6, 0), (6, 4), (0, 4))


def topology(*, count=12, parallel=2, name="installed"):
    strings = tuple(domain.StringAssignment(f"S{index}", "deck", "Module", count, "unit", 1)
                    for index in range(parallel))
    return domain.Topology(name, strings)


def ledger(circuits, *, purpose="as_built", revision="A", planes=(DECK,)):
    rows = [
        ("site", "site", "plant", "project", "campus", "declared"),
        ("total", "total_quantity", sum(item.module_count for item in circuits.strings),
         "project", "campus", "declared"),
        ("pan", "equipment", "Module", "module", "Module", "declared"),
        ("ond", "equipment", "Inverter", "inverter", "Inverter", "declared"),
        ("permit", "authorization", "change", "project", "campus", "approved"),
        ("wires", "installed_wiring", circuits.topology_id, "project", "campus", "installed"),
    ]
    authority = ["permit"]
    for plane in planes:
        rows.append((plane.geometry_fact_id, "geometry", f"tilt={plane.tilt_deg}",
                     "plane", plane.plane_id, "declared"))
        if plane.roof_authority_id == "study":
            rows.append(("study", "study_only_authority", "sensitivity", "plane", plane.plane_id, "study_only"))
            authority.append("study")
        elif plane.roof_authority_id:
            rows.append((plane.roof_authority_id, "roof_section", "drawing", "plane", plane.plane_id, "declared"))
    facts = tuple(domain.CandidateFact(
        key, f"line:{index}", "register", revision, field, str(value), value,
        domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
    ) for index, (key, field, value, scope, subject, condition) in enumerate(rows))
    source = domain.Source("register", revision, domain.fingerprint("synthetic", facts), "e" * 64)
    return domain.EvidenceLedger((source,), facts, purpose, "campus", tuple(authority),
                                 tuple(item.fact_id for item in facts), (), (), (), (), (), CLEAR)


def project(circuits, planes=(DECK,)):
    register = ledger(circuits, planes=planes)
    quantity = register.cite("total", "total_quantity").normalized
    intent = domain.PhysicalIntent("plant", "site", "c" * 64, quantity, "total", False)
    equipment = (domain.Equipment("module", "Module", "a" * 64, "pan"),
                 domain.Equipment("inverter", "Inverter", "b" * 64, "ond"))
    return domain.ProjectSpec(register, "ci_roof", intent, planes, equipment,
                              domain.InstalledWiring(circuits, ("wires",)), None, roof_holds(register, planes))


def components():
    ratings = dict(Technol="mtSiMono", GRef=1000, TRef=25, Voc=45, Vmp=38, ISC=10, Imp=9.5,
                   NCelS=60, RSerie=0.2, RShunt=500, Rp_0=2000, Rp_Exp=5.5, MuISC=5,
                   muGamma=-0.0004, PNom=361, VMaxIEC=1500)
    fields = tuple(domain.NativeField(("pvModule",), key, str(value)) for key, value in ratings.items())
    pan = domain.NativeComponentSnapshot("PAN", "a" * 64, fields, "Module",
                                         operating_current_a=9.5, short_circuit_current_a=10)
    converter = dict(VMppMin=200, VMPPMax=800, VAbsMax=1000, IDCMax=42)
    fields = tuple(domain.NativeField(("pvGInverter", "Converter"), key, str(value))
                   for key, value in converter.items())
    ond = domain.NativeComponentSnapshot("OND", "b" * 64, fields, "Inverter", 2, 2, 20, 25)
    return pan, ond


class LayoutTests(KernelCase):
    def test_projected_translated_pitch_and_azimuth(self):
        plane = replace(DECK, module_capacity=1, tilt_deg=30, azimuth_deg=90)
        shape = ((100, 50), (100, 47), (105, 47), (105, 50))
        quad, = plan_roof_layout(shape, (), plane=plane, options=OPTIONS)
        self.assertAlmostEqual(math.dist(quad[0], quad[1]), 1)
        self.assertAlmostEqual(math.dist(quad[0], quad[3]), 2)
        self.assertAlmostEqual(quad[0][0], 100)
        self.assertAlmostEqual(quad[1][1], 49)
        self.assertAlmostEqual(quad[3][0], 100 + math.sqrt(3))
        self.assertAlmostEqual(quad[3][2], 9)
        with self.assertRaisesRegex(ValueError, "high edge"):
            plan_roof_layout(shape, (), plane=plane, options=replace(OPTIONS, max_high_edge_m=8.99))

    def test_cluster_sections_without_merging_authorities(self):
        planes = (replace(DECK, module_capacity=1), replace(DECK, plane_id="next", module_capacity=1),
                  replace(ANNEX, module_capacity=1))
        layouts = tuple((plane, plan_roof_layout(BOUNDARY, (), plane=plane, options=OPTIONS)) for plane in planes)
        self.assertEqual(cluster_roof_orientations(layouts, tolerance_deg=0.1), (("annex",), ("deck", "next")))

    def test_clustering_rejects_reused_or_malformed_geometry(self):
        plane = replace(DECK, module_capacity=1)
        quad, = plan_roof_layout(BOUNDARY, (), plane=plane, options=OPTIONS)
        for wrong in (replace(plane, tilt_deg=plane.tilt_deg + 2), replace(plane, azimuth_deg=-90)):
            with self.subTest(plane=wrong), self.assertRaisesRegex(ValueError, "orientation"):
                cluster_roof_orientations(((wrong, (quad,)),), tolerance_deg=5)
        for invalid in (quad[:3], (quad[0],) * 4, (*quad[:2], quad[0], quad[3]), (*quad[:3], (1, 2, math.inf))):
            with self.subTest(quad=invalid), self.assertRaises(ValueError):
                cluster_roof_orientations(((plane, (invalid,)),), tolerance_deg=0.5)

    def test_flush_and_raised_second_row_have_different_elevations(self):
        plane = replace(DECK, tilt_deg=30, module_capacity=2)
        shape = ((10, 20), (11, 20), (11, 25), (10, 25))
        for mounting, pitch, elevation in (("flush", 2.5 * math.cos(math.pi / 6), 9.25),
                                           ("raised", math.sqrt(3) + 0.5, 8)):
            options = replace(OPTIONS, mounting=mounting, row_spacing_m=0.5)
            if hasattr(self, "fixture"):
                self.fixture.pack_roof_grid_rs.return_value = [(0, 0, 1, 1, 1), (0, pitch, 1, 1, 1)]
            first, second = plan_roof_layout(shape, (), plane=plane, options=options)
            self.assertAlmostEqual(second[0][1] - first[0][1], pitch)
            self.assertAlmostEqual(second[0][2], elevation)
            self.assertAlmostEqual(second[2][2], elevation + 1)

    def test_cutout_crossing_a_boundary_and_clearance(self):
        plane = replace(DECK, tilt_deg=0)
        hole = ((2.2, -1), (2.8, -1), (2.8, 1), (2.2, 1))
        options = replace(OPTIONS, cutout_clearance_m=0.25)
        expected = {(0, 0), (4, 0), (5, 0)} | {(column, 2) for column in range(6)}
        if hasattr(self, "fixture"):
            expanded = [(1.95, -1.25), (3.05, -1.25), (3.05, 1.25), (1.95, 1.25)]
            self.fixture.offset_polygon_2d_rs.return_value = expanded
            self.fixture.clip_polygon_2d_rs.return_value = ([expanded], 1.375)
            self.fixture.pack_roof_grid_rs.return_value = [(*point, 1, 1, 1) for point in sorted(expected)]
        quads = plan_roof_layout(BOUNDARY, (hole,), plane=plane, options=options)
        self.assertEqual({quad[0][:2] for quad in quads}, expected)

    def test_cutout_uses_clearance_before_clipping_and_capacity(self):
        hole = ((2, 1), (3, 1), (3, 3), (2, 3))
        expanded = [[1.5, 0.5], [3.5, 0.5], [3.5, 3.5], [1.5, 3.5]]
        kernel = known_kernel()
        kernel.offset_polygon_2d_rs = Mock(return_value=expanded)
        kernel.clip_polygon_2d_rs = Mock(return_value=([expanded], 6))
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            plan_roof_layout(BOUNDARY, (hole,), plane=DECK, options=replace(OPTIONS, cutout_clearance_m=0.5))
        kernel.offset_polygon_2d_rs.assert_called_once_with(hole, 0.5)
        kernel.clip_polygon_2d_rs.assert_called_once_with(BOUNDARY, expanded, "intersection")
        args = kernel.pack_roof_grid_rs.call_args.args
        self.assertEqual(args[1], (tuple(map(tuple, expanded)),))
        self.assertEqual(args[-3:], (False, 1, DECK.module_capacity))

    def test_invalid_geometry_and_unplaceable_planes_fail_closed(self):
        for polygon in ((), ((0, 0), (1, 1), (2, 2)), ((0, 0), (0, 2), (math.nan, 3)),
                        ((0, 0), (1, 2), (0, 0), (1, 3))):
            with self.subTest(polygon=polygon), self.assertRaises(ValueError):
                plan_roof_layout(polygon, (), plane=DECK, options=OPTIONS)
        with self.assertRaisesRegex(ValueError, "vertical"):
            plan_roof_layout(BOUNDARY, (), plane=replace(DECK, tilt_deg=90), options=OPTIONS)
        kernel = known_kernel()
        kernel.pack_roof_grid_rs.return_value = []
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}), self.assertRaisesRegex(ValueError, "fit"):
            plan_roof_layout(BOUNDARY, (), plane=DECK, options=OPTIONS)

    def test_invalid_roof_options(self):
        for key, value in (("module_width_m", 0), ("row_spacing_m", -1), ("setback_m", math.inf),
                           ("cutout_clearance_m", True), ("mounting", "unselected")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replace(OPTIONS, **{key: value})


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.register = ledger(topology(), planes=(DECK, ANNEX))

    def test_documented_plane_does_not_release_study_neighbor(self):
        self.assertEqual(roof_holds(self.register, (DECK,)), CLEAR)
        holds = roof_holds(self.register, (DECK, ANNEX))
        self.assertEqual({item.code for item in holds.holds}, {
            "sensitivity_only", "recommendation_restricted", "construction_restricted", "quotation_restricted",
        })
        for hold in holds.holds:
            self.assertEqual(hold.subject, ANNEX.plane_id)
            self.assertIn("study", hold.evidence_ids)
        self.assertFalse(holds.prohibits("launch"))
        self.assertFalse(holds.prohibits("compare"))
        for use in ("recommend", "construct", "quote"):
            self.assertTrue(holds.prohibits(use))
        retained = replace(self.register, holds=holds)
        self.assertEqual(roof_holds(retained, (DECK,)), holds)

    def test_absent_cross_plane_and_unapproved_authority_block(self):
        for citation in (None, "missing", "section", "study"):
            with self.subTest(citation=citation):
                register = replace(self.register, authority_ids=("permit",))
                holds = roof_holds(register, (replace(ANNEX, roof_authority_id=citation),))
                self.assertTrue(holds.prohibits("launch"))
                hold, = holds.holds
                self.assertEqual(hold.code, "roof_authority_missing")
                self.assertIn("annex", hold.remedy)
                self.assertIn("study-only", hold.remedy)

    def test_selected_sectionless_plane_blocks_a_mixed_project(self):
        missing = replace(DECK, roof_authority_id=None)
        spec = project(topology(), (missing, ANNEX))
        holds = spec.holds
        self.assertTrue(holds.prohibits("launch"))
        self.assertEqual(len(holds.holds), 5)
        self.assertEqual({item.subject for item in holds.holds if "launch" in item.prohibited_uses}, {"deck"})
        self.assertEqual({item.subject for item in holds.holds if item.code == "sensitivity_only"}, {"annex"})

    def test_neither_study_nor_documented_authority_can_cross_planes(self):
        for plane in (replace(DECK, roof_authority_id="study"), replace(ANNEX, roof_authority_id="section")):
            holds = roof_holds(self.register, (plane,))
            self.assertTrue(holds.prohibits("launch"))
            self.assertEqual(holds.holds[0].subject, plane.plane_id)

    def test_unresolved_section_cannot_cover_a_plane(self):
        resolved = tuple(key for key in self.register.resolved_ids if key != "section")
        register = replace(self.register, resolved_ids=resolved)
        self.assertTrue(roof_holds(register, (DECK,)).prohibits("launch"))

    def test_restriction_holds_retain_uses_for_documented_and_study_planes(self):
        block = domain.SourceBlock(1, "register", "A", "a" * 64, "section", 0, 2, "b" * 64)
        anchors = (domain.Anchor(1, "register", 0, 2, block.content_sha256, True),)
        for plane in (DECK, ANNEX):
            for code, expected in (("roof_authority_missing", "roof_authority_missing"),
                                   ("local_stop", "unresolved_conflict"), ("safety", "unresolved_conflict")):
                with self.subTest(plane=plane.plane_id, code=code):
                    claim = domain.RestrictionClaim("halt", "order", plane.plane_id, "plane", code,
                                                    ("launch",), anchors)
                    stop = domain.Hold("unresolved_conflict", "campus", "project", ("launch",),
                                       ("register",), "Obtain clearance.")
                    register = replace(self.register, blocks=(block,), restrictions=(claim,),
                                       holds=domain.HoldSet((stop,)))
                    holds = roof_holds(register, (plane,))
                    derived, = (h for h in holds.holds if h.evidence_ids == ("halt",))
                    self.assertEqual((derived.code, derived.prohibited_uses), (expected, ("launch",)))
                    self.assertEqual(derived.subject, plane.plane_id)
                    holds.includes(register.holds)

    def test_explicit_study_authority_is_independent_of_display_text(self):
        facts = tuple(replace(item, raw="display only") if item.fact_id == "study" else item
                      for item in self.register.facts)
        holds = roof_holds(replace(self.register, facts=facts), (ANNEX,))
        self.assertFalse(holds.prohibits("launch"))
        self.assertTrue(holds.prohibits("construct"))

    def test_stale_revision_cannot_cover_selected_geometry(self):
        for plane in (DECK, ANNEX):
            facts = tuple(replace(item, revision="B") if item.fact_id == plane.geometry_fact_id else item
                          for item in self.register.facts)
            sources = self.register.sources + (replace(self.register.sources[0], revision="B"),)
            register = replace(self.register, facts=facts, sources=sources)
            holds = roof_holds(register, (plane,))
            self.assertTrue(holds.prohibits("launch"))
            self.assertIn("revision B", holds.holds[0].remedy)

    def test_ambiguous_or_unrelated_geometry_rejected(self):
        for planes in ((), (DECK, DECK), (replace(ANNEX, geometry_fact_id="survey"),)):
            with self.subTest(planes=planes), self.assertRaises(ValueError):
                roof_holds(self.register, planes)


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.parent = project(topology())
        self.circuits = topology(name="revision")
        self.proposal = propose_wiring(self.circuits, authorization_ids=("permit",), parent=self.parent.wiring)
        self.plane = replace(DECK, tilt_deg=DECK.tilt_deg + 2, geometry_fact_id="new-survey",
                             roof_authority_id="new-section")

    def child(self, plane, revision="B"):
        register = ledger(self.circuits, purpose="revision", revision=revision, planes=(plane,))
        lineage = domain.ParentLineage(self.parent.spec_id, self.parent.wiring.topology.topology_id)
        child = replace(self.parent, planes=(plane,), ledger=register, parent=lineage, wiring=self.proposal,
                        holds=roof_holds(register, (plane,)))
        changes = (domain.AuthorizedChange("wiring", "permit", self.circuits.topology_id),
                   domain.AuthorizedChange("geometry", "permit", domain.fingerprint("roof-geometry", (plane,))))
        policy = domain.ConstraintPolicy(register, (), changes, ("native_readback",), 1, ("child",), None, child.holds)
        return child, policy

    def test_separately_cited_two_degree_revision_preserves_installed_parent(self):
        original = domain.encode_record(self.parent)
        child, policy = self.child(self.plane)
        validate_roof_revision(self.parent, child, policy=policy)
        self.assertEqual(child.planes[0].tilt_deg, self.parent.planes[0].tilt_deg + 2)
        self.assertNotEqual(child.spec_id, self.parent.spec_id)
        self.assertEqual(child.parent.topology_id, self.proposal.parent_topology_id)
        self.assertEqual(domain.encode_record(self.parent), original)
        with self.assertRaises(FrozenInstanceError):
            self.parent.wiring.topology = self.circuits

    def test_wrong_geometry_or_circuit_authorization_rejected(self):
        child, policy = self.child(self.plane)
        for change in policy.changes:
            changed = replace(policy, changes=(change,))
            with self.subTest(change=change.key), self.assertRaisesRegex(ValueError, "authorize"):
                validate_roof_revision(self.parent, child, policy=changed)
        altered = replace(child, planes=(replace(self.plane, tilt_deg=13),))
        with self.assertRaisesRegex(ValueError, "geometry"):
            validate_roof_revision(self.parent, altered, policy=policy)
        altered = replace(child, wiring=replace(self.proposal, topology=topology(count=11, name="other")))
        with self.assertRaisesRegex(ValueError, "topology"):
            validate_roof_revision(self.parent, altered, policy=policy)

    def test_reusing_parent_section_or_geometry_id_is_not_new_evidence(self):
        for plane in (replace(self.plane, geometry_fact_id="survey"), replace(self.plane, roof_authority_id="section")):
            child, policy = self.child(plane)
            with self.assertRaisesRegex(ValueError, "separate"):
                validate_roof_revision(self.parent, child, policy=policy)

    def test_relabeling_the_parent_survey_is_not_a_revision(self):
        child, policy = self.child(self.plane, revision="A")
        with self.assertRaisesRegex(ValueError, "separately issued"):
            validate_roof_revision(self.parent, child, policy=policy)

    def test_circuit_only_revision_requires_identical_retained_evidence(self):
        child, policy = self.child(DECK, revision="A")
        policy = replace(policy, changes=policy.changes[:1], locked_fields=("geometry",))
        validate_roof_revision(self.parent, child, policy=policy)
        rebound, changed = self.child(DECK, revision="B")
        with self.assertRaisesRegex(ValueError, "rebind"):
            validate_roof_revision(self.parent, rebound, policy=changed)

    def test_wrong_parent_blocked_policy_and_revoked_permit(self):
        child, policy = self.child(self.plane)
        wrong = replace(child, parent=replace(child.parent, spec_id="f" * 64))
        with self.assertRaisesRegex(ValueError, "parent"):
            validate_roof_revision(self.parent, wrong, policy=policy)
        stop = domain.Hold("safety", "deck", "plane", ("launch", "recommend"), ("new-survey",), "review")
        with self.assertRaisesRegex(ValueError, "launch"):
            validate_roof_revision(self.parent, child, policy=replace(policy, holds=domain.HoldSet((stop,))))

    def test_withdrawn_grant_and_active_launch_restriction_block_revision(self):
        child, policy = self.child(self.plane)
        block = domain.SourceBlock(1, "register", "B", "a" * 64, "order", 0, 2, "b" * 64)
        anchors = (domain.Anchor(1, "register", 0, 2, block.content_sha256, True),)
        owner = domain.Instrument("owner", "campus", "owner", "client", "B", "issued", True, anchors)
        grant = domain.GrantClaim("order", "owner", "campus", "revision", "grant", ("launch",), anchors)
        issued = replace(child.ledger, blocks=(block,), instruments=(owner,), grants=(grant,))
        approved = replace(policy, ledger=issued, granted_uses=("launch",))
        validate_roof_revision(self.parent, replace(child, ledger=issued), policy=approved)
        denied = replace(grant, claim_id="withdrawal", supersedes="order", disposition="deny", granted_uses=())
        restriction = domain.RestrictionClaim("stop", "owner", "deck", "plane", "owner_stop", ("launch",), anchors)
        stop = domain.Hold("unresolved_conflict", "deck", "plane", ("launch",), ("stop",), "Resolve withdrawal.")
        register = replace(issued, grants=(grant, denied), restrictions=(restriction,), holds=domain.HoldSet((stop,)))
        holds = roof_holds(register, child.planes)
        with self.assertRaisesRegex(ValueError, "positive grant"):
            replace(approved, ledger=register, holds=holds)
        with self.assertRaisesRegex(ValueError, "launch"):
            validate_roof_revision(self.parent, replace(child, ledger=register, holds=holds),
                                   policy=replace(policy, ledger=register, holds=holds))

    def test_direct_proposal_cannot_recycle_proposed_parent_authority(self):
        original = self.parent
        self.parent = replace(original, ledger=replace(original.ledger, purpose="design"),
                              wiring=propose_wiring(original.wiring.topology, authorization_ids=("permit",), parent=None))
        child, policy = self.child(self.plane)
        with self.assertRaisesRegex(ValueError, "separately authorize"):
            validate_roof_revision(self.parent, child, policy=policy)

    def test_installed_citation_cannot_be_reinterpreted_as_an_altered_circuit(self):
        original = self.parent.wiring.topology
        first, second = original.strings
        moved = replace(original, strings=(replace(first, mppt=2), second))
        with self.assertRaisesRegex(ValueError, "installed topology changed"):
            replace(self.parent, wiring=domain.InstalledWiring(moved, ("wires",)))
        proposed = propose_wiring(moved, authorization_ids=("permit",), parent=self.parent.wiring)
        self.assertEqual(proposed.topology.strings[0].mppt, 2)
        self.assertEqual(original.strings[0].mppt, 1)
        self.assertEqual(proposed.parent_topology_id, original.topology_id)

    def test_study_only_revision_keeps_restrictions(self):
        child, policy = self.child(replace(self.plane, roof_authority_id="study"))
        validate_roof_revision(self.parent, child, policy=policy)
        self.assertTrue(child.holds.prohibits("recommend"))
        self.assertEqual(len(child.holds.holds), 4)
        sensitivity = tuple(item for item in child.holds.holds if item.code == "sensitivity_only")
        weakened = replace(child, holds=domain.HoldSet(sensitivity))
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            validate_roof_revision(self.parent, weakened, policy=policy)

    def test_new_design_and_proposed_parent_lineage(self):
        first = propose_wiring(topology(), authorization_ids=("initial",), parent=None)
        self.assertIsNone(first.parent_topology_id)
        child = propose_wiring(self.circuits, authorization_ids=("child",), parent=first)
        self.assertEqual(child.parent_topology_id, first.topology.topology_id)
        with self.assertRaisesRegex(ValueError, "separate"):
            propose_wiring(self.circuits, authorization_ids=("initial",), parent=first)

    def test_no_implicit_authority_or_identity_revision(self):
        for citations in ((), ("",), ("wires",), ("permit", "permit"), (" permit",)):
            with self.subTest(citations=citations), self.assertRaises(ValueError):
                propose_wiring(self.circuits, authorization_ids=citations, parent=self.parent.wiring)
        with self.assertRaisesRegex(ValueError, "distinct"):
            propose_wiring(topology(), authorization_ids=("permit",), parent=self.parent.wiring)


class ElectricalTests(KernelCase):
    def setUp(self):
        super().setUp()
        self.pan, self.ond = components()
        self.spec = project(topology())

    def certified(self, design, **values):
        ledger = design.ledger
        facts = []
        for field, value in values.items():
            spec = domain.FIELD_SPECS[field]
            scope = "mppt" if "mppt" in spec.scopes else spec.scopes[0]
            model = "Module" if scope == "module" else "Inverter"
            facts.append(domain.CandidateFact("cert-" + field, f"line:{len(facts) + 1}", "register", "A", field,
                                              str(value), value, spec.unit, model, spec.conditions[0], "campus", scope))
        ledger = replace(ledger, facts=ledger.facts + tuple(facts),
                         resolved_ids=ledger.resolved_ids + tuple(item.fact_id for item in facts))
        return replace(design, ledger=ledger)

    def test_per_terminal_and_concurrent_limits_are_not_interchangeable(self):
        for terminal, tracker, excluded in ((11, 22, False), (9, 22, True), (11, 18, True)):
            with self.subTest(terminal=terminal, tracker=tracker):
                spec = self.certified(self.spec, terminal_current=terminal, operating_current=tracker)
                results = validate_electrical(spec, INVERTERS, components=components())
                failures = [item for item in results if item.status == "hard_infeasible"]
                self.assertEqual(bool(failures), excluded)
                for finding in failures:
                    self.assertIn("cert-terminal_current", finding.evidence_ids)
                    self.assertIn("cert-operating_current", finding.evidence_ids)
                    self.assertEqual("terminal" in finding.detail, terminal == 9)

    def test_declared_temperature_endpoints_change_reference_review_to_cited_exclusion(self):
        design = project(topology(count=21))
        spec = self.certified(design, cell_min_temperature=0, cell_max_temperature=70,
                              terminal_short_circuit=10.1, absolute_voltage=990)
        results = validate_electrical(spec, INVERTERS, components=components())
        rejected = [item for item in results if item.status == "hard_infeasible"]
        self.assertTrue(any("Voc" in item.detail and "990 V" in item.detail for item in rejected))
        self.assertTrue(any("terminal short-circuit" in item.detail for item in rejected))
        self.assertTrue(all("cert-cell_min_temperature" in item.evidence_ids for item in rejected))

    def test_single_design_temperature_checks_declared_endpoint_and_reports_missing_bound(self):
        for field, temperature, missing, point in (
            ("cell_min_temperature", 5, "maximum", (40.2, 9.44, 47.1, 9.9)),
            ("cell_max_temperature", 65, "minimum", (33.4, 9.58, 40.6, 10.2)),
        ):
            with self.subTest(field=field):
                kernel = known_kernel()
                matrix = kernel.evaluate_single_diode_matrix_rs
                voltage, current, voc, isc = point
                matrix.return_value.append((voltage * current, voltage, current, voc, isc))
                spec = self.certified(self.spec, **{field: temperature})
                with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
                    results = validate_electrical(spec, INVERTERS, components=components())
                self.assertEqual(matrix.call_args.args[8][-1], (1000, temperature))
                self.assertFalse(any(item.status == "hard_infeasible" for item in results))
                review, = [item for item in results if "missing design cell temperature" in item.detail]
                self.assertEqual(review.status, "review")
                self.assertIn("cert-" + field, review.evidence_ids)
                self.assertTrue(review.detail.endswith("Module " + missing))

    def test_reversed_design_temperatures_or_contradictory_rating_is_not_a_design_exclusion(self):
        for values in ({"cell_min_temperature": 39, "cell_max_temperature": 10},
                       {"mppt_count": 1}, {"open_circuit_voltage": 53}):
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, "cell temperatures|contradicts"):
                validate_electrical(self.certified(self.spec, **values), INVERTERS, components=components())

    def test_valid_installed_tracker_is_cited_and_unmodified(self):
        before = domain.encode_record(self.spec)
        results = validate_electrical(self.spec, INVERTERS, components=(self.ond, self.pan))
        passed, = [item for item in results if item.status == "pass"]
        self.assertEqual(passed.subject, "unit:MPPT:1")
        self.assertEqual(set(passed.evidence_ids), {"pan", "ond", "survey", "wires"})
        self.assertIn("19.0029 A", passed.detail)
        self.assertIn("20 A", passed.detail)
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))
        self.assertEqual(before, domain.encode_record(self.spec))

    def test_solved_gamma_saturation_and_milliamps_are_bound(self):
        kernel = known_kernel()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            validate_electrical(self.spec, INVERTERS, components=components())
        kernel.solve_pan_stc_mpp_rs.assert_called_once_with(10, 45, 9.5, 38, 60, 0.2, 500)
        args = kernel.simulate_single_diode_pmp_rs.call_args.args
        self.assertEqual(args[:7], (1000, 25, 45, 10, 60, 1.0497700265, -0.0004))
        self.assertEqual(args[-1], 0.005)
        thermal = 1.0497700265 * 60 * 1.380649e-23 * 298.15 / 1.602176634e-19
        expected = (10.004 - 0.09) / (math.exp(45 / thermal) - math.exp(2 / thermal))
        self.assertAlmostEqual(args[-2] / expected, 1)
        matrix = kernel.evaluate_single_diode_matrix_rs.call_args.args
        self.assertEqual(matrix[5:8], (0.005, -0.0004, 60))
        self.assertEqual(matrix[8][-1], (1000, 70))

    def test_missing_failed_or_nonphysical_fit_cannot_pass(self):
        for name, response in (("solve_pan_stc_mpp_rs", None),
                               ("simulate_single_diode_pmp_rs", (1, 2, 3)),
                               ("evaluate_single_diode_matrix_rs", []),
                               ("evaluate_single_diode_matrix_rs", [(math.nan, 1, 2, 3, 4)] * 6)):
            kernel = known_kernel()
            getattr(kernel, name).return_value = response
            with self.subTest(name=name), patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
                with self.assertRaises(ValueError):
                    validate_electrical(self.spec, INVERTERS, components=components())

    def test_tracker_terminal_and_current_limits_are_independent(self):
        cases = (("terminals_per_mppt", 1, "terminal count"),
                 ("operating_current_a", 19, "operating current"),
                 ("short_circuit_current_a", 19.99, "short-circuit current"))
        for key, value, message in cases:
            with self.subTest(key=key):
                ond = replace(self.ond, **{key: value, "operating_current_a": 19.5 if key != "operating_current_a" else value})
                results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
                failed, = [item for item in results if item.status == "hard_infeasible"]
                self.assertIn(message, failed.detail)
                self.assertEqual(failed.subject, "unit:MPPT:1")

    def test_total_input_count_and_per_tracker_sockets_have_distinct_scopes(self):
        root = (domain.NativeField(("pvGInverter",), "NbMPPT", "2"),
                domain.NativeField(("pvGInverter",), "NbInputs", "4"))
        ond = replace(self.ond, fields=(*self.ond.fields, *root))
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "pass" for item in results))
        for total in ("-4", "0", "2", "3", "4.1", "6"):
            bad = replace(ond, fields=(*self.ond.fields, root[0], replace(root[1], raw=total)))
            with self.subTest(total=total), self.assertRaisesRegex(ValueError, "NbInputs"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, bad))
        for declared in ("0", "1", "3"):
            port = domain.NativeField(("pvGInverter",), "NbInputsMain", declared)
            bad = replace(ond, fields=(*ond.fields, port))
            with self.subTest(declared=declared), self.assertRaisesRegex(ValueError, "NbInputs"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, bad))

    def test_decoded_eight_tracker_totals_are_checked_against_actual_strings(self):
        inverters = (domain.Inverter("unit", "Inverter", 8),)
        for total in (16, 8, 15, 2):
            root = ["Model=Inverter", "NbMPPT=8", f"NbInputs={total}", "IMaxMain=20", "IscMaxMain=25"]
            converter = ["VMppMin=200", "VMPPMax=800", "VAbsMax=1000", "IDCMax=42"]
            lines = ["PVObject_=pvGInverter", *root, "Converter=TConverter", *converter,
                     "End of TConverter", "End of pvGInverter"]
            if hasattr(self, "fixture"):
                self.fixture.parse_pvobjects_rs = Mock(return_value=[
                    ("", 1, "pvGInverter", len(lines), [], self.native_fields(root, 1)),
                    ("Converter", 7, "TConverter", 12, [], self.native_fields(converter, 7)),
                ])
            ond = decode_component("\n".join(lines).encode(), kind="OND")
            module, inverter = self.spec.equipment
            spec = replace(self.spec, equipment=(module, replace(inverter, sha256=ond.sha256)))
            with self.subTest(total=total):
                self.assertEqual((ond.operating_current_a, ond.short_circuit_current_a), (20, 25))
                if total % 8:
                    self.assertIsNone(ond.terminals_per_mppt)
                    with self.assertRaisesRegex(ValueError, "NbInputs"):
                        validate_electrical(spec, inverters, components=(self.pan, ond))
                else:
                    self.assertEqual(ond.terminals_per_mppt, total // 8)
                    results = validate_electrical(spec, inverters, components=(self.pan, ond))
                    failures = [item.detail for item in results if item.status == "hard_infeasible"]
                    self.assertEqual(failures, [] if total == 16 else ["terminal count exceeded"])

    @staticmethod
    def native_fields(lines, offset):
        return {line.split("=")[0]: [(index, line.split("=")[1])] for index, line in enumerate(lines, offset)}

    def test_secondary_only_unequal_or_invalid_native_ports_are_not_uniform(self):
        for limits in (dict(IscMaxMain=25, IscMaxSec=12), dict(IMaxSec=10),
                       dict(NbInputsMain=1.5), dict(IDCMaxMain=20, IDCMaxSec=18),
                       dict(NbInputsMain=2, NbInputsSec=1), dict(IMaxDCMain=-2)):
            fields = tuple(domain.NativeField((), key, str(value)) for key, value in limits.items())
            ond = replace(self.ond, fields=(*fields, *self.ond.fields))
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

    def test_symmetric_native_ceilings_cannot_be_increased_by_summary_values(self):
        fields = (domain.NativeField((), "NbInputsMain", "1"), domain.NativeField((), "NbInputsSec", "1"),
                  domain.NativeField(("Converter",), "IMaxMain", "18"),
                  domain.NativeField(("Converter",), "IscMaxMain", "19"))
        native = tuple(replace(field, path=("Converter",)) for field in self.ond.fields)
        ond = replace(self.ond, fields=(*fields, *native))
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        details = [item.detail for item in results if item.status == "hard_infeasible"]
        self.assertEqual(len(details), 3)
        for label in ("terminal count", "operating current", "short-circuit current"):
            self.assertTrue(any(label in detail for detail in details))

    def test_contradictory_aggregate_and_per_port_ratings_fail_closed(self):
        converter = ("pvGInverter", "Converter")
        for key, value in (("IMaxDC", "20"), ("ModeOper", "Fixed"), ("IDCMax", "42")):
            field = domain.NativeField(converter, key, value)
            ond = replace(self.ond, fields=(*self.ond.fields, field))
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        with self.assertRaisesRegex(ValueError, "short-circuit rating"):
            validate_electrical(self.spec, INVERTERS, components=(self.pan, replace(self.ond, short_circuit_current_a=19)))

    def test_undeclared_converter_total_is_not_zero_capacity(self):
        native = tuple(replace(item, raw="0") if item.key == "IDCMax" else item for item in self.ond.fields)
        ond = replace(self.ond, fields=native)
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "review" and "undeclared converter" in item.detail for item in results))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))

    def test_mixed_orientations_share_current_without_losing_plane_evidence(self):
        first, second = topology().strings
        spec = project(domain.Topology("mixed", (first, replace(second, plane_id="annex"))), (DECK, ANNEX))
        ond = replace(self.ond, operating_current_a=15)
        results = validate_electrical(spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "review" and "mixed orientations" in item.detail for item in results))
        failed, = [item for item in results if item.status == "hard_infeasible"]
        self.assertIn("operating current", failed.detail)
        self.assertTrue({"survey", "annex-survey"} <= set(failed.evidence_ids))

    def test_exact_stc_short_circuit_limit_still_requires_hot_point_review(self):
        ond = replace(self.ond, short_circuit_current_a=20)
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))
        self.assertTrue(any(item.status == "review" and "tracker current" in item.detail for item in results))

    def test_serialized_gamma_is_not_silently_overridden(self):
        field = domain.NativeField(("pvModule",), "Gamma", "1.04977")
        pan = replace(self.pan, fields=(*self.pan.fields, field))
        kernel = known_kernel()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            validate_electrical(self.spec, INVERTERS, components=(pan, self.ond))
        self.assertEqual(kernel.evaluate_single_diode_matrix_rs.call_args.args[4], 1.04977)
        bad = replace(pan, fields=(*self.pan.fields, replace(field, raw="-1")))
        with self.assertRaisesRegex(ValueError, "Gamma"):
            validate_electrical(self.spec, INVERTERS, components=(bad, self.ond))

    def test_independent_physical_inverters_and_multiple_planes(self):
        strings = topology().strings
        extra = replace(strings[0], string_id="annex", plane_id="annex", mppt=2)
        other = replace(strings[1], string_id="other", inverter_id="second")
        spec = project(domain.Topology("split", (*strings, extra, other)), (DECK, ANNEX))
        physical = (*INVERTERS, replace(INVERTERS[0], inverter_id="second"))
        results = validate_electrical(spec, physical, components=components())
        trackers = {item.subject for item in results if item.status == "pass"}
        self.assertEqual(trackers, {"unit:MPPT:1", "unit:MPPT:2", "second:MPPT:1"})
        self.assertTrue(spec.holds.prohibits("quote"))

    def test_converter_total_is_not_a_per_tracker_rating(self):
        first, second = topology().strings
        spec = project(domain.Topology("split", (first, replace(second, mppt=2))))
        fields = tuple(replace(field, raw="18") if field.key == "IDCMax" else field for field in self.ond.fields)
        ond = replace(self.ond, fields=fields, operating_current_a=10, terminals_per_mppt=1)
        results = validate_electrical(spec, INVERTERS, components=(self.pan, ond))
        self.assertEqual(sum(item.status == "pass" for item in results), 2)
        failed, = [item for item in results if item.status == "hard_infeasible"]
        self.assertEqual(failed.subject, "unit")
        self.assertIn("total operating", failed.detail)

    def test_mppt_voltage_window_and_module_ceiling(self):
        for count in (5, 22):
            results = validate_electrical(project(topology(count=count)), INVERTERS, components=components())
            failed, = [item for item in results if item.status == "hard_infeasible"]
            self.assertIn("6..21", failed.detail)
        fields = tuple(replace(item, raw="530") if item.key == "VMaxIEC" else item for item in self.pan.fields)
        results = validate_electrical(self.spec, INVERTERS, components=(replace(self.pan, fields=fields), self.ond))
        self.assertTrue(any(item.status == "hard_infeasible" and "6..11" in item.detail for item in results))

    def test_temperature_reference_is_not_a_site_design_extreme(self):
        results = validate_electrical(project(topology(count=21)), INVERTERS, components=components())
        self.assertTrue(any(item.status == "review" and "matrix voltage" in item.detail for item in results))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))

    def test_incompatible_parallel_lengths_are_not_averaged(self):
        first, second = topology().strings
        spec = project(domain.Topology("unequal", (first, replace(second, module_count=11))))
        results = validate_electrical(spec, INVERTERS, components=components())
        self.assertTrue(any(item.status == "hard_infeasible" and "parallel" in item.detail for item in results))

    def test_invalid_physical_inventory_or_unwired_plane(self):
        for inventory in ((), INVERTERS * 2, (domain.Inverter("unit", "Inverter", 3),),
                          (domain.Inverter("another", "Inverter", 2),)):
            with self.subTest(inventory=inventory), self.assertRaises(ValueError):
                validate_electrical(self.spec, inventory, components=components())
        string = replace(topology().strings[0], mppt=3)
        with self.assertRaisesRegex(ValueError, "unknown MPPT"):
            validate_electrical(project(domain.Topology("bad", (string,))), INVERTERS, components=components())
        with self.assertRaisesRegex(ValueError, "unassigned plane"):
            validate_electrical(project(topology(), (DECK, ANNEX)), INVERTERS, components=components())
        with self.assertRaisesRegex(ValueError, "capacity"):
            validate_electrical(project(topology(), (replace(DECK, module_capacity=23),)),
                                INVERTERS, components=components())

    def test_missing_tracker_limits_are_not_guessed(self):
        for key in ("mppt_count", "terminals_per_mppt", "operating_current_a", "short_circuit_current_a"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ond = replace(self.ond, **{key: None})
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

    def test_digest_identity_and_duplicate_guards(self):
        for snapshots in ((self.pan,), (self.pan, self.pan), (self.pan, replace(self.ond, model="not specified")),
                          (self.pan, replace(self.ond, sha256="d" * 64))):
            with self.subTest(count=len(snapshots)), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=snapshots)

    def test_missing_wrong_owner_duplicate_or_invalid_native_values(self):
        for key, raw in (("RSerie", "nan"), ("NCelS", "60.5"), ("TRef", "20"), ("MuISC", "5 A"),
                         ("Technol", "mtCIS"), ("PNom", "375"), ("Imp", "9.2"), ("RShunt", None)):
            fields = tuple(replace(item, raw=raw) if item.key == key else item
                           for item in self.pan.fields if item.key != key or raw is not None)
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(replace(self.pan, fields=fields), self.ond))
        original = self.ond.fields[0]
        for replacement in ((original, original), (replace(original, path=("Commercial",)),)):
            ond = replace(self.ond, fields=(*replacement, *self.ond.fields[1:]))
            with self.assertRaisesRegex(ValueError, "VMppMin"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

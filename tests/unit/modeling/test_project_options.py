"""Synthetic signed options, common evidence, and plane-local surveying."""

from dataclasses import replace
import json
import random
import unittest

from pvsyst_auto import domain
from pvsyst_auto.modeling.project import Field, field_geometry, placement, solve
from pvsyst_auto.native.session import decode_component
from tests.support.plant import INVERTER, PANEL


class ProjectOptionsTests(unittest.TestCase):
    def setUp(self):
        self.source = domain.Source("survey-notes", "C2", "7" * 64, "8" * 64)
        self.facts = []
        self.components = (decode_component(PANEL.replace(b"Mono361", b"Sable"), kind="PAN"),
                           decode_component(INVERTER.replace(b"Grid20", b"Oak-20"), kind="OND"))
        self.add("issuer", "authorization", "Signed design comparison of Jet-9 and ElmBlue", condition="approved")
        self.add("ceiling", "start_limit", 3, condition="approved")
        self.add("permit", "approved_capacity", 20, condition="approved")
        self.add("main", "site", "Basin retail")
        self.add("module", "equipment", "Sable", scope="module")
        self.add("confirm", "equipment", "Sable", scope="module")
        self.add("device", "equipment", "Oak-20", scope="inverter")
        self.layouts = {}
        self.registers = {}
        for identifier, count, azimuth in (("Jet-9", 12, -65), ("ElmBlue", 16, 180)):
            self.add(identifier, "candidate", identifier, condition="approved", option=identifier)
            self.add("count-" + identifier, "total_quantity", count, option=identifier)
            field = Field("fixed_ground", 17, azimuth, count + 0.1, 2.8, 1.2, 4, 1, 1.8, count, 1, 0.013, 0.012)
            self.layouts[identifier] = field
            self.add("plot-" + identifier, "geometry", domain.canonical_bytes(field).decode(),
                     scope="plane", subject="Bay", option=identifier)
            self.add("datum-" + identifier, "plane_origin", "[25,12]", scope="plane", subject="Bay", option=identifier)
            assignment = domain.StringAssignment("string-7", "Bay", "Sable", count, "TR", 1)
            self.registers[identifier] = domain.Topology(identifier + "-route", (assignment,))

    def add(self, identity, key, data, *, condition="declared", scope="project", subject="basin", option=None):
        column = "candidate=" + option if option else "project"
        self.facts.append(domain.CandidateFact(identity, "table #" + identity, self.source.source_id, "C2", key,
                                               str(data), data, domain.FIELD_SPECS[key].unit, column,
                                               condition, subject, scope))

    def amend(self, identity, **changes):
        self.facts = [replace(item, **changes) if item.fact_id == identity else item for item in self.facts]

    def batch(self):
        facts = list(self.facts)
        random.Random(834).shuffle(facts)
        return domain.ExtractionBatch((self.source,), tuple(facts))

    def solve(self, identifier="Jet-9", **parameters):
        settings = dict(scope="basin", purpose="design", components=self.components,
                        topology=self.registers.get(identifier, self.registers["Jet-9"]), weather_digest="5" * 64,
                        mapped_wind=False, budget=2, authority_id="issuer", candidate_id=identifier)
        return solve(self.batch(), **{**settings, **parameters})

    def test_scoped_quantities_corroboration_and_sealed_geometry_survive_reordering(self):
        first, second = self.solve(), self.solve("ElmBlue")
        self.assertEqual(first[0].ledger, second[0].ledger)
        for identifier, result in (("Jet-9", first), ("ElmBlue", second)):
            policy, model, field, owner = result
            self.assertEqual(owner, "issuer")
            self.assertEqual(policy.allowed_candidates, (identifier,))
            self.assertEqual(model.spec.intent.quantity_fact_id, "count-" + identifier)
            self.assertTrue({"module", "confirm", "count-ElmBlue", "count-Jet-9"} <= set(policy.ledger.resolved_ids))
            self.assertEqual(field, self.layouts[identifier])
            archived = domain.decode_record(domain.encode_record(model))
            self.assertEqual(field_geometry(self.batch(), model=archived), field)
            self.assertEqual(field_geometry(policy.ledger, model=archived), field)
        with self.assertRaisesRegex(ValueError, "select the compiled model"):
            field_geometry(self.batch())
        self.facts.reverse()
        self.assertEqual(self.solve(), first)
        self.amend("plot-Jet-9", raw="altered geometry token")
        with self.assertRaisesRegex(ValueError, "stale geometry citation"):
            field_geometry(self.batch(), model=first[1])

    def test_objectives_never_fall_back_to_energy_and_keep_loss_requirements(self):
        self.add("aim", "objective", "E_Grid", condition="approved")
        for objective, extra in (("E_Grid", ()), ("year1_revenue", ("settlement",)),
                                 ("incremental_npv", ("settlement", "incremental_npv"))):
            self.amend("aim", raw=objective, normalized=objective)
            policy, model, _, _ = self.solve(loss_channel="IL_Pmax")
            self.assertEqual(policy.required_evidence, ("native_readback", "IL_Pmax", *extra))
            self.assertEqual(policy.holds.prohibits("compare"), bool(extra))
            self.assertFalse(model.holds.prohibits("launch"))

    def test_candidate_identity_inclusive_budget_and_action_are_not_interchangeable(self):
        for identifier in (None, "jet-9", "ElmBlue ", "Other"):
            with self.subTest(identifier=identifier), self.assertRaisesRegex(ValueError, "authorized candidate"):
                self.solve(identifier)
        with self.assertRaisesRegex(ValueError, "start limit"):
            self.solve(budget=4)
        self.assertEqual(self.solve(budget=3)[0].budget, 3)
        with self.assertRaisesRegex(ValueError, "owner authorization"):
            self.solve(authority_id="permit")
        self.amend("issuer", raw="Signed reconstruction only")
        with self.assertRaisesRegex(ValueError, "does not cover design"):
            self.solve()
        self.amend("issuer", raw="Signed options; do not launch")
        with self.assertRaisesRegex(ValueError, "prohibited owner action"):
            self.solve()

    def test_common_and_installed_totals_cannot_be_overridden_by_option_labels(self):
        self.add("common", "total_quantity", 12)
        with self.assertRaisesRegex(ValueError, "total_quantity"):
            self.solve()
        self.facts.pop()
        self.amend("count-ElmBlue", condition="installed")
        with self.assertRaisesRegex(ValueError, "installed_contradiction"):
            self.solve()
        self.amend("count-ElmBlue", condition="declared", model_column="candidate=unsupported")
        with self.assertRaisesRegex(ValueError, "total_quantity"):
            self.solve()

    def test_azimuth_boundary_and_rotated_local_coordinates(self):
        _, model, field, _ = self.solve("ElmBlue")
        point, = placement(model, field)
        self.assertAlmostEqual(point[0], 25)
        self.assertGreater(point[1], 12)
        for azimuth in (-180, -181, 180.001):
            with self.assertRaisesRegex(ValueError, "orientation"):
                replace(field, azimuth_deg=azimuth)
        with self.assertRaisesRegex(ValueError, "survey changed"):
            placement(model, replace(field, azimuth_deg=0))
        for data in ([True, 2], [1], [1, "20"], {"east": 3}, [float("inf"), 2]):
            self.amend("datum-ElmBlue", normalized=json.dumps(data))
            with self.assertRaises(ValueError):
                self.solve("ElmBlue")

    def test_corrupt_competing_and_infeasible_physical_evidence_is_not_ignored(self):
        self.add("conflicting", "equipment", "Spruce", scope="module")
        with self.assertRaisesRegex(ValueError, "ambiguous source field: equipment"):
            self.solve()
        self.facts.pop()
        with self.assertRaisesRegex(ValueError, "module inventory mismatch"):
            self.solve(topology=self.registers["ElmBlue"])
        panel, = self.registers["Jet-9"].strings
        for tracker in (2, 4):
            topology = domain.Topology("spare", (replace(panel, mppt=tracker),))
            with self.assertRaisesRegex(ValueError, "sparse physical MPPTs"):
                self.solve(topology=topology)
        self.amend("count-Jet-9", normalized=3)
        short = domain.Topology("short", (replace(panel, module_count=3),))
        with self.assertRaisesRegex(ValueError, "hard_infeasible.*voltage"):
            self.solve(topology=short)
        self.amend("count-Jet-9", normalized=12)
        field = replace(self.layouts["Jet-9"], width_m=8.2)
        self.amend("plot-Jet-9", normalized=domain.canonical_bytes(field).decode())
        with self.assertRaisesRegex(ValueError, "partial ground table"):
            self.solve()

    def test_grid_authority_requires_a_permit_without_inventing_ac_approval(self):
        self.facts = [item for item in self.facts if item.field != "approved_capacity"]
        with self.assertRaisesRegex(ValueError, r"grid_authority: missing grid permit \(approved_capacity or export_limit\)"):
            self.solve()
        self.add("meter", "export_limit", 8.5, condition="approved")
        policy, model, _, _ = self.solve()
        self.assertEqual(model.spec.intent.export_fact_id, "meter")
        self.assertEqual(model.spec.intent.export_limit_kw, 8.5)
        self.assertFalse(any(item.field == "approved_capacity" for item in policy.ledger.facts))

    def test_named_study_authorization_accepts_action_synonyms_but_not_prohibitions(self):
        for action in ("study", "options", "alternatives", "evaluation", "comparison", "evaluate"):
            text = f"Authorized {action} for Jet-9 and ElmBlue"
            self.amend("issuer", raw=text, normalized=text)
            with self.subTest(action=action):
                self.assertEqual(self.solve()[3], "issuer")
        for text in ("Unsigned study", "Draft evaluation", "Comparison denied", "Study prohibited",
                     "No evaluation", "Authorized study; do not launch", "Reconstruction only", "Revision only"):
            self.amend("issuer", raw=text)
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "authorization|prohibited"):
                self.solve()

    def test_study_only_holds_follow_both_named_options_in_the_common_ledger(self):
        for identifier, layout in self.layouts.items():
            roof = replace(layout, family="ci_roof", pitch_m=0)
            self.amend("plot-" + identifier, normalized=domain.canonical_bytes(roof).decode())
        self.add("beam", "roof_section", "Truss B19", scope="plane", subject="Bay", option="Jet-9")
        self.add("study", "study_only_authority", "Issued for sensitivity only", condition="study_only",
                 scope="plane", subject="Bay", option="ElmBlue")
        first, second = self.solve(), self.solve("ElmBlue")
        self.assertEqual(first[0].ledger, second[0].ledger)
        for policy, model, field, owner in (first, second):
            self.assertEqual(policy.holds, model.holds)
            self.assertFalse(policy.holds.prohibits("launch"))
            for use in ("recommend", "construct", "quote"):
                self.assertTrue(policy.holds.prohibits(use))
            hold, = [item for item in policy.holds.holds if item.code == "sensitivity_only"]
            self.assertEqual(set(hold.evidence_ids), {"study", "plot-ElmBlue"})
        self.facts.pop()
        with self.assertRaisesRegex(ValueError, "roof_authority_missing.*Bay"):
            self.solve("ElmBlue")

    def test_disconnected_and_parallel_incompatible_strings_are_not_proposed(self):
        self.add("isolator", "string_state", "disconnected", scope="string", subject="string-7")
        with self.assertRaisesRegex(ValueError, "disconnected"):
            self.solve()
        self.facts.pop()
        original, = self.registers["Jet-9"].strings
        mixed = domain.Topology("mixed", (replace(original, module_count=5),
                                          replace(original, string_id="spur", module_count=7)))
        with self.assertRaisesRegex(ValueError, "independent MPPTs"):
            self.solve(topology=mixed)

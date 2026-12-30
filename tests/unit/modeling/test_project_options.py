"""Synthetic signed options, common evidence, and plane-local surveying."""

from dataclasses import replace
from hashlib import sha256
import json
import random
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pvsyst_auto import decision, domain
from pvsyst_auto.intake.circuits import Circuit, Conductor
from pvsyst_auto.intake.packet import Document, Inspection, Station
from pvsyst_auto.modeling.project import (
    Field, evidence_holds, field_geometry, placement, signed_topology, solve, validate_conductor_register,
)
from pvsyst_auto.service import StudyService, document_review
from pvsyst_auto.verify import document_holds, grid_energy
from tests.support.electrical import SurveyCase, known_kernel
from tests.support.plant import inverter_sample, panel_sample


class ProjectOptionsTests(SurveyCase):
    intervals = (b"timestamp;E_Grid;EOutInv;EArray;IL_Imax;IL_Pmax;GlobInc\n"
                 b";kWh;kWh;kWh;kWh;kWh;W/m2\n1970-01-01T00:00Z;6;6;6;0;0;6\n")

    def setUp(self):
        super().setUp()
        self.source = domain.Source("survey-notes", "C2", "7" * 64, "8" * 64)
        self.facts = []
        self.components = panel_sample("Sable").snapshot, inverter_sample("Oak-20").snapshot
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

    def temperatures(self, *, coefficient="-135", limit="770", low=0, high=70):
        if low is not None:
            self.add("winter", "cell_min_temperature", low, scope="module")
        if high is not None:
            self.add("summer", "cell_max_temperature", high, scope="module")
        panel, inverter = self.components
        slope = domain.NativeField(("pvModule",), "muVocSpec", coefficient)
        limits = tuple(replace(item, raw=limit) if item.key in ("VAbsMax", "VMPPMax") else item
                       for item in inverter.fields)
        self.components = replace(panel, fields=panel.fields + (slope,)), replace(inverter, fields=limits)

    def test_site_and_module_design_temperature_bounds_are_independent_of_reference_matrix(self):
        self.temperatures()
        for column in ("project", "survey", "Sable"):
            with self.subTest(column=column):
                self.amend("winter", model_column=column)
                self.amend("summer", model_column=column)
                self.assertTrue(self.solve(comparison=True)[1].feasible)
                model = self.solve("ElmBlue", comparison=True)[1]
                self.assertFalse(model.feasible)
                failed, = [item for item in model.findings if item.status == "hard_infeasible"]
                self.assertTrue({"winter", "summer", "issuer", "device"} <= set(failed.evidence_ids))
                self.assertIn("muVocSpec -135.0 mV/degC", failed.detail)
                self.assertIn("16 x (45.0 + (-0.135) x (0 - 25)) = 774 V > VAbsMax 770 V", failed.detail)
                self.assertTrue(model.holds.prohibits("launch"))
        self.add("other-cold", "cell_min_temperature", -4, scope="module")
        with self.assertRaisesRegex(ValueError, "conflicting certificate"):
            self.solve(comparison=True)

    def test_inclusive_linear_ceiling_and_independent_single_diode_violation(self):
        self.temperatures(limit="774")
        self.assertTrue(self.solve("ElmBlue", comparison=True)[1].feasible)
        panel, inverter = self.components
        fields = tuple(replace(item, raw="755") if item.key in ("VAbsMax", "VMPPMax") else item
                       for item in inverter.fields)
        self.components = replace(panel, fields=panel.fields[:-1]), replace(inverter, fields=fields)
        excluded = self.solve("ElmBlue", comparison=True)[1]
        self.assertTrue(any("single-diode" in item.detail and "VAbsMax 755 V" in item.detail for item in excluded.findings))
        self.amend("summer", raw="-1", normalized=-1)
        with self.assertRaisesRegex(ValueError, "cell temperatures"):
            self.solve("ElmBlue", comparison=True)

    def test_cold_only_project_temperature_proves_both_overvoltage_bounds(self):
        self.temperatures(low=-15, high=None)
        kernel = known_kernel()
        matrix = kernel.evaluate_single_diode_matrix_rs
        matrix.return_value.append((42.5 * 9.4, 42.5, 9.4, 49.25, 9.8))
        with patch.dict("sys.modules", {"pvsyst_auto.native.kernel": kernel}):
            model = self.solve("ElmBlue", comparison=True)[1]
        self.assertEqual(matrix.call_args.args[8][-1], (1000, -15))
        self.assertFalse(model.feasible)
        self.assertTrue(model.holds.prohibits("launch"))
        failures = [item for item in model.findings if item.status == "hard_infeasible"]
        self.assertEqual(len(failures), 2)
        for finding in failures:
            self.assertIn("winter", finding.evidence_ids)
            self.assertIn("-15 degC", finding.detail)
            self.assertIn("VAbsMax 770 V", finding.detail)
        self.assertTrue(any("single-diode" in item.detail and "16 x 49.25 = 788.0 V" in item.detail for item in failures))
        self.assertTrue(any("muVocSpec" in item.detail and "= 806.4 V" in item.detail for item in failures))
        self.assertIn("Sable maximum", model.findings[-1].detail)
        self.assertIn("winter", model.findings[-1].evidence_ids)

    def test_hot_only_module_temperature_checks_mppt_without_inventing_a_minimum(self):
        self.temperatures(low=None, high=70)
        self.amend("summer", model_column="Sable")
        self.add("lower-bound", "mppt_min_voltage", 410, scope="inverter")
        self.amend("lower-bound", model_column="Oak-20")
        model = self.solve(comparison=True)[1]
        failure, = [item for item in model.findings if item.status == "hard_infeasible"]
        self.assertIn("70 degC", failure.detail)
        self.assertIn("MPPT range 410..770 V", failure.detail)
        self.assertTrue({"summer", "lower-bound"} <= set(failure.evidence_ids))
        self.assertIn("Sable minimum", model.findings[-1].detail)

    def test_equal_temperature_bounds_are_evaluated_once_with_both_citations(self):
        self.temperatures(low=0, high=0)
        model = self.solve("ElmBlue", comparison=True)[1]
        failure, = [item for item in model.findings if item.status == "hard_infeasible"]
        self.assertTrue({"winter", "summer"} <= set(failure.evidence_ids))
        self.assertNotIn("missing design cell temperature", model.findings[-1].detail)

    def test_missing_kernel_point_is_not_evidence_of_infeasibility(self):
        self.temperatures(low=-18, high=None)
        with patch.dict("sys.modules", {"pvsyst_auto.native.kernel": known_kernel()}):
            with self.assertRaisesRegex(ValueError, r"incomplete single-diode matrix.*-18"):
                self.solve("ElmBlue", comparison=True)

    def test_group_and_range_changes_preserve_every_other_terminal(self):
        runs = tuple(domain.StringAssignment(name, plane, "Sable", 12, "Hearth", 1)
                     for name, plane in (("R07", "Ridge"), ("R08", "Ridge"), ("C11", "Canal")))
        basis = domain.Topology("yard", runs)
        current = {run.string_id: ("Hearth", "1", "pin" + str(index)) for index, run in enumerate(runs)}

        def route(text, proposed=None, endpoints=None):
            directive = "Signed design comparison. Jet-9: " + text + "; ElmBlue: retain existing connections."
            self.amend("issuer", raw=directive, normalized=directive)
            return signed_topology(self.batch(), proposed or basis, endpoints or current, "issuer", "Jet-9", None,
                                   specific=bool(proposed), reference=(basis, current) if proposed else None)

        moved = route("add a second inverter unit Tide and transfer plane Ridge to inverter Tide")
        self.assertEqual({run.string_id for run in moved.strings if run.inverter_id == "Tide"}, {"R07", "R08"})
        self.assertEqual(route("disconnect circuits R07 through R08").strings, (runs[-1],))
        self.assertEqual(route("isolate group Ridge").strings, (runs[-1],))
        with self.assertRaisesRegex(ValueError, "range"):
            route("disconnect circuits R07 through R09")
        proposed = {**current, "R07": ("Tide", "1", "East"), "R08": ("Tide", "1", "West")}
        instruction = "add a second inverter and transfer group Ridge per proposed register"
        self.assertEqual(route(instruction, moved, proposed).strings, moved.strings)
        self.assertEqual(route("add a second inverter per proposed register", moved, proposed).strings, moved.strings)
        with self.assertRaisesRegex(ValueError, "untouched endpoints"):
            route(instruction, moved, {**proposed, "C11": ("Hearth", "1", "Other")})

    def test_authorized_inactive_plane_is_not_a_phantom_unwired_array(self):
        instruction = "Design comparison. Jet-9: disconnect plane Terrace. ElmBlue: retain all connections."
        self.amend("issuer", raw=instruction, normalized=instruction)
        self.add("terrace", "geometry", domain.canonical_bytes(self.layouts["Jet-9"]).decode(),
                 scope="plane", subject="Terrace")
        policy, model, _, _ = self.solve(comparison=True)
        self.assertEqual([plane.plane_id for plane in model.spec.planes], ["Bay"])
        self.assertIn("capacity", {change.key for change in policy.changes})
        with self.assertRaisesRegex(ValueError, "survey and register plane mismatch"):
            self.solve("ElmBlue", comparison=True)

    def test_tracker_terminal_and_total_current_limits_exclude_only_the_overloaded_option(self):
        self.amend("count-ElmBlue", normalized=24)
        first, = self.registers["Jet-9"].strings
        self.registers["ElmBlue"] = domain.Topology("double", (first, replace(first, string_id="other")))
        panel, inverter = self.components
        for field, limit, reason in (("NbInputs", "1", "2 strings"), ("IDCMax", "14", "total operating current"),
                                     ("IMaxMain", "12", "operating current"), ("IscMaxMain", "19.5", "short-circuit")):
            with self.subTest(field=field):
                fields = tuple(replace(item, raw=limit) if item.key == field else item for item in inverter.fields)
                if field.endswith("Main"):
                    fields += (domain.NativeField(("pvGInverter",), field, limit),)
                device = replace(inverter, fields=fields, operating_current_a=19.4 if field == "IscMaxMain" else 40,
                                 terminals_per_mppt=1 if field == "NbInputs" else 3)
                self.components = panel, device
                self.assertTrue(self.solve(comparison=True)[1].feasible)
                model = self.solve("ElmBlue", comparison=True)[1]
                self.assertFalse(model.feasible)
                self.assertTrue(any(item.status == "hard_infeasible" and reason in item.detail and limit in item.detail
                                    for item in model.findings))

    def test_fixed_route_copper_energy_only_comparison_scales_loss_without_repricing(self):
        text = ("Signed conductor-only design comparison on fixed routes with unchanged endpoints. "
                "Jet-9 uses 6 mm² copper and ElmBlue uses 15 mm2 copper. No retrofit quote.")
        self.amend("issuer", raw=text, normalized=text)
        self.add("reference", "reference_candidate", "Jet-9", condition="approved")
        self.add("energy", "objective", "E_Grid", condition="approved")
        self.facts = [item for item in self.facts if item.field not in ("geometry", "total_quantity", "plane_origin")]
        self.add("quantity", "total_quantity", 12)
        self.add("shared", "geometry", domain.canonical_bytes(self.layouts["Jet-9"]).decode(), scope="plane", subject="Bay")
        self.registers["ElmBlue"] = self.registers["Jet-9"]
        first = self.solve()[1]
        policy, second, field, _ = self.solve("ElmBlue")
        self.assertEqual({change.key for change in policy.changes}, {"wiring", "losses"})
        self.assertEqual(first.spec.wiring, second.spec.wiring)
        self.assertAlmostEqual(second.losses[0].fraction, first.losses[0].fraction * 6 / 15)
        self.assertEqual(field, field_geometry(self.batch(), model=second))
        run, = first.spec.wiring.topology.strings
        cable = Conductor("Cu", 54, 6, "Spur")
        original = Circuit(run, "T2", "declared", None, conductor=cable)
        proposed = replace(original, conductor=replace(cable, area_mm2=15))
        validate_conductor_register(self.batch(), "issuer", "ElmBlue", (proposed,), (original,))
        for invalid in (replace(proposed, terminal="T4"), replace(proposed, conductor=replace(cable, length_m=59)), original):
            with self.assertRaisesRegex(ValueError, "endpoint|route lengths|cross-section"):
                validate_conductor_register(self.batch(), "issuer", "ElmBlue", (invalid,), (original,))
        self.assertFalse(policy.holds.prohibits("compare"))
        self.assertFalse(any(hold.code == "commercial_gap" and "recommend" in hold.prohibited_uses
                             for hold in policy.holds.holds))
        metal_change = text.replace("15 mm2 copper", "15 mm2 aluminium")
        self.amend("issuer", raw=metal_change, normalized=metal_change)
        with self.assertRaisesRegex(ValueError, "unchanged conductor material"):
            self.solve("ElmBlue")

    def test_delta_only_quote_checks_each_replacement_term_not_retained_vendor_metadata(self):
        self.add("investment", "objective", "incremental_npv", condition="approved")
        self.add("reference", "reference_candidate", "Jet-9", condition="approved")
        for column, field in enumerate(("incremental_cost", "incremental_opex"), start=2):
            self.add("zero-" + field, field, 0, scope="commercial", option="Jet-9")
            self.amend("zero-" + field, locator=f"line:3:column:{column}")
        terms = {"incremental_cost": 1230, "incremental_opex": -48, "currency": "CHF", "offer_status": "firm",
                 "issue_date": "2031-02-07", "valid_until": "2031-06-30"}
        for field, value in terms.items():
            self.add("offer-" + field, field, value, scope="commercial", option="ElmBlue")
        issues = tuple(f"commercial: missing_value at line:3:column:{column} | line:1:column:{column}={label} [survey-notes]"
                       for column, label in enumerate(("Issue date", "Valid until", "Offer status", "Quote ID"), start=4))
        complete = replace(self.batch(), diagnostics=issues)
        self.assertEqual(evidence_holds(complete, "basin").holds, ())
        labels = {"incremental_cost": "upfront cost", "incremental_opex": "annual operating cost", "offer_status": "firm status"}
        for field in terms:
            with self.subTest(absent=field):
                facts = tuple(item for item in complete.facts if item.fact_id != "offer-" + field)
                gap, = evidence_holds(replace(complete, facts=facts), "basin").holds
                self.assertEqual((gap.code, gap.subject), ("commercial_gap", "ElmBlue"))
                self.assertIn(labels.get(field, field), gap.remedy)
                self.assertIn("compare", gap.prohibited_uses)
        self.amend("offer-incremental_cost", raw="0", normalized=0)
        self.amend("offer-incremental_opex", raw="0", normalized=0)
        self.amend("offer-offer_status", raw="indicative", normalized="indicative")
        gap, = evidence_holds(self.batch(), "basin").holds
        self.assertEqual(gap.subject, "ElmBlue")
        self.assertIn("firm status", gap.remedy)

    def test_zero_start_preserves_all_controller_readings_and_only_missing_replacement_quote(self):
        self.add("investment", "objective", "incremental_npv", condition="approved")
        self.add("reference", "reference_candidate", "Jet-9", condition="approved")
        for field in ("incremental_cost", "incremental_opex"):
            self.add("zero-" + field, field, 0, scope="commercial", option="Jet-9")
        self.add("utility", "export_limit", 17, condition="approved")
        self.add("plant-a", "controller_limit", 19, condition="installed")
        self.add("plant-b", "controller_limit", 19, condition="installed")
        controller = domain.Source("commissioning-log", "C2", "2" * 64, "8" * 64)
        for key in ("plant-a", "plant-b"):
            self.amend(key, source_id=controller.source_id)
        issues = ("commercial: missing_value candidate=Jet-9 at line:3:column:4 | line:1:column:4=Issue date [survey-notes]",
                  "commercial: missing_value candidate=ElmBlue at line:4:column:6 | line:1:column:6=Offer status [survey-notes]")
        for budget, maximum in ((0, 3), (2, 0)):
            self.amend("ceiling", normalized=maximum)
            batch = domain.ExtractionBatch((self.source, controller), tuple(self.facts), issues)
            packet = Inspection("basin", (), batch)
            review = document_review(packet, "issuer", budget)
            self.assertIsInstance(review, domain.Withheld)
            grid, = [hold for hold in document_holds(packet).holds if hold.code == "grid_authority"]
            self.assertEqual(set(grid.evidence_ids), {"utility", "plant-a", "plant-b"})
            gap, = [hold for hold in document_holds(packet).holds if hold.code == "commercial_gap"]
            self.assertEqual(gap.subject, "ElmBlue")
            self.assertIn("ElmBlue", gap.evidence_ids)
            reasons = " ".join(review.required_evidence)
            for token in ("survey-notes", "commissioning-log", "17", "19", "grid_authority", "commercial_gap",
                          "ElmBlue", "firm status", "line:4:column:6"):
                self.assertIn(token, reasons)
            self.assertNotIn("Jet-9", reasons)
            fixed = tuple(replace(item, raw="19", normalized=19) if item.fact_id == "utility" else item for item in batch.facts)
            corrected = replace(packet, batch=replace(batch, facts=fixed))
            self.assertEqual(document_holds(corrected).holds, (gap,))
            remaining = document_review(corrected, "issuer", budget)
            self.assertEqual(remaining.required_evidence, ("document_only", "commercial_gap: " + gap.remedy))
        self.amend("zero-incremental_opex", normalized=1)
        changed = replace(batch, facts=tuple(self.facts))
        self.assertEqual({hold.subject for hold in evidence_holds(changed, "basin").holds}, set(self.layouts))

    def compile_sample(self, model, field, origins, station, weather, met, sit, panel, inverter, *, parent_variant):
        output = domain.OutputContract(model.spec.intent.weather_sha256, model.required_observations,
                                       "gregorian", 0, 3600, 1, False)
        sfi = "VarIdentWr=" + ",".join(output.sfi_variables) + ","
        files = {"PRJ": b"study", "variant": model.model_id.encode(), "SIT": sit, "MET": met,
                 "scene": b"tables", "SFI": sfi.encode(), "PAN": panel, "OND": inverter}
        deps = tuple(domain.Dependency(role, role, sha256(data).hexdigest(), True) for role, data in files.items())
        return SimpleNamespace(dependencies=deps, inputs=files, output=output, materialization_sha256="b" * 64)

    def receipt(self, execution, *, request_id, original_request_sha256, effective_request_sha256):
        model, output = execution.model, execution.output
        variant = next(item for item in execution.dependencies if item.role == "variant")
        saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, variant.sha256)
        totals = tuple(domain.LossObservation(channel, 0, 6) for channel in output.loss_channels)
        series = tuple(domain.IntervalSeries(key, "W/m2" if key == "GlobInc" else "kWh", (0,),
                                             (0 if key in output.loss_channels else 6,)) for key in output.required_variables)
        readback = domain.IntervalReadback(output.source_sha256, output.sfi_variables, output.calendar, series, totals)
        result = sha256(self.intervals).hexdigest()
        proof = {"dependencies": domain.fingerprint("native-inventory", execution.dependencies),
                 "intervals": domain.fingerprint("native-intervals", result, readback), "saved_model": variant.sha256}
        findings = tuple(domain.VerificationFinding(check, digest, "verified") for check, digest in proof.items())
        return domain.NativeReceipt(execution, original_request_sha256, effective_request_sha256,
                                    (domain.Attempt(request_id, "success", "d" * 64),), result, saved, readback,
                                    findings, model.holds)

    def synthetic_service(self):
        samples = (panel_sample("Sable"), inverter_sample("Oak-20"))
        documents = (Document("survey-notes", "text", "C2", b"independent survey"),
                     Document("module.PAN", "PAN", "C2", samples[0].data),
                     Document("device.OND", "OND", "C2", samples[1].data))
        sources = tuple(item.source("basin") for item in documents)
        packet = Inspection("basin", documents, domain.ExtractionBatch(sources, tuple(self.facts)))
        station = Station("Basin retail", 41, 7, 300, "IT", 0)
        weather = domain.WeatherSeries("a" * 64, (0,), 3600, (500,), (18,))
        components = {item.kind: item for item in self.components}
        provider = Mock(runtime=domain.Runtime("a" * 64, 1))
        provider.convert.return_value = b"hour", b"TimeZone=0"
        provider.compile.side_effect = self.compile_sample
        provider.results.return_value = self.intervals
        session = Mock()
        session.run.side_effect = self.receipt
        service = StudyService(provider, Mock(return_value=session))

        def inspect(scope, docs):
            self.assertEqual((scope, docs), (packet.scope, documents))
            return packet

        for target, replacement in (("pvsyst_auto.service.decode_component", lambda data, kind: components[kind]),
                                    ("pvsyst_auto.verify.decode_component", lambda data, kind: components[kind]),
                                    ("pvsyst_auto.verify.inspect_documents", inspect),
                                    ("pvsyst_auto.intake.packet.Inspection.weather", lambda packet: weather),
                                    ("pvsyst_auto.intake.packet.Inspection.site", lambda packet: station),
                                    ("pvsyst_auto.intake.packet.Inspection.register",
                                     lambda packet, installed, candidate_id: (self.registers[candidate_id], ()))):
            replacement_patch = patch(target, replacement)
            replacement_patch.start()
            self.addCleanup(replacement_patch.stop)
        return service, packet, session

    def test_service_excludes_only_the_proven_option_and_reconstructs_it_without_dispatch(self):
        self.temperatures()
        self.add("energy", "objective", "E_Grid", condition="approved")
        service, packet, session = self.synthetic_service()
        plan = service.plan_evidence(packet, authority_id="issuer", purpose="design", budget=2, comparison=True)
        excluded, feasible = plan.candidates
        self.assertEqual(excluded.candidate_id, "ElmBlue")
        self.assertIsInstance(excluded.plan, domain.ModelPlan)
        self.assertFalse(excluded.model.feasible)
        self.assertEqual(decision.next_candidates(plan, (), scores=()), ("Jet-9",))
        session.run.assert_not_called()
        self.assertEqual(service.provider.compile.call_count, 1)
        result = service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertEqual([item.candidate_id for item in result.receipts], [feasible.candidate_id])
        self.assertTrue(service.verify_study(service.export_study(result), replay=False)["verified"])
        session.run.assert_called_once()

    def test_project_and_plane_study_permits_keep_verified_numbers_through_zip(self):
        required = {"sensitivity_only", "recommendation_restricted", "construction_restricted", "quotation_restricted"}
        self.add("energy", "objective", "E_Grid", condition="approved")
        for name, layout in self.layouts.items():
            roof = replace(layout, family="ci_roof", pitch_m=0)
            self.amend("plot-" + name, normalized=domain.canonical_bytes(roof).decode())
        self.add("study", "study_only_authority", "Authorized for analysis only", condition="study_only",
                 scope="plane", subject="Bay")
        for subject in ("Bay", "basin"):
            with self.subTest(subject=subject):
                self.amend("study", applicability=subject)
                if subject == "basin":
                    self.add("section", "roof_section", "Beam schedule Q7", scope="plane", subject="Bay")
                service, packet, session = self.synthetic_service()
                plan = service.plan_evidence(packet, authority_id="issuer", purpose="design", budget=2, comparison=True)
                result = service.execute_plan(plan, plan_sha256=plan.plan_sha256)
                self.assertEqual(session.run.call_count, 2)
                receipts = service.get_results(result)
                self.assertEqual([grid_energy(receipt) for receipt in receipts], [6, 6])
                for record in (plan.policy, result, *receipts):
                    self.assertTrue(required <= {hold.code for hold in record.holds.holds})
                    self.assertFalse(record.holds.prohibits("launch"))
                    self.assertFalse(record.holds.prohibits("compare"))
                self.assertIsNone(getattr(result.outcome, "selected_id", None))
                self.assertIsInstance(result.outcome, domain.Withheld)
                self.assertNotIn("comparison_terms", " ".join(result.outcome.required_evidence))
                archive = service.export_study(result)
                verified = service.verify_study(archive, replay=False)
                self.assertTrue(verified["verified"])
                self.assertIsNone(verified["selected_id"])
                self.assertTrue(required <= set(verified["holds"]))

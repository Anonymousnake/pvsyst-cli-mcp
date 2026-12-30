"""Synthetic signed options, common evidence, and plane-local surveying."""

from dataclasses import replace
from hashlib import sha256
import json
import math
import random
from typing import NamedTuple
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.modeling import refresh_plan_with_review
from pvsyst_auto.modeling.project import (
    Field, approval, evidence_holds, field_geometry, placement, signed_topology, solve, validate_conductor_register,
)
from tests.support.electrical import SurveyCase, known_kernel


class Cable(NamedTuple):
    metal: str
    length_m: float
    area_mm2: float


class Member(NamedTuple):
    endpoint: tuple[str, str, str, str]
    conductor: Cable


class ProjectOptionsTests(SurveyCase):
    intervals = (b"timestamp;E_Grid;EOutInv;EArray;IL_Imax;IL_Pmax;GlobInc\n"
                 b";kWh;kWh;kWh;kWh;kWh;W/m2\n1970-01-01T00:00Z;6;6;6;0;0;6\n")

    def setUp(self):
        super().setUp()
        self.source = domain.Source("survey-notes", "C2", "7" * 64, "8" * 64)
        self.facts = []
        self.components = self.snapshots()
        self.add("issuer", "authorization", "order", condition="approved")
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

    def snapshots(self):
        def values(path, **ratings):
            return tuple(domain.NativeField(path, key, str(value)) for key, value in ratings.items())

        module = values(("pvModule",), Technol="mtSiMono", NCelS=60, LargApp=1, LongApp=1.8, GRef=1000, TRef=25,
                        PNom=361, VMaxIEC=1500, ISC=10, Voc=45, Imp=9.5, Vmp=38, MuISC=5, RShunt=500,
                        Rp_0=2000, Rp_Exp=5.5, RSerie=0.2, Gamma=1.04977, muGamma=-0.0004)
        converter = values(("pvGInverter", "Converter"), PMaxOUT=20, VMppMin=200, VMPPMax=950,
                           VAbsMax=1100, ModeOper="MPPT", IDCMax=40)
        root = values(("pvGInverter",), NbInputs=3, NbMPPT=1, IscMax=48)
        return (domain.NativeComponentSnapshot("PAN", "a" * 64, module, "Sable",
                                              operating_current_a=9.5, short_circuit_current_a=10),
                domain.NativeComponentSnapshot("OND", "b" * 64, converter + root, "Oak-20", 1, 3, 40, 48))

    def add(self, identity, key, data, *, condition="declared", scope="project", subject="basin", option=None):
        column = "candidate=" + option if option else "project"
        self.facts.append(domain.CandidateFact(identity, "table #" + identity, self.source.source_id, self.source.revision, key,
                                               str(data), data, domain.FIELD_SPECS[key].unit, column,
                                               condition, subject, scope))

    def amend(self, identity, **changes):
        self.facts = [replace(item, **changes) if item.fact_id == identity else item for item in self.facts]

    def batch(self):
        facts = list(self.facts)
        random.Random(834).shuffle(facts)
        return domain.ExtractionBatch((self.source,), tuple(facts))

    def ledger(self, *ops, purpose="design", candidate="Jet-9", locked=(), restriction=None,
               base=("survey", "survey-notes"), tariffs=()):
        src = self.source
        block = domain.SourceBlock(1, src.source_id, src.revision, "0" * 64, "row:1", 0, 12, "c" * 64)
        anchors = (domain.Anchor(1, src.source_id, 0, 12, block.content_sha256, True),)
        instrument = domain.Instrument("order", "basin", "owner", "client", src.revision, "issued", True, anchors)
        grants = tuple(domain.GrantClaim("grant-" + name, "order", "basin", purpose, "grant",
                                         ("launch", "compare", "recommend", "construct"), anchors,
                                         start_limit=2, candidates=(name,)) for name in self.layouts)
        deltas, restrictions = (), ()
        if ops:
            deltas = (domain.OptionDeltaSpec("change", candidate, "grant-" + candidate, *base, ops, locked, anchors),)
        if restriction:
            restrictions = (domain.RestrictionClaim("retain", "order", "basin", "project", "preserve",
                                                     (), anchors, candidate, restriction),)
        owners = tuple(f.fact_id for f in self.facts if f.field in ("authorization", "study_only_authority"))
        doc = domain.SourceDocument(src.source_id, "Survey", "text", src.revision, src.sha256, "text/plain")
        disposition = domain.BlockDisposition(1, "claimed", 0, 12, owners)
        return domain.EvidenceLedger((src,), tuple(self.facts), purpose, "basin", owners,
                                     tuple(f.fact_id for f in self.facts), (), (), (), (), (), domain.HoldSet(()),
                                     assurance_level="operator_interpreted", documents=(doc,), blocks=(block,),
                                     instruments=(instrument,), grants=grants, restrictions=restrictions,
                                     deltas=deltas, tariffs=tariffs, dispositions=(disposition,))

    def reviewed(self, ledger, method="engineer"):
        review = domain.ReviewAttestation("review", ledger.bundle_id, ledger.claim_set_sha256,
                                          ledger.disposition_sha256, ("recommend", "construct"),
                                          "reviewer", method, "agree", True, "signed-proof")
        return replace(ledger, reviews=(review,), assurance_level="independently_reviewed")

    def execution(self, model):
        spec = model.spec
        hashes = {"MET": spec.intent.weather_sha256, "PAN": spec.equipment[0].sha256, "OND": spec.equipment[1].sha256}
        deps = tuple(domain.Dependency(role, role, hashes.get(role, "4" * 64), True)
                     for role in ("PRJ", "variant", "SIT", "MET", "scene", "SFI", "PAN", "OND"))
        output = domain.OutputContract(hashes["MET"], model.required_observations, "gregorian", 0, 3600, 1, False)
        return domain.NativeExecutionPlan(model, deps, "3" * 64, domain.Runtime("2" * 64, 1), output)

    def solve(self, identifier="Jet-9", *, source=None, **parameters):
        settings = dict(scope="basin", purpose="design", components=self.components,
                        topology=self.registers.get(identifier, self.registers["Jet-9"]), weather_digest="5" * 64,
                        mapped_wind=False, budget=2, authority_id="issuer", candidate_id=identifier)
        return solve(source or self.batch(), **{**settings, **parameters})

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
        with self.assertRaisesRegex(ValueError, "start limit"):
            self.solve(source=self.ledger(), budget=3)
        self.assertEqual(self.solve(source=self.ledger())[0].budget, 2)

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

    def test_typed_grant_requires_active_signed_matching_instrument_and_candidate(self):
        source = self.ledger()
        grant = source.grants[0]
        owner, = source.instruments
        denied = replace(grant, claim_id="withdrawn", disposition="deny", supersedes=grant.claim_id, granted_uses=())
        for changed in (replace(source, instruments=(replace(owner, state="draft"),)),
                        replace(source, instruments=(replace(owner, signed=False),)),
                        replace(source, grants=(grant, denied)), replace(source, grants=source.grants[1:]),
                        replace(source, grants=(replace(grant, purpose="revision"),))):
            with self.subTest(changed=changed.grants), self.assertRaisesRegex(ValueError, "issued grant"):
                self.solve(source=changed)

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

    def test_transfer_and_new_inverter_require_exact_sockets_model_and_authority(self):
        first, = self.registers["Jet-9"].strings
        second = replace(first, string_id="retained")
        original = domain.Topology("existing", (first, second))
        destination = domain.Topology("changed", (replace(first, inverter_id="Tide"), second))
        start, end = domain.Socket("TR", 1, "A"), domain.Socket("Tide", 1, "C")
        sockets = {first.string_id: start, second.string_id: domain.Socket("TR", 1, "B")}
        proposed = {**sockets, first.string_id: end}
        add = domain.DeltaOp("add", "Tide", component_model="Oak-20")
        move = domain.DeltaOp("transfer", first.string_id, source_socket=start, destination_socket=end)

        def check(source, pins=proposed):
            return signed_topology(source, destination, pins, "issuer", "Jet-9", None,
                                   reference=(original, sockets), specific=True)

        self.assertEqual(check(self.ledger(add, move)), destination)
        for ops in ((), (add,), (move,), (add, replace(move, source_socket=replace(start, terminal="X"))),
                    (replace(add, component_model="wrong"), move), (add, move, domain.DeltaOp("lock", "TR", "wiring")),
                    (add, move, domain.DeltaOp("keep", first.string_id))):
            with self.subTest(ops=ops), self.assertRaises(ValueError):
                check(self.ledger(*ops))
        with self.assertRaises(ValueError):
            check(self.ledger(add, move, restriction="wiring"))
        with self.assertRaises(ValueError):
            check(self.ledger(add, move), {**proposed, "retained": domain.Socket("TR", 1, "D")})
        self.assertEqual(signed_topology(self.batch(), original, sockets, "issuer", "Jet-9", None,
                                         reference=(original, sockets)), original)

    def test_register_replacement_additions_disconnect_and_resize_have_distinct_operands(self):
        original = self.registers["Jet-9"]
        run, = original.strings
        new = replace(run, string_id="extra")
        sockets = {run.string_id: domain.Socket("TR", 1, "A")}
        before = replace(original, strings=(run, new))
        both = {**sockets, "extra": domain.Socket("TR", 1, "B")}

        def check(base, prior, strings, pins, *ops):
            proposal = domain.Topology("proposed", strings)
            return signed_topology(self.ledger(*ops), proposal, pins, "issuer", "Jet-9", None,
                                   specific=True, reference=(base, prior))

        register = domain.DeltaOp("register", "wiring", register_source_id=self.source.source_id)
        add = domain.DeltaOp("add", "extra", component_model="Sable")
        for op in (register, add):
            self.assertEqual(check(original, sockets, (run, new), both, op).strings, (run, new))
        with self.assertRaises(ValueError):
            check(original, sockets, (run, new), both, replace(register, register_source_id="unknown"))
        with self.assertRaises(ValueError):
            check(original, sockets, (run, new), both, replace(add, target="other"))
        disconnect = domain.DeltaOp("disconnect", "extra", source_socket=both["extra"])
        self.assertEqual(check(before, both, (run,), sockets, disconnect).strings, (run,))
        for wrong in (register, replace(disconnect, source_socket=sockets[run.string_id])):
            with self.assertRaises(ValueError):
                check(before, both, (run,), sockets, wrong)
        resized = replace(run, module_count=14)
        resize = domain.DeltaOp("resize", run.string_id, "module_count", 12, 14, "count")
        self.assertEqual(check(original, sockets, (resized,), sockets, resize).strings, (resized,))
        for wrong in (register, replace(resize, before_value=11), replace(resize, after_value=15)):
            with self.assertRaises(ValueError):
                check(original, sockets, (resized,), sockets, wrong)

    def test_unused_survey_plane_cannot_be_silently_removed(self):
        self.add("terrace", "geometry", domain.canonical_bytes(self.layouts["Jet-9"]).decode(),
                 scope="plane", subject="Terrace")
        with self.assertRaisesRegex(ValueError, "survey and register plane mismatch"):
            self.solve(source=self.ledger())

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

    def test_adjust_and_set_bind_the_exact_base_plane_field_and_unit(self):
        base = self.layouts["Jet-9"]
        self.add("survey", "geometry", domain.canonical_bytes(base).decode(), scope="plane", subject="Bay")
        changed = replace(base, tilt_deg=20, wiring_loss=0.01)
        self.amend("plot-Jet-9", normalized=domain.canonical_bytes(changed).decode())
        tilt = domain.DeltaOp("adjust", "Bay", "tilt_deg", 17, 20, "deg")
        loss = domain.DeltaOp("set", "Bay", "wiring_loss", after_value=0.01, unit="fraction")
        policy, model, actual, owner = self.solve(source=self.ledger(tilt, loss))
        self.assertEqual(actual, changed)
        self.assertTrue({"geometry", "losses"} <= {item.key for item in policy.changes})
        self.assertEqual(approval(model, policy, owner, self.execution(model), None).policy, policy)
        for source in (self.ledger(), self.ledger(tilt), self.ledger(loss), self.ledger(replace(tilt, unit="m"), loss),
                       self.ledger(replace(tilt, before_value=15), loss), self.ledger(replace(tilt, target="East"), loss),
                       self.ledger(tilt, replace(loss, after_value=0.02)), self.ledger(tilt, loss, locked=("geometry",)),
                       self.ledger(tilt, loss, restriction="tilt_deg"), self.ledger(tilt, loss, restriction="losses"),
                       self.ledger(tilt, loss, domain.DeltaOp("keep", "Bay"))):
            with self.subTest(deltas=source.deltas), self.assertRaises(ValueError):
                self.solve(source=source)
        self.amend("plot-Jet-9", normalized=domain.canonical_bytes(replace(changed, mismatch=0.02)).decode())
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.solve(source=self.ledger(tilt, loss))

    def test_keep_and_replace_bind_the_actual_equipment_digest(self):
        base = self.layouts["Jet-9"]
        self.add("survey", "geometry", domain.canonical_bytes(base).decode(), scope="plane", subject="Bay")
        keep = domain.DeltaOp("keep", "Bay")
        self.assertTrue(self.solve(source=self.ledger(keep))[1].feasible)
        self.add("swap", "equipment", "Ash-20", scope="inverter", option="Jet-9")
        panel, device = self.components
        self.components = panel, replace(device, model="Ash-20", sha256="9" * 64)
        swap = domain.DeltaOp("replace", "inverter", component_model="Ash-20", component_sha256="9" * 64)
        policy, model, _, owner = self.solve(source=self.ledger(keep, swap))
        self.assertIn("equipment", {item.key for item in policy.changes})
        self.assertEqual(model.inverters[0].model, "Ash-20")
        self.assertEqual(approval(model, policy, owner, self.execution(model), None).authority_id, "issuer")
        for ops in ((keep,), (replace(swap, component_model="Oak-20"),), (replace(swap, component_sha256="8" * 64),),
                    (swap, domain.DeltaOp("lock", "Bay", "equipment"))):
            with self.subTest(ops=ops), self.assertRaises(ValueError):
                self.solve(source=self.ledger(*ops))

    def test_conductor_delta_preserves_other_properties_and_checks_positive_values(self):
        original = Member(("string-7", "TR", "1", "A"), Cable("Cu", 54, 6))
        resize = domain.DeltaOp("resize", "string-7", "area_mm2", 6, 15, "mm2")

        def check(source, cable, prior=(original,)):
            validate_conductor_register(source, "issuer", "Jet-9", (original._replace(conductor=cable),), prior)

        cable = Cable("Cu", 54, 15)
        check(self.ledger(resize), cable)
        check(self.ledger(resize), cable, ())
        with self.assertRaises(ValueError):
            check(self.ledger(), cable)
        for invalid in (Cable("Al", 54, 15), Cable("Cu", 55, 15), original.conductor):
            with self.assertRaises(ValueError):
                check(self.ledger(resize), invalid)
        for invalid in (Cable("Cu", 0, 15), Cable("Cu", 54, math.inf), Cable("Cu", 54, 14)):
            with self.assertRaises(ValueError):
                check(self.ledger(resize), invalid, ())

    def test_incremental_offer_requires_valid_commercial_terms_and_reference(self):
        self.add("objective", "objective", "incremental_npv", condition="approved")
        self.add("reference", "reference_candidate", "Jet-9", condition="approved")
        for field in ("incremental_cost", "incremental_opex"):
            self.add("zero-" + field, field, 0, scope="commercial", option="Jet-9")
        terms = dict(incremental_cost=1230, incremental_opex=-48, currency="CHF", offer_status="firm",
                     issue_date="2031-02-07", valid_until="2031-06-30", valuation_date="2031-03-01")
        for field, value in terms.items():
            self.add("offer-" + field, field, value, scope="commercial", option="ElmBlue")
        source = self.ledger(tariffs=(domain.TariffBand("account", "export", "CHF", 0.10),))
        self.assertFalse(evidence_holds(source, "basin").holds)
        for key in terms:
            with self.subTest(missing=key):
                facts = tuple(f for f in source.facts if f.field != key or f.model_column != "candidate=ElmBlue")
                gap, = evidence_holds(domain.ExtractionBatch(source.sources, facts), "basin").holds
                self.assertEqual((gap.code, gap.subject), ("commercial_gap", "ElmBlue"))
                self.assertIn("compare", gap.prohibited_uses)
        self.amend("offer-valuation_date", normalized="2031-07-01")
        self.assertTrue(evidence_holds(self.batch(), "basin").prohibits("quote"))

    def test_delta_citing_grant_instrument_id_distinct_from_grant_claim_id_succeeds(self):
        base = self.layouts["Jet-9"]
        self.add("survey", "geometry", domain.canonical_bytes(base).decode(), scope="plane", subject="Bay")
        changed = replace(base, tilt_deg=20)
        self.amend("plot-Jet-9", normalized=domain.canonical_bytes(changed).decode())
        ledger = self.ledger(domain.DeltaOp("adjust", "Bay", "tilt_deg", 17, 20, "deg"))
        by_inst = replace(ledger, deltas=(replace(ledger.deltas[0], authority_id="order"),))
        self.assertEqual(self.solve(source=by_inst)[2], changed)
        wrong = replace(ledger, deltas=(replace(ledger.deltas[0], authority_id="other-owner"),))
        with self.assertRaisesRegex(ValueError, "wrong option authority"):
            self.solve(source=wrong)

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

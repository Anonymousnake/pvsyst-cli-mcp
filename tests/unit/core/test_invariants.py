"""Offline acceptance cases from synthetic authorizations, documents and saved observations."""

import csv
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto import domain
from pvsyst_auto.decision.adjudicate import adjudicate
from pvsyst_auto.decision.diagnostics import diagnose_simulation_csv
from pvsyst_auto.decision.settlement import TariffSchedule, settle_columnar_year1
from pvsyst_auto.decision.study import next_candidates, prepare_study_plan
from pvsyst_auto.intake import Document, apply_review, bind_submission, inspect_documents
from pvsyst_auto.intake.pdf import PdfPageReport, PositionedCell, page_rows
from pvsyst_auto.modeling.reconcile import ReconciliationIntent, reconcile
from pvsyst_auto.modeling.roof import roof_holds, validate_roof_revision
from pvsyst_auto.modeling.wiring import propose_wiring
from pvsyst_auto.native.codecs import decode_component
from tests.support import plant


CLEAR = domain.HoldSet(())
REQUEST = "1" * 64
WEATHER = "2" * 64
CLIPPING = ("IL_Imax", "IL_Pmax")
CHANNELS = ("E_Grid", "EArray", *CLIPPING, "EGrdLim")
OUTPUT = domain.OutputContract(WEATHER, CHANNELS, "gregorian", 0, 3600, 1, False)
RESTRICTIONS = {
    "sensitivity_only": ("construct", "quote", "recommend"),
    "recommendation_restricted": ("recommend",),
    "construction_restricted": ("construct",),
    "quotation_restricted": ("quote",),
}
REMEDY = "Document roof section east at geometry revision B"


def source(data, revision="B"):
    return domain.Source("register", revision, sha256(data).hexdigest(), "3" * 64)


def project(purpose="design"):
    strings = (domain.StringAssignment("one", "east", "PV", 4, "inv", 1),
               domain.StringAssignment("two", "west", "PV", 4, "inv", 2))
    topology = domain.Topology("installed", strings)
    rows = (
        ("site", "site", "mill", "project", "works", "declared"),
        ("count", "total_quantity", 8, "project", "works", "installed"),
        ("module", "equipment", "PV", "module", "PV", "declared"),
        ("inverter", "equipment", "INV", "inverter", "INV", "declared"),
        ("as-built", "installed_wiring", topology.topology_id, "project", "works", "installed"),
        ("permit", "authorization", "Owner change order", "project", "works", "approved"),
        ("basis", "zero_loss_comparison_basis", "Replace obsolete unit", "project", "works", "approved"),
        ("east-map", "geometry", "east outline", "plane", "east", "declared"),
        ("west-map", "geometry", "west outline", "plane", "west", "declared"),
        ("east-cut", "roof_section", "cut E", "plane", "east", "installed"),
        ("west-cut", "roof_section", "cut W", "plane", "west", "installed"),
        ("trial", "study_only_authority", "Owner sensitivity study", "plane", "east", "study_only"),
    )
    register = source(repr(rows).encode())
    facts = tuple(domain.CandidateFact(
        key, "row:" + key, "register", "B", field, str(value), value, domain.FIELD_SPECS[field].unit,
        field, condition, subject, scope,
    ) for key, field, value, scope, subject, condition in rows)
    ledger = domain.EvidenceLedger((register,), facts, purpose, "works", ("permit", "basis", "trial"),
                                   tuple(fact.fact_id for fact in facts), (), (), (), (), (), CLEAR)
    if purpose == "as_built":
        wiring = domain.InstalledWiring(topology, ("as-built",))
    else:
        wiring = domain.ProposedWiring(topology, ("permit",), None)
    return domain.ProjectSpec(
        ledger, "ci_roof", domain.PhysicalIntent("mill", "site", WEATHER, 8, "count", False),
        (domain.Plane("east", 10, -90, 4, "east-map", "east-cut"),
         domain.Plane("west", 10, 90, 4, "west-map", "west-cut")),
        (domain.Equipment("module", "PV", "4" * 64, "module"),
         domain.Equipment("inverter", "INV", "5" * 64, "inverter")), wiring, None, CLEAR,
    )


def revision(parent):
    first, second = parent.wiring.topology.strings
    topology = domain.Topology("rerouted", (replace(first, mppt=3), second))
    wiring = propose_wiring(topology, authorization_ids=("permit",), parent=parent.wiring)
    extra = (
        domain.CandidateFact("new-map", "cell:1", "register", "C", "geometry", "east 15", "east 15",
                             "id", "revised", "declared", "east", "plane"),
        domain.CandidateFact("new-cut", "cell:2", "register", "C", "roof_section", "cut C", "cut C",
                             "id", "revised", "declared", "east", "plane"),
    )
    ledger = replace(parent.ledger, purpose="revision", facts=parent.ledger.facts + extra,
                     sources=parent.ledger.sources + (source(b"east 15; cut C", "C"),),
                     resolved_ids=parent.ledger.resolved_ids + ("new-map", "new-cut"))
    planes = domain.Plane("east", 15, -90, 4, "new-map", "new-cut"), parent.planes[1]
    lineage = domain.ParentLineage(parent.spec_id, parent.wiring.topology.topology_id)
    child = replace(parent, wiring=wiring, ledger=ledger, planes=planes, parent=lineage)
    changes = (domain.AuthorizedChange("wiring", "permit", topology.topology_id),
               domain.AuthorizedChange("geometry", "permit", domain.fingerprint("roof-geometry", planes)))
    return child, changes


def execution(spec, soiling=0.01, holds=CLEAR):
    finding = domain.Finding("pass", "inventory", ("count",), "eight modules")
    model = domain.ModelPlan(spec, (domain.Inverter("inv", "INV", 3),), (domain.Loss("soiling", soiling),),
                             CHANNELS, (finding,), holds)
    digests = {"PAN": "4" * 64, "OND": "5" * 64, "MET": WEATHER}
    dependencies = tuple(domain.Dependency(role, role, digests.get(role, "6" * 64), True)
                         for role in ("PRJ", "variant", "SIT", "MET", "scene", "SFI", "PAN", "OND"))
    return domain.NativeExecutionPlan(model, dependencies, "7" * 64, domain.Runtime("8" * 64, 1), OUTPUT)


def receipt(compiled, launch, grid, *, losses=(0, 0), request=REQUEST, holds=None):
    model = compiled.model
    values = (grid, 12, *losses, 2)
    series = tuple(domain.IntervalSeries(key, "kWh", (0,), (value,))
                   for key, value in zip(CHANNELS, values, strict=True))
    totals = tuple(domain.LossObservation(key, value, 12) for key, value in zip(CLIPPING, losses, strict=True))
    readback = domain.IntervalReadback(WEATHER, tuple("vi" + key for key in CHANNELS), "gregorian", series, totals)
    saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, "a" * 64)
    checks = tuple(domain.VerificationFinding(key, "b" * 64, "verified")
                   for key in ("dependencies", "intervals", "saved_model"))
    return domain.NativeReceipt(compiled, request, request, (domain.Attempt(launch, "success", "c" * 64),),
                                sha256(repr(values).encode()).hexdigest(), saved, readback, checks,
                                model.holds if holds is None else holds)


def study(spec, *, baseline=None, changes=(), required=(), basis=None, holds=CLEAR, challenger=None):
    policy = domain.ConstraintPolicy(spec.ledger, (), changes, ("native_readback", *required), 3,
                                     ("best", "other"), basis, holds, granted_uses=("launch", "compare", "recommend"))
    alternative = challenger or execution(spec, 0.03)
    candidates = domain.CandidatePlan("best", execution(spec)), domain.CandidatePlan("other", alternative)
    return prepare_study_plan(REQUEST, policy, candidates, "permit", baseline)


def runs(plan):
    return tuple(domain.ReceiptBinding(item.candidate_id, receipt(item.plan, item.candidate_id, grid))
                 for item, grid in zip(plan.candidates, (10, 7), strict=True))


def loss_csv(**changes):
    row = dict(E_Grid=8, EArray=12, IL_Imax=0, IL_Pmax=0, EGrdLim=2)
    row.update(changes)
    names = [name for name, value in row.items() if value is not None]
    return ("date;" + ";".join(names) + "\n" + ";kWh" * len(names) + "\n1970-01-01T00:00:00;"
            + ";".join(str(row[name]) for name in names) + "\n").encode()


def clipping_reason(data, required, *, independent_basis=False):
    header, units, values = csv.reader(data.decode().splitlines(), delimiter=";")
    if len(set(header)) != len(header):
        return "duplicate SFI columns"
    observed = dict(zip(header[1:], map(Decimal, values[1:]), strict=True))
    if not {"EArray", *required} <= observed.keys():
        return "required_channel_missing"
    if len(units) != len(header) or set(units[1:]) != {"kWh"}:
        return "incompatible_units"
    if not all(sample.is_finite() for sample in observed.values()):
        return "inconsistent_results"
    denominator = observed["EArray"]
    if denominator <= 0 or any(not 0 <= observed[key] <= denominator for key in required):
        return "inconsistent_results"
    if not independent_basis and any(observed[key] == 0 for key in required):
        return "baseline_loss_not_observed"
    return None


class ClippingProofTests(unittest.TestCase):
    def test_missing_clipping_proof_precedes_verified_zero_in_either_order(self):
        spec = project()
        baseline = receipt(execution(spec), "base", 8)
        basis = domain.ZeroLossBasis("basis", "Compare replacement costs independently of clipping")
        for missing in CLIPPING:
            channels = tuple(key for key in CHANNELS if key != missing)
            output = replace(OUTPUT, required_variables=channels)
            compiled = replace(baseline.execution, model=replace(baseline.execution.model,
                               required_observations=channels), output=output)
            observed = baseline.readback
            partial = replace(observed, sfi_variables=output.sfi_variables,
                              series=tuple(item for item in observed.series if item.variable != missing),
                              loss_totals=tuple(item for item in observed.loss_totals if item.channel != missing))
            self.assertTrue(partial.loss_totals[0].observed_zero)
            for required in (CLIPPING, CLIPPING[::-1]):
                for authority in (None, basis):
                    reason = clipping_reason(loss_csv(**{missing: None}), required, independent_basis=bool(authority))
                    self.assertEqual(reason, "required_channel_missing")
                    for series in (partial.series, partial.series[::-1]):
                        prior = replace(baseline, execution=compiled, readback=replace(partial, series=series))
                        with self.subTest(missing=missing, required=required, basis=authority):
                            with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                                study(spec, baseline=prior, required=required, basis=authority)
                            plan = study(spec)
                            policy = replace(plan.policy, required_evidence=("native_readback", *required),
                                             zero_loss_comparison_basis=authority)
                            with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                                replace(plan, policy=policy, baseline=prior)

    def test_claim_depends_on_the_requested_channel_not_its_sibling_or_grid_limit(self):
        spec = project()
        compiled = execution(spec)
        for losses in ((0, 1), (1, 0)):
            data = loss_csv(**dict(zip(CLIPPING, losses, strict=True)))
            baseline = receipt(compiled, "base", 8, losses=losses)
            diagnostics = diagnose_simulation_csv(data, contract=OUTPUT)
            self.assertEqual(diagnostics.loss_totals, baseline.readback.loss_totals)
            for required in (("IL_Imax",), ("IL_Pmax",), CLIPPING, CLIPPING[::-1]):
                with self.subTest(losses=losses, required=required):
                    reason = clipping_reason(data, required)
                    if reason is None:
                        approved = study(spec, baseline=baseline, required=required)
                        self.assertEqual(next_candidates(approved, (), scores=()), ("best", "other"))
                    else:
                        self.assertEqual(reason, "baseline_loss_not_observed")
                        with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                            study(spec, baseline=baseline, required=required)

    def test_independent_basis_does_not_waive_bad_or_ambiguous_observations(self):
        cases = (
            (loss_csv(IL_Imax="NaN"), "inconsistent_results"),
            (loss_csv(IL_Pmax="Infinity"), "inconsistent_results"),
            (loss_csv(IL_Pmax=13), "inconsistent_results"),
            (loss_csv(EArray=None), "required_channel_missing"),
            (loss_csv().replace(b"IL_Pmax", b"IL_Imax"), "duplicate SFI columns"),
            (loss_csv().replace(b";kWh;kWh;kWh", b";kWh;kWh;Wh", 1), "incompatible_units"),
        )
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(clipping_reason(data, CLIPPING, independent_basis=True), expected)
                with self.assertRaisesRegex(ValueError, "^" + expected):
                    diagnose_simulation_csv(data, contract=OUTPUT)

    def test_verified_zero_is_not_invalid_or_curtailment_and_stops_before_spend(self):
        data = loss_csv()
        diagnostics = diagnose_simulation_csv(data, contract=OUTPUT)
        self.assertEqual([(loss.channel, loss.loss_kwh, loss.denominator_kwh) for loss in diagnostics.loss_totals],
                         [("IL_Imax", 0.0, 12.0), ("IL_Pmax", 0.0, 12.0)])
        metrics = {item.code: item.value for stage in diagnostics.stages for item in stage.metrics}
        self.assertGreater(metrics["GRID_CURTAILMENT_HIGH"], 0)
        self.assertEqual(metrics["INVERTER_CLIPPING_HIGH"], 0)
        spec = project()
        baseline = receipt(execution(spec), "base", 8)
        self.assertEqual(baseline.readback.loss_totals, diagnostics.loss_totals)
        for required in (("IL_Imax",), ("IL_Pmax",), CLIPPING):
            reason = clipping_reason(data, required)
            self.assertEqual(reason, "baseline_loss_not_observed")
            with self.subTest(required=required), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                study(spec, baseline=baseline, required=required)

        hold = domain.Hold(clipping_reason(data, CLIPPING), "base", "project", ("compare", "recommend"),
                           (baseline.run_id,), "Cite independent comparison authority")
        blocked = study(spec, baseline=baseline, holds=domain.HoldSet((hold,)))
        with self.assertRaisesRegex(ValueError, "^baseline_loss_not_observed:"):
            next_candidates(blocked, (), scores=())
        result = adjudicate(blocked, (), settlement=(), uncertainty=0)
        self.assertEqual(result.outcome, domain.Withheld(("baseline_loss_not_observed: " + hold.remedy,)))
        self.assertEqual((result.budget_used, result.receipts, result.permitted_uses), (1, (), ()))
        self.assertFalse(hasattr(result.outcome, "selected_id"))

    def test_only_cited_independent_basis_or_observed_clipping_unlocks_spending(self):
        spec = project()
        baseline = receipt(execution(spec), "base", 8)
        basis = domain.ZeroLossBasis("basis", "Compare replacement costs independently of clipping")
        approved = study(spec, baseline=baseline, required=CLIPPING, basis=basis)
        self.assertIsNone(clipping_reason(loss_csv(), CLIPPING, independent_basis=True))
        self.assertEqual(next_candidates(approved, (), scores=()), ("best", "other"))
        result = adjudicate(approved, runs(approved), settlement=(), uncertainty=0)
        self.assertEqual(result.outcome.selected_id, "best")
        with self.assertRaisesRegex(ValueError, "wrong citation kind"):
            replace(approved.policy, zero_loss_comparison_basis=replace(basis, authority_id="permit"))
        derived = domain.Derivation("basis", ("count",), "inferred from inventory")
        with self.assertRaisesRegex(ValueError, "independent zero-loss"):
            replace(approved.policy, ledger=replace(spec.ledger, derivations=(derived,)))
        positive = receipt(execution(spec), "positive", 8, losses=(1, 1))
        plan = study(spec, baseline=positive, required=CLIPPING)
        self.assertEqual(next_candidates(plan, (), scores=()), ("best", "other"))

    def test_missing_column_sfi_and_inconsistent_observations_are_distinct(self):
        baseline = receipt(execution(project()), "base", 8)
        for channel in CLIPPING:
            with self.subTest(channel=channel):
                missing = loss_csv(**{channel: None})
                for required in (CLIPPING, CLIPPING[::-1]):
                    reason = clipping_reason(missing, required)
                    self.assertEqual(reason, "required_channel_missing")
                    contract = replace(OUTPUT, required_variables=("E_Grid", "EArray", *required, "EGrdLim"))
                    with self.assertRaisesRegex(ValueError, f"^{reason}"):
                        diagnose_simulation_csv(missing, contract=contract)
                sfi = tuple(key for key in baseline.readback.sfi_variables if key != "vi" + channel)
                with self.assertRaisesRegex(ValueError, "^required_channel_missing"):
                    replace(baseline, readback=replace(baseline.readback, sfi_variables=sfi))
                for change in ({channel: -0.1}, {"EArray": 0}):
                    invalid = loss_csv(**change)
                    reason = clipping_reason(invalid, CLIPPING, independent_basis=True)
                    self.assertEqual(reason, "inconsistent_results")
                    with self.assertRaisesRegex(ValueError, f"^{reason}"):
                        diagnose_simulation_csv(invalid, contract=OUTPUT)
        wrong = replace(baseline.readback.loss_totals[0], loss_kwh=2)
        with self.assertRaisesRegex(ValueError, "^inconsistent_results"):
            replace(baseline, readback=replace(baseline.readback, loss_totals=(wrong, baseline.readback.loss_totals[1])))


def restrictions(codes):
    return domain.HoldSet(tuple(domain.Hold(code, "east", "plane", RESTRICTIONS[code], ("east-map", "trial"), REMEDY)
                                for code in codes))


def study_only_spec(spec):
    east, west = spec.planes
    trial = replace(east, roof_authority_id="trial")
    return replace(spec, planes=(trial, west), holds=restrictions(RESTRICTIONS))


class RestrictionProofTests(unittest.TestCase):
    def test_selected_plane_requires_current_not_merely_resolved_authority(self):
        spec = project()
        east, west = spec.planes
        old = source(b"superseded section", "A")
        for citation in ("east-cut", "trial"):
            with self.subTest(citation=citation):
                facts = tuple(replace(fact, revision="A") if fact.fact_id == citation else fact
                              for fact in spec.ledger.facts)
                ledger = replace(spec.ledger, facts=facts, sources=spec.ledger.sources + (old,))
                selected = replace(east, roof_authority_id=citation)
                hold, = roof_holds(ledger, (west, selected)).holds
                self.assertEqual((hold.code, hold.scope, hold.subject), ("roof_authority_missing", "plane", "east"))
                self.assertCountEqual(hold.evidence_ids, ("east-map", citation))
                self.assertCountEqual(hold.prohibited_uses, ("launch", "compare", "recommend", "construct", "quote"))
                self.assertIn("geometry revision B", hold.remedy)
                with self.assertRaisesRegex(ValueError, "launch prohibited"):
                    execution(spec, holds=domain.HoldSet((hold,)))

    def test_reconciled_trial_blocks_claims_and_modeling_retains_the_complete_proof(self):
        spec = study_only_spec(project())
        batch = domain.ExtractionBatch(spec.ledger.sources, spec.ledger.facts)
        intent = ReconciliationIntent("design", "works", "ci_roof", (("register", "B"),), 3, ("best", "other"),
                                      spec.intent, spec.planes, spec.equipment, spec.wiring,
                                      authority_ids=("permit", "trial"))
        ledger, reconciled, policy = reconcile(batch, intent, ())
        self.assertIsNotNone(reconciled)
        for group in (ledger.holds, reconciled.holds, policy.holds):
            actual = {use for hold in group.holds if hold.subject == "east" for use in hold.prohibited_uses}
            self.assertEqual(actual, {"recommend", "construct", "quote"})
        modeled = roof_holds(ledger, spec.planes)
        self.assertTrue(set(spec.holds.holds).issubset(modeled.holds))
        self.assertTrue(set(ledger.holds.holds).issubset(modeled.holds))
        run = receipt(execution(reconciled, holds=modeled), "trial", 8)
        self.assertEqual(domain.decode_record(domain.encode_record(run)).holds, modeled)

    def test_neither_direct_construction_nor_round_trip_can_clear_a_receipt_veto(self):
        plan = study(project())
        best, other = runs(plan)
        veto = restrictions(("recommendation_restricted",))
        encoded = domain.encode_record(replace(other.receipt, holds=veto))
        restricted = replace(other, receipt=domain.decode_record(encoded))
        decision = adjudicate(plan, (best, restricted), settlement=(), uncertainty=0)
        self.assertIsInstance(decision.outcome, domain.Withheld)
        self.assertEqual(decision.holds, veto)
        forged = domain.Recommended("best", "works", 3, holds=CLEAR)
        with self.assertRaisesRegex(ValueError, "material restriction"):
            replace(decision, outcome=forged)
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            replace(decision, outcome=forged, holds=CLEAR, permitted_uses=("compare", "recommend"))
        bad_code = encoded.replace(b'"recommendation_restricted"', b'"unknown_restriction"')
        with self.assertRaisesRegex(ValueError, "unknown tag"):
            domain.decode_record(bad_code)

    def test_plane_authority_requires_all_four_holds_even_on_a_pending_challenger(self):
        spec = project()
        east, west = spec.planes
        trial = replace(east, roof_authority_id="trial")
        expected = restrictions(RESTRICTIONS)
        self.assertEqual(roof_holds(spec.ledger, (trial, west)), expected)
        self.assertEqual(roof_holds(spec.ledger, (east, west)), CLEAR)
        for citation in (None, "west-cut"):
            missing = roof_holds(spec.ledger, (replace(east, roof_authority_id=citation),))
            self.assertEqual([(hold.code, hold.subject) for hold in missing.holds], [("roof_authority_missing", "east")])
            self.assertTrue(missing.prohibits("launch"))
        limited = replace(spec, planes=(trial, west), holds=expected)
        plan = study(spec, challenger=execution(limited, 0.03, expected))
        bindings = runs(plan)
        for submitted in (bindings[:1], bindings):
            with self.subTest(count=len(submitted)):
                self.assert_withheld(plan, submitted, expected)
        for removed in expected.holds:
            remaining = domain.HoldSet(tuple(hold for hold in expected.holds if hold != removed))
            with self.assertRaisesRegex(ValueError, "discarded hold"):
                replace(bindings[1].receipt, holds=remaining)

    def assert_withheld(self, plan, bindings, expected):
        decision = adjudicate(plan, bindings, settlement=(), uncertainty=0)
        self.assertIsInstance(decision.outcome, domain.Withheld)
        self.assertFalse(hasattr(decision.outcome, "selected_id"))
        self.assertEqual(decision.permitted_uses, ("compare",))
        self.assertEqual(decision.holds, expected)
        reasons = {hold.code + ": " + REMEDY for hold in expected.holds if "recommend" in hold.prohibited_uses}
        self.assertCountEqual(decision.outcome.required_evidence, reasons)
        with self.assertRaisesRegex(ValueError, "material restriction"):
            domain.Recommended("best", "works", 3, holds=expected)

    def test_single_and_combined_study_only_vetoes_survive_receipt_reuse(self):
        spec = project()
        plan = study(spec)
        best, other = runs(plan)
        trial = study_only_spec(spec)
        limited = study(spec, challenger=execution(trial, 0.03, trial.holds))
        limited_receipt = receipt(limited.candidates[1].plan, "other", 7)
        self.assertEqual(limited_receipt.run_id, other.receipt.run_id)
        for size in range(1, 5):
            for codes in combinations(RESTRICTIONS, size):
                with self.subTest(codes=codes):
                    holds = restrictions(codes)
                    reused = replace(other, receipt=replace(other.receipt, holds=holds))
                    if size < 4:
                        with self.assertRaisesRegex(ValueError, "discarded hold"):
                            replace(limited_receipt, holds=holds)
                    if {"sensitivity_only", "recommendation_restricted"}.intersection(codes):
                        self.assert_withheld(plan, (best, reused), holds)
                    else:
                        self.assert_withheld(limited, (best, reused), trial.holds)

    def test_prior_study_authority_cannot_be_laundered_by_a_new_plan(self):
        spec = project()
        plan = study(spec)
        best, other = runs(plan)
        historical = study_only_spec(spec)
        saved = receipt(execution(historical, 0.03, historical.holds), "other", 7)
        self.assertEqual(saved.run_id, other.receipt.run_id)
        self.assert_withheld(plan, (best, replace(other, receipt=saved)), historical.holds)

    def test_review_is_not_a_veto_and_independent_claim_limits_only_block_their_uses(self):
        plan = study(project())
        best, other = runs(plan)
        self.assertEqual(adjudicate(plan, (best, other), settlement=(), uncertainty=0).permitted_uses,
                         ("compare", "recommend"))
        policy = replace(plan.policy, granted_uses=(*plan.policy.granted_uses, "construct", "quote"),
                         accountable_uses=("construct", "quote"))
        plan = replace(plan, policy=policy)
        review = domain.Finding("review", "east", ("east-map",), "needs_review")
        compiled = best.receipt.execution
        reviewed = replace(compiled.model, findings=compiled.model.findings + (review,))
        candidates = replace(plan.candidates[0], plan=replace(compiled, model=reviewed)), plan.candidates[1]
        for codes, expected in (((), ("compare", "recommend", "construct", "quote")),
                                (("construction_restricted",), ("compare", "recommend", "quote")),
                                (("quotation_restricted",), ("compare", "recommend", "construct")),
                                (("construction_restricted", "quotation_restricted"), ("compare", "recommend"))):
            with self.subTest(codes=codes):
                holds = restrictions(codes)
                bindings = best, replace(other, receipt=replace(other.receipt, holds=holds))
                result = adjudicate(replace(plan, candidates=candidates), bindings, settlement=(), uncertainty=0)
                self.assertEqual(result.outcome.selected_id, "best")
                self.assertEqual(result.permitted_uses, expected)
                self.assertEqual(result.holds, holds)

    def test_unknown_or_weakened_restrictions_cannot_yield_a_selection(self):
        hold = restrictions(("sensitivity_only",)).holds[0]
        for patch_fields in ({"code": "unreviewed_claim"}, {"prohibited_uses": ("approve",)},
                             {"prohibited_uses": ("quote", "construct")}, {"evidence_ids": ()}):
            with self.subTest(change=patch_fields), self.assertRaises(ValueError):
                replace(hold, **patch_fields)
        with self.assertRaisesRegex(ValueError, "unknown tag"):
            domain.ConflictRecord("dispute", "unrecognized_reason", ("east-map",), ("recommend",), "Resolve")
        with self.assertRaisesRegex(ValueError, "unknown tag"):
            domain.Finding("unrecognized_reason", "east", ("east-map",), "Obtain evidence")


class LineageTests(unittest.TestCase):
    def test_plane_revision_is_a_separate_child_of_the_frozen_installation(self):
        parent = project("as_built")
        original = domain.encode_record(parent)
        child, changes = revision(parent)
        policy = domain.ConstraintPolicy(child.ledger, (), changes, ("native_readback",), 3, ("child",), None, CLEAR)
        validate_roof_revision(parent, child, policy=policy)
        self.assertIsInstance(parent.wiring, domain.InstalledWiring)
        self.assertIsInstance(child.wiring, domain.ProposedWiring)
        self.assertEqual(child.parent.spec_id, parent.spec_id)
        self.assertEqual(child.wiring.parent_topology_id, parent.wiring.topology.topology_id)
        self.assertNotEqual(child.spec_id, parent.spec_id)
        self.assertEqual(child.planes[1], parent.planes[1])
        self.assertEqual(child.wiring.topology.strings[1], parent.wiring.topology.strings[1])
        with self.assertRaisesRegex(ValueError, "installed wiring"):
            replace(parent, wiring=child.wiring)
        with self.assertRaisesRegex(ValueError, "authorized proposal"):
            replace(child, wiring=parent.wiring)
        with self.assertRaisesRegex(ValueError, "installed wiring evidence"):
            propose_wiring(child.wiring.topology, authorization_ids=("as-built",), parent=parent.wiring)
        with self.assertRaisesRegex(ValueError, "roof authority does not cover plane"):
            replace(child, planes=(replace(child.planes[0], roof_authority_id="west-cut"), child.planes[1]))
        with self.assertRaisesRegex(ValueError, "exact revised roof geometry"):
            validate_roof_revision(parent, child, policy=replace(policy, changes=changes[:1]))
        with self.assertRaises(FrozenInstanceError):
            parent.wiring.topology = child.wiring.topology
        self.assertEqual(domain.encode_record(parent), original)

    def test_prior_request_baseline_restrictions_survive_authorized_revision(self):
        parent = project("as_built")
        child, changes = revision(parent)
        holds = restrictions(RESTRICTIONS)
        baseline = receipt(execution(parent), "installed", 8, request="9" * 64, holds=holds)
        plan = study(child, baseline=baseline, changes=changes, challenger=execution(child))
        result = adjudicate(plan, runs(plan), settlement=(), uncertainty=0)
        self.assertEqual(result.budget_used, 3)
        self.assertEqual(result.holds, holds)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertFalse(hasattr(result.outcome, "selected_id"))
        with self.assertRaisesRegex(ValueError, "wrong baseline parent"):
            replace(plan, baseline=replace(baseline, execution=execution(project())))

    def test_tariff_only_repricing_reuses_physical_runs_but_changes_the_seal(self):
        plan = study(project(), required=("settlement",))
        bindings = runs(plan)
        artifacts = []
        for rate, amounts in ((0.1, (100, 70)), (0.25, (250, 175))):
            schedule = TariffSchedule("USD", 0, 0.3, rate)
            prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=None) for item in bindings)
            self.assertEqual(tuple(price.amount_minor for price in prices), amounts)
            decision = adjudicate(plan, bindings, settlement=prices, uncertainty=0)
            request = domain.SealedRequest(REQUEST, plan.policy.ledger.evidence_id, schedule.terms_sha256(None), None)
            asset = domain.Asset("evidence/register", plan.policy.ledger.sources[0].sha256, "evidence")
            sealed = domain.StudyArtifact(request, plan.plan_sha256, decision, (asset,))
            artifacts.append(sealed)
            if len(artifacts) == 1:
                bindings = tuple(replace(item, receipt=domain.decode_record(domain.encode_record(item.receipt)))
                                 for item in bindings)
        before, after = artifacts
        self.assertNotEqual(before.study_id, after.study_id)
        self.assertEqual(before.plan_sha256, after.plan_sha256)
        for old, new in zip(before.adjudication.receipts, after.adjudication.receipts, strict=True):
            self.assertEqual(old.receipt.execution.model.model_id, new.receipt.execution.model.model_id)
            self.assertEqual(old.receipt.run_id, new.receipt.run_id)
        with self.assertRaisesRegex(ValueError, "tariff mismatch"):
            replace(before, request=after.request)


def bind_rows(inspection, role, entries):
    """Cite the heading and the exact rows supplying each observation."""
    header = inspection.blocks[0]
    instrument = dict(id=role, role=role, issuer="Works", revision=header.revision,
                      state="issued", signed=True, at=[dict(block=header.block_id)])
    claims = []
    for index, (numbers, body) in enumerate(entries):
        anchors = [dict(block=inspection.blocks[n - 1].block_id) for n in (1, *numbers)]
        claims.append(dict(id=f"reading-{index}", instrument=role, at=anchors, body=body))
    return bind_submission(inspection, dict(version="bind.v1", instruments=[instrument], claims=claims, remaining=[]))


def register(text, role, entries, revision="B"):
    inspection = inspect_documents("works", (Document("register.csv", "table", revision, text.encode()),))
    return bind_rows(inspection, role, entries).batch


def grid_register(rows, revision="B"):
    lines = ["Permit ID,Approved capacity kW,Export limit kW"]
    entries = []
    for number, (name, capacity, limit) in enumerate(rows, 2):
        lines.append(f"{name},{capacity},{'' if limit is None else limit}")
        for field, value in (("approved_capacity", capacity), ("export_limit", limit)):
            if value is not None:
                entries.append(((number,), dict(kind="grid", field=field, meter="works", direction="export",
                                                value=value, unit="kW")))
    return register("\n".join(lines), "grid", entries, revision)


def resolve(batch, revision="B"):
    intent = ReconciliationIntent("design", "works", "fixed_ground", (("register.csv", revision),), 2, ("first",))
    return reconcile(batch, intent, ())


class DocumentRegressionTests(unittest.TestCase):
    """Synthetic patterns only: BLIND-031/056/110/111/113/115/129/130/142, not historical packets."""

    def test_missing_stc_cell_cannot_borrow_a_sibling_or_noct_value(self):
        condition = "Front glass. STC 1000 W/m\u00b2, AM1.5, 25 \u00b0C."
        rows = ((condition, "A STC", "A NOCT", "B STC", "B NOCT"),
                ("Pmax", "", "0.308", "0.465", "0.331"), ("Voc [V]", "46", "38", "49", "41"),
                ("Units: Pmax=kW",))
        cells = tuple(PositionedCell(1, 100 * column, 12 * row, token)
                      for row, line in enumerate(rows, 1) for column, token in enumerate(line) if token)
        page = PdfPageReport(1, tuple(reversed(cells)), len(cells), 0, True)
        header, power, voltage, units = page_rows(page.cells)
        self.assertEqual([(cell.x, cell.value) for cell in power],
                         [(0, "Pmax"), (200, "0.308"), (300, "0.465"), (400, "0.331")])
        self.assertEqual((header[3].value, power[2].locator, units[0].value),
                         ("B STC", "page:1:x:300:y:24", "Units: Pmax=kW"))
        with patch("pvsyst_auto.intake.pdf.extract_pdf_pages", return_value=(page,)):
            inspection = inspect_documents("works", (Document("register.pdf", "pdf", "B", repr(rows).encode()),))
        self.assertFalse(inspection.batch.facts)
        self.assertEqual(inspection.intake_state, "needs_binding")
        entries = []
        for citations, row, field, unit in (((2, 4), power, "rated_power", "kW"),
                                             ((3,), voltage, "open_circuit_voltage", "V")):
            by_x = {cell.x: cell for cell in row}
            for column, model in ((100, "A"), (300, "B")):
                if column in by_x:
                    body = dict(kind="datum", field=field, subject=model, scope="module", condition="STC",
                                value=by_x[column].value, unit=unit)
                    entries.append((citations, body))
        bound = bind_rows(inspection, "manufacturer", entries)
        self.assertCountEqual([(fact.field, fact.applicability, fact.condition, fact.normalized, fact.unit, fact.raw)
                               for fact in bound.batch.facts], [
            ("rated_power", "B", "STC", 465, "W", "0.465"),
            ("open_circuit_voltage", "A", "STC", 46, "V", "46"),
            ("open_circuit_voltage", "B", "STC", 49, "V", "49"),
        ])
        self.assertEqual([a.block_id for a in bound.bound_claims[0].anchors], [1, 2, 4])
        for claim in bound.bound_claims:
            heading = claim.anchors[0]
            self.assertTrue(heading.whole_block)
            self.assertEqual(bound.block_texts[heading.block_id], "\t".join(rows[0]))
        citations, rating = entries[0]
        with self.assertRaisesRegex(ValueError, "wrong field context"):
            bind_rows(inspection, "manufacturer", [(citations, dict(rating, condition="operating")), *entries[1:]])

    def test_offer_and_ond_keep_tracker_terminal_and_current_limits_independent(self):
        text = ("Model,MPPT count,Terminals per MPPT,Maximum operating current per MPPT (A),"
                "STC Isc per MPPT (A)\nInv,5,2,18,29")
        readings = (("mppt_count", "inverter", "declared", 5), ("terminal_count", "mppt", "declared", 2),
                    ("operating_current", "mppt", "operating", 18), ("short_circuit_current", "mppt", "STC", 29))
        offer = register(text, "manufacturer", [
            ((2,), dict(kind="datum", field=key, scope=scope, subject="Inv", condition=condition, value=value))
            for key, scope, condition, value in readings])
        self.assertCountEqual([(fact.field, fact.scope, fact.unit, fact.normalized) for fact in offer.facts], [
            ("mppt_count", "inverter", "count", 5), ("terminal_count", "mppt", "count", 2),
            ("operating_current", "mppt", "A", 18), ("short_circuit_current", "mppt", "A", 29),
        ])
        declarations = (("NbMPPT", "5"), ("NbInputs", "10"), ("IMaxDC", "18"), ("IscMax", "29"))
        for omitted in (None, *range(4)):
            fields = [pair for index, pair in enumerate(declarations) if index != omitted]
            body = "\n".join(f"{key}={raw}" for key, raw in fields)
            data = f"PVObject_=pvGInverter\n{body}\nEnd of pvGInverter".encode()
            grouped = {key: [(line, raw)] for line, (key, raw) in enumerate(fields, 1)}
            parser = Mock(return_value=[("", 1, "pvGInverter", len(fields) + 2, [], grouped)])
            kernel = SimpleNamespace(parse_pvobjects_rs=parser)
            with self.subTest(omitted=omitted), patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
                snapshot = decode_component(data, kind="OND")
                parser.assert_called_once_with(data.decode(), True)
                actual = (snapshot.mppt_count, snapshot.terminals_per_mppt,
                          snapshot.operating_current_a, snapshot.short_circuit_current_a)
                expected = [5, 2, 18, 29]
                if omitted is not None:
                    expected[omitted] = None
                if omitted == 0:
                    expected[1] = None
                self.assertEqual(actual, tuple(expected))

    def test_local_strings_neither_fill_nor_conflict_with_project_inventory(self):
        strings = [((row,), dict(kind="datum", field="local_quantity", scope="string", subject=name,
                                condition="installed", value=quantity))
                   for row, name, quantity in ((2, "red", 12), (3, "blue", 15))]
        local = register("String,Modules\nred,12\nblue,15", "installer", strings)
        self.assertCountEqual([(fact.field, fact.scope, fact.applicability, fact.normalized) for fact in local.facts],
                              [("local_quantity", "string", "red", 12), ("local_quantity", "string", "blue", 15)])
        ledger, spec, policy = resolve(local)
        self.assertIsNone(spec)
        self.assertIn("total_quantity", ledger.gaps)
        self.assertTrue(any(hold.subject == "total_quantity" and "launch" in hold.prohibited_uses
                            for hold in policy.holds.holds))
        inventory = dict(kind="datum", field="total_quantity", scope="project", subject="works",
                         condition="installed", value=144)
        total = register("String,Modules,Total modules\nred,12,144\nblue,15,", "installer",
                         [*strings, ((2,), inventory)])
        ledger, _, _ = resolve(total)
        self.assertNotIn("total_quantity", ledger.gaps)
        self.assertFalse(ledger.conflicts)
        self.assertEqual([(fact.scope, fact.normalized) for fact in ledger.facts if fact.field == "total_quantity"],
                         [("project", 144)])

    def test_grid_approval_is_not_export_and_contradictory_caps_block_claims(self):
        batch = grid_register((("G1", 63, 27), ("G2", 63, 0)))
        ledger, spec, policy = resolve(batch)
        self.assertIsNone(spec)
        active = [fact for fact in ledger.facts if fact.fact_id in ledger.resolved_ids]
        self.assertEqual([(fact.field, fact.normalized, fact.unit) for fact in active], [("approved_capacity", 63, "kW")] * 2)
        limits = [fact for fact in batch.facts if fact.field == "export_limit"]
        self.assertCountEqual([fact.normalized for fact in limits], [27, 0])
        self.assertEqual({conflict.code for conflict in ledger.conflicts}, {"equivalent", "grid_authority"})
        conflict = next(item for item in ledger.conflicts if item.code == "grid_authority")
        self.assertCountEqual(conflict.candidate_ids, [fact.fact_id for fact in limits])
        hold = next(item for item in policy.holds.holds if item.subject == conflict.conflict_id)
        self.assertEqual(hold.code, "grid_authority")
        self.assertCountEqual(hold.prohibited_uses, ("launch", "compare", "recommend", "construct", "quote"))

    def test_explicit_revision_not_sort_order_controls_blank_export_limit(self):
        old = grid_register((("G1", 61, 27),), "issue-9")
        new = grid_register((("G2", 63, None),), "issue-10")
        combined = domain.ExtractionBatch(old.sources + new.sources, old.facts + new.facts)
        current, _, _ = resolve(combined, "issue-10")
        self.assertEqual(current.sources, new.sources)
        self.assertEqual([(fact.field, fact.revision, fact.normalized) for fact in current.facts],
                         [("approved_capacity", "issue-10", 63)])
        self.assertTrue(set(current.resolved_ids).isdisjoint(fact.fact_id for fact in old.facts))
        prior, _, _ = resolve(combined, "issue-9")
        self.assertEqual([fact.normalized for fact in prior.facts if fact.field == "export_limit"], [27])
        with self.assertRaisesRegex(ValueError, "stale source"):
            resolve(combined, "unissued")


class PlantBindingTests(unittest.TestCase):
    def setUp(self):
        samples = {"PAN": plant.panel_sample("Mono361"), "OND": plant.inverter_sample("Grid20")}

        def decode(data, *, kind):
            sample = samples[kind]
            self.assertEqual(data, sample.data)
            return sample.snapshot

        decoder = patch("pvsyst_auto.native.codecs.decode_component", side_effect=decode)
        decoder.start()
        self.addCleanup(decoder.stop)

    def test_plant_binding_uses_structured_terms_and_reviews_the_exact_target(self):
        uses = ("launch", "compare", "recommend")
        terms = dict(granted_uses=uses, start_limit=1)
        targets = set()
        for approval in ("Order 25A", "\u4e1a\u4e3b\u6279\u590d 25A"):
            with self.subTest(approval=approval):
                docs = plant.documents(authorization=approval)
                read = inspect_documents("works", docs)
                self.assertFalse(read.grants)
                payload = plant.bind_payload(read, **terms)
                self.assertEqual(payload["version"], "bind.v1")
                bound = bind_submission(read, payload)
                self.assertEqual(bound.intake_state, "ready")
                grant, = bound.ledger.active_grants
                self.assertEqual((grant.purpose, grant.granted_uses, grant.start_limit), ("as_built", uses, 1))
                self.assertEqual(bound.block_texts[grant.anchors[0].block_id], approval)
                review = plant.review_payload(bound, uses=("recommend",))
                self.assertEqual((review["version"], review["target_sha256"]), ("review.v1", bound.review_target))
                self.assertNotIn("trusted", review)
                reviewed = apply_review(bound, review, trusted=True, reviewer_id="engineer-1")
                self.assertEqual(reviewed.reviewed_uses, ("recommend",))
                targets.add(bound.review_target)
        self.assertEqual(len(targets), 2)

    def test_review_preserves_roof_restrictions_and_complete_documentary_coverage(self):
        options = dict(roof=True, sensitivity=True)
        sources = plant.documents(**options)
        bound = plant.bound_inspection("works", sources, **options)
        reviewed = plant.bound_inspection("works", sources[::-1], reviewed=True, reviewer_id="engineer-2", **options)
        self.assertEqual((reviewed.site().offset, reviewed.site().country), (-420, "US"))
        self.assertEqual((bound.intake_state, bound.assurance_level), ("ready", "operator_interpreted"))
        self.assertEqual(reviewed.assurance_level, "independently_reviewed")
        self.assertEqual(reviewed.reviews[0].reviewer_id, "engineer-2")
        self.assertEqual(reviewed.review_target, bound.review_target)
        self.assertNotEqual(reviewed.evidence_id, bound.evidence_id)
        self.assertEqual(reviewed.holds, bound.holds)
        self.assertFalse(reviewed.holds.prohibits("launch"))
        for use in ("construct", "quote", "recommend"):
            self.assertTrue(reviewed.holds.prohibits(use))
        self.assertEqual({b.block_id for b in bound.blocks}, {d.block_id for d in bound.dispositions})
        self.assertEqual(bound.coverage_summary()["unresolved"], 0)
        for claim in bound.bound_claims:
            for anchor in claim.anchors:
                block = bound.blocks[anchor.block_id - 1]
                self.assertTrue(anchor.whole_block)
                self.assertEqual((anchor.source_id, anchor.quote_sha256), (block.source_id, block.content_sha256))

    def test_comparison_cites_the_common_survey_and_only_adjusts_the_challenger(self):
        scope = "works"
        sources = plant.comparison_documents(scope, None)
        read = inspect_documents(scope, sources)
        payload = plant.comparison_bind_payload(read, scope, None)
        bound = bind_submission(read, payload)
        self.assertEqual(bound.intake_state, "ready")
        grant, = bound.ledger.active_grants
        self.assertEqual((grant.candidates, grant.reference_candidate, grant.start_limit, grant.objective),
                         (("candidate-1", "candidate-2"), "candidate-1", 2, "E_Grid"))
        keep, change = bound.deltas
        self.assertEqual((keep.candidate_id, keep.operations), ("candidate-1", (domain.DeltaOp("keep", "South"),)))
        self.assertEqual((change.base_type, change.base_ref, change.candidate_id), ("option", "candidate-1", "candidate-2"))
        self.assertEqual(change.operations, (domain.DeltaOp("adjust", "South", "wiring_loss", 0.015, 0.04, "fraction"),
                                             domain.DeltaOp("adjust", "South", "tilt_deg", 18, 8, "deg")))
        self.assertEqual(bound.register(False, candidate_id="candidate-1"), bound.register(False, candidate_id="candidate-2"))
        self.assertEqual({band.direction: band.rate for band in bound.tariffs}, {"export": 0.08, "import": 0.18})
        with self.assertRaisesRegex(ValueError, "scope"):
            plant.comparison_bind_payload(read, "elsewhere", None)

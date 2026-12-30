import json
import math
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import PurePath

import pvsyst_auto.domain as domain
from pvsyst_auto.domain.values import _convert


class DomainRecords(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clear = domain.HoldSet(())
        cls.topology = domain.Topology("array", (domain.StringAssignment("east", "deck", "M", 12, "inv", 1),))
        cls.source = domain.Source("register", "rev-a", "a" * 64, "b" * 64)
        cls.ledger = cls.make_ledger()
        cls.spec = domain.ProjectSpec(
            cls.ledger, "fixed_ground", domain.PhysicalIntent("farm", "site", "e" * 64, 12, "total", True),
            (domain.Plane("deck", 15, 0, 12, "survey"),),
            (domain.Equipment("module", "M", "c" * 64, "module"),
             domain.Equipment("inverter", "I", "d" * 64, "inverter")),
            domain.ProposedWiring(cls.topology, ("owner",), None), None, cls.clear,
        )
        cls.model = domain.ModelPlan(
            cls.spec, (domain.Inverter("inv", "I", 2),), (domain.Loss("dc_wiring", 0.01),),
            ("E_Grid", "WindVel"), (domain.Finding("pass", "layout", ("survey",), "fits"),), cls.clear,
        )
        cls.execution = cls.make_execution()
        cls.receipt = cls.make_receipt()
        cls.policy = domain.ConstraintPolicy(
            cls.ledger, ("geometry",), (domain.AuthorizedChange("losses", "owner", "d" * 64),),
            ("native_readback",), 3, ("base", "alt"), None, cls.clear,
            granted_uses=("launch", "compare", "recommend", "construct", "quote"),
            accountable_uses=("construct", "quote"),
        )
        alternate = replace(cls.model, losses=(domain.Loss("dc_wiring", 0.02),))
        cls.alt_plan = replace(cls.execution, model=alternate, materialization_sha256="f" * 64)
        cls.alt_receipt = cls.for_execution(cls.alt_plan, "second")
        cls.plan = domain.StudyPlan(
            cls.receipt.original_request_sha256, cls.policy,
            (domain.CandidatePlan("base", cls.execution), domain.CandidatePlan("alt", cls.alt_plan)),
            "owner", None,
        )
        cls.bindings = (domain.ReceiptBinding("base", cls.receipt), domain.ReceiptBinding("alt", cls.alt_receipt))
        cls.decision = domain.Adjudication(
            cls.plan, cls.bindings, (), domain.Recommended("base", "campus", 4, holds=cls.clear), 1,
            ("compare", "recommend", "construct", "quote"), cls.clear,
        )
        cls.artifact = domain.StudyArtifact(
            domain.SealedRequest(cls.plan.physical_request_sha256, cls.ledger.evidence_id, None, None),
            cls.plan.plan_sha256, cls.decision, (domain.Asset("register", cls.source.sha256, "evidence"),),
        )

    @classmethod
    def make_ledger(cls):
        rows = (
            ("site", "site", "farm", "project", "campus", "declared"),
            ("total", "total_quantity", 12, "project", "campus", "declared"),
            ("module", "equipment", "M", "module", "M", "declared"),
            ("inverter", "equipment", "I", "inverter", "I", "declared"),
            ("survey", "geometry", "deck-survey", "plane", "deck", "declared"),
            ("section", "roof_section", "section-a", "plane", "deck", "installed"),
            ("study", "study_only_authority", "preview", "plane", "deck", "study_only"),
            ("owner", "authorization", "permit", "project", "campus", "approved"),
            ("other", "authorization", "permit", "project", "campus", "approved"),
            ("basis", "zero_loss_comparison_basis", "yield", "project", "campus", "approved"),
            ("wires", "installed_wiring", cls.topology.topology_id, "project", "campus", "installed"),
        )
        facts = tuple(domain.CandidateFact(
            key, "sheet:" + key, "register", "rev-a", field, str(value), value,
            domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
        ) for key, field, value, scope, subject, condition in rows)
        return domain.EvidenceLedger(
            (cls.source,), facts, "design", "campus", ("owner", "other", "study", "basis"),
            tuple(fact.fact_id for fact in facts), (), (), (), (), ("extracted",), cls.clear,
        )

    @classmethod
    def make_execution(cls):
        roles = ("PRJ", "variant", "SIT", "MET", "scene", "SFI", "PAN", "OND", "transitive")
        hashes = {"PAN": "c" * 64, "OND": "d" * 64, "MET": "e" * 64}
        dependencies = tuple(domain.Dependency(role, role, hashes.get(role, "f" * 64), True) for role in roles)
        output = domain.OutputContract(
            "e" * 64, ("WindVel", "E_Grid", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim"),
            "gregorian", 0, 3600, 2, True,
        )
        return domain.NativeExecutionPlan(cls.model, dependencies, "0" * 64, domain.Runtime("1" * 64, 1), output)

    @classmethod
    def make_receipt(cls):
        output = cls.execution.output
        rows = (("WindVel", "m/s", (1, 2)), ("E_Grid", "kWh", (4, 4)), ("EArray", "kWh", (5, 5)),
                ("IL_Imax", "kWh", (0, 0)), ("IL_Pmax", "kWh", (0, 1)), ("EGrdLim", "kWh", (0, 3)))
        series = tuple(domain.IntervalSeries(key, unit, (0, 3600), values) for key, unit, values in rows)
        totals = (domain.LossObservation("IL_Imax", 0, 10), domain.LossObservation("IL_Pmax", 1, 10))
        readback = domain.IntervalReadback(output.source_sha256, output.sfi_variables, "gregorian", series, totals)
        saved = domain.SavedModel(cls.topology, cls.model.inverters, cls.model.losses, cls.model.model_id, "3" * 64)
        findings = tuple(domain.VerificationFinding(check, "a" * 64, "verified")
                         for check in ("saved_model", "dependencies", "intervals"))
        return domain.NativeReceipt(
            cls.execution, "4" * 64, "5" * 64, (domain.Attempt("first", "success", "6" * 64),),
            "7" * 64, saved, readback, findings, cls.clear,
        )

    @classmethod
    def for_execution(cls, plan, launch):
        saved = replace(cls.receipt.saved_model, model_id=plan.model.model_id, losses=plan.model.losses)
        attempt = replace(cls.receipt.attempts[0], launch_id=launch)
        return replace(cls.receipt, execution=plan, saved_model=saved, attempts=(attempt,), holds=plan.model.holds)

    def test_export_limit_checks_every_signed_interval_at_receipt_construction(self):
        for limit in (0, 4):
            citation = domain.CandidateFact("cap", "permit:2", "register", "rev-a", "export_limit",
                                            f"{limit} kW", limit, "kW", "meter", "approved", "campus", "project")
            ledger = replace(self.ledger, facts=self.ledger.facts + (citation,),
                             resolved_ids=self.ledger.resolved_ids + ("cap",))
            intent = replace(self.spec.intent, export_limit_kw=limit, export_fact_id="cap")
            model = replace(self.model, spec=replace(self.spec, ledger=ledger, intent=intent))
            for step in (900, 3600):
                output = replace(self.execution.output, cadence_seconds=step)
                execution = replace(self.execution, output=output, model=model)
                saved = replace(self.receipt.saved_model, model_id=model.model_id)
                series = tuple(replace(item, timestamps_utc=(0, step)) for item in self.receipt.readback.series)
                for extra in (0, 0.002):
                    values = (-2, limit * step / 3600 + extra)
                    samples = tuple(replace(item, samples=values) if item.variable == "E_Grid" else item
                                    for item in series)
                    observed = replace(self.receipt.readback, series=samples)
                    if extra:
                        with self.assertRaisesRegex(ValueError, "grid export limit"):
                            replace(self.receipt, execution=execution, saved_model=saved, readback=observed)
                    else:
                        replace(self.receipt, execution=execution, saved_model=saved, readback=observed)

    def test_unapproved_and_missing_investment_metrics_are_not_recommendations(self):
        prices = tuple(domain.Settlement(binding.receipt.run_id, "1" * 64, 502, "USD") for binding in self.bindings)
        enriched = tuple(replace(price, incremental_npv_minor=1200) for price in prices)
        with self.assertRaisesRegex(ValueError, "unapproved NPV"):
            replace(self.decision, settlement=enriched)
        with self.assertRaisesRegex(ValueError, "requires settlement"):
            replace(self.policy, required_evidence=("native_readback", "incremental_npv"))
        policy = replace(self.policy, required_evidence=("native_readback", "settlement", "incremental_npv"))
        plan = replace(self.plan, policy=policy)
        with self.assertRaisesRegex(ValueError, "unverified feasible challenger"):
            replace(self.decision, plan=plan, settlement=(enriched[0], prices[1]))

    def test_seven_wire_roots_round_trip_frozen_and_schema_checked(self):
        records = (self.ledger, self.spec, self.policy, self.model, self.receipt, self.decision, self.artifact)
        self.assertEqual(tuple(map(type, records)), domain.RECORD_TYPES)
        for record in records:
            with self.subTest(record=type(record).__name__):
                payload = domain.encode_record(record)
                restored = domain.decode_record(payload)
                self.assertEqual(restored, record)
                self.assertEqual(hash(restored), hash(record))
                self.assertEqual(domain.encode_record(restored), payload)
                with self.assertRaises(FrozenInstanceError):
                    record.schema_version = 2
                with self.assertRaises(ValueError):
                    replace(record, schema_version=True)
                with self.assertRaises(ValueError):
                    domain.decode_record(payload.replace(b'"schema_version":1', b'"schema_version":2', 1))
        with self.assertRaises(ValueError):
            domain.encode_record(self.execution)

    def test_original_schema_one_has_no_implicit_rights_and_rejects_partial_extensions(self):
        data = json.loads(domain.encode_record(self.policy))
        for record, fields in ((data, domain.ConstraintPolicy.wire_defaults),
                               (data["ledger"], domain.EvidenceLedger.wire_defaults)):
            for name in fields:
                del record[name]
        original = domain.decode_record(json.dumps(data).encode())
        self.assertEqual(original, replace(self.policy, granted_uses=(), accountable_uses=()))
        self.assertEqual(original.ledger.assurance_level, "machine_structured")
        with self.assertRaises(ValueError):
            replace(self.decision, plan=replace(self.plan, policy=original))
        data["granted_uses"] = ["construct"]
        with self.assertRaisesRegex(ValueError, "wrong record fields"):
            domain.decode_record(json.dumps(data).encode())

    def test_wire_rejects_ambiguous_and_unknown_data(self):
        for payload in (b'{"type":"Other"}', b'{"type":"Adjudication","type":"StudyArtifact"}', b'[]'):
            with self.assertRaises(ValueError):
                domain.decode_record(payload)
        data = json.loads(domain.encode_record(self.decision))
        for invalid in ({"type": "Estimate"}, {"type": "Withheld", "selected_id": "alt"}, None):
            data["outcome"] = invalid
            with self.assertRaises(ValueError):
                domain.decode_record(json.dumps(data).encode())
        data.pop("holds")
        with self.assertRaises(ValueError):
            domain.decode_record(json.dumps(data).encode())

    def test_deep_immutability_and_strict_scalar_types(self):
        class MutableString(str):
            pass

        for bad in ([], ([],), (self.source,), (PurePath("fixture"),), (MutableString("key"),), ({},)):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                replace(self.ledger, diagnostics=bad)
        for bad in (float("nan"), float("inf"), float("-inf"), True, "0"):
            with self.assertRaises(ValueError):
                replace(self.spec.planes[0], tilt_deg=bad)
        with self.assertRaises(ValueError):
            replace(self.spec, parent={})
        with self.assertRaises(ValueError):
            replace(self.ledger, facts=self.ledger.facts + (self.ledger.facts[0],))
        with self.assertRaises(ValueError):
            replace(self.source, source_id="../outside")
        with self.assertRaises(ValueError):
            replace(self.source, sha256="not-a-digest")
        with self.assertRaises(ValueError):
            replace(self.model, solver_version="current")

    def test_homogeneous_numeric_tuples_match_scalar_validation(self):
        samples = ((), (0,), (-0.0,), (1, -2, 3), (1.0, -1.25), (1, 2.5), (True,), (1, False),
                   (math.inf,), (-math.inf,), (math.nan,), (2**53,), (2**53 + 1,), (10**400,),
                   (None,), ("1",), ((1,),), [1, 2])
        for kind in (float, int):
            for decoding in (False, True):
                for sample in samples:
                    values = list(sample) if decoding else sample
                    with self.subTest(kind=kind, decoding=decoding, sample=sample):
                        self.assertScalarParity(kind, values, decoding)

    def assertScalarParity(self, kind, values, decoding):
        try:
            if type(values) is not (list if decoding else tuple):
                raise ValueError("expected immutable sequence")
            expected = tuple(_convert(kind, item, decoding) for item in values)
        except ValueError as error:
            with self.assertRaises(ValueError) as raised:
                _convert(tuple[kind, ...], values, decoding)
            self.assertEqual(raised.exception.args, error.args)
        else:
            actual = _convert(tuple[kind, ...], values, decoding)
            self.assertIs(type(actual), tuple)
            self.assertEqual(tuple(map(type, actual)), tuple(map(type, expected)))
            self.assertEqual(repr(actual), repr(expected))

    def test_numeric_series_normalize_zero_and_reject_invalid_samples(self):
        weather = domain.WeatherSeries("a" * 64, (0, 3600), 3600, (0.0, -0.0), (1.0, 2.0))
        self.assertEqual(weather.ghi_w_m2, (0.0, 0.0))
        self.assertEqual(math.copysign(1.0, weather.ghi_w_m2[1]), 1.0)
        self.assertEqual(domain.LoadSeries("b" * 64, (0, 3600), 3600, (1.0, 2.0)).timestamps_utc,
                         (0, 3600))
        for values in ((True, 1), (0, math.inf), (0, math.nan), (0, 2**53 + 1)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                domain.WeatherSeries("a" * 64, (0, 3600), 3600, values, (1.0, 2.0))
        for values in ((True, 1), (1.0, 2.0), [0, 3600]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                domain.LoadSeries("b" * 64, values, 3600, (1.0, 2.0))

    def test_registry_separates_units_conditions_and_scopes(self):
        registry = domain.FIELD_SPECS
        for left, right in (("operating_current", "short_circuit_current"), ("mppt_count", "terminal_count"),
                            ("approved_capacity", "export_limit"), ("local_quantity", "total_quantity")):
            self.assertNotEqual(registry[left].aliases, registry[right].aliases)
            self.assertNotEqual(registry[left], registry[right])
        with self.assertRaises(TypeError):
            registry["replacement"] = registry["export_limit"]
        current = domain.CandidateFact("amps", "sheet:2", "register", "rev-a", "operating_current", "5 A",
                                       5, "A", "M", "operating", "M", "module")
        self.assertEqual(domain.fingerprint("fact", current), domain.fingerprint("fact", replace(current, normalized=5.0)))
        self.assertEqual(domain.fingerprint("zero", -0.0), domain.fingerprint("zero", 0.0))
        for change in ({"unit": "kW"}, {"field": "short_circuit_current"}, {"scope": "project"},
                       {"normalized": -1}, {"normalized": True}, {"normalized": 10**400}, {"field": "unknown"}):
            with self.assertRaises(ValueError):
                replace(current, **change)

    def test_source_selection_staleness_and_derivations(self):
        domain.EvidenceInput((self.source,), None).validate(self.ledger, self.ledger.sources)
        evidence = domain.EvidenceInput((), self.ledger.evidence_id)
        evidence.validate(self.ledger, self.ledger.sources)
        with self.assertRaises(ValueError):
            evidence.validate(self.ledger, (replace(self.source, sha256="f" * 64),))
        with self.assertRaises(ValueError):
            replace(evidence, evidence_id="f" * 64).validate(self.ledger, self.ledger.sources)
        for sources, reference in (((), None), ((self.source,), self.ledger.evidence_id)):
            with self.assertRaises(ValueError):
                domain.EvidenceInput(sources, reference)
        with self.assertRaises(ValueError):
            replace(self.ledger, sources=(replace(self.source, revision="rev-b"),))
        edge = domain.Derivation("total", ("wires",), "sum")
        ledger = replace(self.ledger, derivations=(edge,))
        self.assertNotEqual(self.ledger.evidence_id, ledger.evidence_id)
        for key in ("absent", "total"):
            with self.assertRaises(ValueError):
                replace(self.ledger, derivations=(replace(edge, input_ids=(key,)),))

    def test_arbitration_and_supersession_do_not_rewrite_evidence(self):
        survey = self.ledger.cite("survey", "geometry")
        alternate = replace(survey, fact_id="new", normalized="updated", locator="sheet:new")
        conflict = domain.ConflictRecord("layout", "selectable", ("survey", "new"), ("launch",), "cite owner")
        original = domain.EvidenceChoice("first", "layout", "survey", "plane", "owner", "use survey")
        ledger = replace(self.ledger, facts=(*self.ledger.facts, alternate), conflicts=(conflict,), choices=(original,))
        revised = replace(original, decision_id="second", candidate_id="new", supersedes="first")
        changed = replace(ledger, choices=(original, revised),
                          resolved_ids=tuple("new" if key == "survey" else key for key in ledger.resolved_ids))
        self.assertEqual(changed.evidence_id, ledger.evidence_id)
        self.assertNotEqual(changed.ledger_id, ledger.ledger_id)
        for patch in ({"authority_id": "unknown"}, {"candidate_id": "total"}, {"scope": "project"},
                      {"supersedes": "absent"}):
            with self.assertRaises(ValueError):
                replace(ledger, choices=(replace(original, **patch),))
        for code in ("safety", "grid_authority", "installed_contradiction", "mandatory_readback",
                     "missing_identity", "missing_coverage", "incompatible_units"):
            with self.assertRaises(ValueError):
                replace(ledger, conflicts=(replace(conflict, code=code),))
        with self.assertRaises(ValueError):
            replace(ledger, choices=(), conflicts=())

    def test_equivalent_citations_and_nonwaivable_conflict_holds(self):
        with self.assertRaises(ValueError):
            replace(self.ledger, resolved_ids=tuple(key for key in self.ledger.resolved_ids if key != "other"),
                    authority_ids=("owner",))
        conflict = domain.ConflictRecord("hazard", "safety", ("survey",), ("launch",), "verify clearances")
        hold = domain.Hold("safety", "hazard", "plane", ("launch", "recommend"), ("survey",), conflict.remedy)
        ledger = replace(self.ledger, conflicts=(conflict,), holds=domain.HoldSet((hold,)),
                         resolved_ids=tuple(key for key in self.ledger.resolved_ids if key != "survey"))
        self.assertTrue(ledger.holds.prohibits("launch"))
        with self.assertRaises(ValueError):
            replace(ledger, holds=self.clear)

    def test_installed_wiring_is_not_a_proposal_or_a_mutable_parent(self):
        installed = domain.InstalledWiring(self.topology, ("wires",))
        original = replace(self.spec, ledger=replace(self.ledger, purpose="as_built"), wiring=installed)
        parent = domain.ParentLineage(original.spec_id, self.topology.topology_id)
        child = replace(self.topology, name="revised")
        proposed = domain.ProposedWiring(child, ("owner",), parent.topology_id)
        revision = replace(self.spec, ledger=replace(self.ledger, purpose="revision"), wiring=proposed, parent=parent)
        self.assertNotEqual(revision.spec_id, original.spec_id)
        self.assertEqual(original.wiring.topology, self.topology)
        for spec, wiring in ((original, proposed), (original, replace(installed, topology=child)),
                             (revision, installed), (revision, self.spec.wiring), (self.spec, installed),
                             (self.spec, replace(self.spec.wiring, authorization_ids=("study",)))):
            with self.assertRaises(ValueError):
                replace(spec, wiring=wiring)
        with self.assertRaises(ValueError):
            replace(proposed, topology=self.topology)
        with self.assertRaises(ValueError):
            replace(proposed, authorization_ids=())
        with self.assertRaises(ValueError):
            replace(revision, parent=None)

    def test_inventory_and_policy_are_checked_by_construction(self):
        for change in ({"module_count": 11}, {"mppt": 3}, {"plane_id": "west"},
                       {"module_model": "uncited"}, {"inverter_id": "unassigned"}):
            assignment = replace(self.topology.strings[0], **change)
            wiring = replace(self.spec.wiring, topology=replace(self.topology, strings=(assignment,)))
            with self.assertRaises(ValueError):
                replace(self.model, spec=replace(self.spec, wiring=wiring))
        for patch in ({"budget": -1}, {"locked_fields": ("losses",)}, {"required_evidence": ()},
                      {"allowed_candidates": ("base", "base")}, {"holds": None}):
            with self.assertRaises(ValueError):
                replace(self.policy, **patch)
        with self.assertRaises(ValueError):
            replace(self.spec, intent=replace(self.spec.intent, quantity_fact_id="module"))

    def test_output_drives_both_wind_sfi_and_readback(self):
        output = self.execution.output
        observed = self.receipt.readback
        self.assertEqual(output.sfi_variables.count("viWindVel"), 1)
        output.validate(observed)
        unmapped = replace(output, mapped_wind=False, required_variables=output.required_variables[1:])
        unmapped.validate(replace(observed, series=observed.series[1:], sfi_variables=unmapped.sfi_variables))
        self.assertNotIn("viWindVel", unmapped.sfi_variables)
        for patch in ({"mapped_wind": False}, {"required_variables": output.required_variables[1:]},
                      {"required_variables": (*output.required_variables, "WindVel")}, {"cadence_seconds": 0}):
            with self.assertRaises(ValueError):
                replace(output, **patch)
        with self.assertRaises(ValueError):
            replace(self.execution, output=unmapped)
        with self.assertRaises(ValueError):
            replace(observed, sfi_variables=(*observed.sfi_variables, "viWindVel"))
        for patch in ({"series": observed.series[1:]}, {"sfi_variables": observed.sfi_variables[1:]},
                      {"source_sha256": "f" * 64}, {"calendar": "no_leap"}):
            with self.assertRaises(ValueError):
                replace(self.receipt, readback=replace(observed, **patch))

    def test_wind_coverage_alignment_units_and_finite_samples(self):
        observed = self.receipt.readback
        for patch in ({"unit": "km/h"}, {"timestamps_utc": (1, 3601)}, {"timestamps_utc": (0, 0)},
                      {"samples": (1,), "timestamps_utc": (0,)}, {"samples": (1, float("nan"))},
                      {"samples": (-1, 2)}, {"samples": ([], 0)}, {"variable": "windvel"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                wind = replace(observed.series[0], **patch)
                replace(self.receipt, readback=replace(observed, series=(wind, *observed.series[1:])))

    def test_observed_zero_is_not_missing_inconsistent_or_grid_limiting(self):
        observed = self.receipt.readback
        self.assertTrue(self.receipt.observed_loss("IL_Imax").observed_zero)
        self.assertFalse(self.receipt.observed_loss("IL_Pmax").observed_zero)
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            self.receipt.observed_loss("EGrdLim")
        for patch in ({"series": observed.series[:3] + observed.series[4:]},
                      {"sfi_variables": observed.sfi_variables[:3] + observed.sfi_variables[4:]},
                      {"loss_totals": observed.loss_totals[1:]}):
            with self.assertRaisesRegex(ValueError, "required_channel_missing"):
                replace(self.receipt, readback=replace(observed, **patch))
        for loss, denominator in ((-1, 10), (0, 0), (0, -1), (11, 10), (1, 10), (0, 9)):
            with self.assertRaisesRegex(ValueError, "inconsistent_results"):
                values = domain.LossObservation("IL_Imax", loss, denominator), observed.loss_totals[1]
                replace(self.receipt, readback=replace(observed, loss_totals=values))
        with self.assertRaises(ValueError):
            domain.LossObservation("EGrdLim", 0, 10)

    def test_loss_claim_requires_positive_baseline_or_prior_independent_authority(self):
        baseline = self.for_execution(self.execution, "baseline")
        policy = replace(self.policy, required_evidence=("native_readback", "IL_Imax"))
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            replace(self.plan, policy=policy)
        with self.assertRaisesRegex(ValueError, "baseline_loss_not_observed"):
            replace(self.plan, policy=policy, baseline=baseline)
        positive = replace(policy, required_evidence=("native_readback", "IL_Pmax"))
        plan = replace(self.plan, policy=positive, baseline=baseline)
        self.assertEqual(replace(self.decision, plan=plan).budget_used, 3)
        basis = domain.ZeroLossBasis("basis", "compare energy yield independently of clipping")
        independent = replace(policy, zero_loss_comparison_basis=basis)
        approved = replace(self.plan, policy=independent, baseline=baseline)
        self.assertNotEqual(approved.plan_sha256, plan.plan_sha256)
        self.assertTrue(approved.baseline.observed_loss("IL_Imax").observed_zero)
        for citation in ("absent", "owner", "study"):
            with self.assertRaises(ValueError):
                replace(policy, zero_loss_comparison_basis=replace(basis, authority_id=citation))
        derived = replace(self.ledger, derivations=(domain.Derivation("basis", ("total",), "inferred"),))
        with self.assertRaises(ValueError):
            replace(independent, ledger=derived)

    def test_receipt_binds_dependencies_journal_and_actual_saved_state(self):
        dependencies = self.execution.dependencies
        for index in range(8):
            with self.assertRaises(ValueError):
                replace(self.execution, dependencies=dependencies[:index] + dependencies[index + 1:])
        stale = replace(dependencies[3], sha256="9" * 64)
        with self.assertRaises(ValueError):
            replace(self.execution, dependencies=(*dependencies[:3], stale, *dependencies[4:]))
        with self.assertRaises(ValueError):
            replace(self.receipt, saved_model=replace(self.receipt.saved_model, losses=()))
        with self.assertRaises(ValueError):
            replace(self.receipt, findings=self.receipt.findings[1:])
        success = self.receipt.attempts[0]
        timeout = replace(success, launch_id="timed-out", status="timeout")
        pre_start = replace(success, launch_id="not-started", status="pre_start_failure")
        retried = replace(self.receipt, attempts=(pre_start, timeout, success))
        self.assertNotEqual(self.receipt.run_id, retried.run_id)
        bound = replace(self.bindings[0], receipt=retried)
        self.assertEqual(replace(self.decision, receipts=(bound, self.bindings[1])).budget_used, 3)
        for attempts in ((), (timeout,), (success, success), (success, timeout)):
            with self.assertRaises(ValueError):
                replace(self.receipt, attempts=attempts)

    def test_hold_union_is_monotone_canonical_and_closed(self):
        quote = domain.Hold("quotation_restricted", "offer", "commercial", ("quote",), ("owner",), "price offer")
        build = domain.Hold("construction_restricted", "deck", "plane", ("construct",), ("survey",), "sign off")
        holds = domain.HoldSet((build, quote, build))
        self.assertEqual(holds, domain.HoldSet((quote,)) | domain.HoldSet((build,)))
        self.assertEqual(holds | holds, holds)
        self.assertTrue(holds.prohibits("construct"))
        self.assertFalse(holds.prohibits("recommend"))
        for patch in ({"code": "unknown"}, {"prohibited_uses": ()}, {"prohibited_uses": ("approve",)},
                      {"prohibited_uses": ("construct",)}, {"evidence_ids": ()}, {"remedy": " "}):
            with self.assertRaises(ValueError):
                replace(quote, **patch)
        with self.assertRaises(ValueError):
            holds.prohibits("unrecognized")
        with self.assertRaises(ValueError):
            domain.HoldSet((quote, (build,)))

    def test_roof_sections_or_cited_study_authority_before_launch(self):
        deck = self.spec.planes[0]
        documented = replace(self.spec, family="ci_roof", planes=(replace(deck, roof_authority_id="section"),))
        replace(self.execution, model=replace(self.model, spec=documented))
        with self.assertRaisesRegex(ValueError, "roof_authority_missing"):
            replace(self.spec, family="ci_roof")
        hold = domain.Hold("roof_authority_missing", "deck", "plane", ("launch",), ("survey",), "document deck")
        blocked = replace(self.spec, family="ci_roof", holds=domain.HoldSet((hold,)))
        with self.assertRaisesRegex(ValueError, "launch prohibited"):
            replace(self.execution, model=replace(self.model, spec=blocked, holds=blocked.holds))
        with self.assertRaises(ValueError):
            replace(documented, planes=(replace(deck, roof_authority_id="owner"),))
        with self.assertRaises(ValueError):
            replace(documented, planes=(replace(deck, roof_authority_id="study"),))

    def test_sensitivity_only_on_a_feasible_challenger_survives_reuse_and_sealing(self):
        hold = domain.Hold("sensitivity_only", "deck", "plane", ("recommend", "construct", "quote"),
                           ("study",), "document selected roof section")
        with self.assertRaises(ValueError):
            replace(hold, prohibited_uses=("recommend",))
        restrictions = domain.HoldSet((hold,))
        deck = replace(self.spec.planes[0], roof_authority_id="study")
        spec = replace(self.spec, family="ci_roof", planes=(deck,), holds=restrictions)
        with self.assertRaises(ValueError):
            replace(self.model, spec=spec)
        model = replace(self.model, spec=spec, holds=restrictions)
        execution = replace(self.execution, model=model)
        receipt = self.for_execution(execution, "sensitivity")
        with self.assertRaises(ValueError):
            replace(receipt, holds=self.clear)
        documented = replace(self.spec, family="ci_roof", planes=(replace(deck, roof_authority_id="section"),))
        base = replace(self.execution, model=replace(self.model, spec=documented))
        plan = replace(self.plan, candidates=(domain.CandidatePlan("base", base), domain.CandidatePlan("alt", execution)))
        bindings = (domain.ReceiptBinding("base", self.for_execution(base, "documented")),
                    domain.ReceiptBinding("alt", receipt))
        with self.assertRaises(ValueError):
            replace(self.decision, plan=plan, receipts=bindings)
        with self.assertRaises(ValueError):
            replace(self.decision, plan=plan, receipts=bindings, holds=restrictions, permitted_uses=("recommend",))
        withheld = replace(self.decision, plan=plan, receipts=bindings, holds=restrictions,
                           outcome=domain.Withheld(("roof_section",)), permitted_uses=("compare",))
        study = replace(self.artifact, plan_sha256=plan.plan_sha256, adjudication=withheld)
        restored = domain.decode_record(domain.encode_record(study))
        self.assertEqual(restored.adjudication.holds, restrictions)
        self.assertEqual(restored.adjudication.receipts[1].receipt.readback, receipt.readback)
        self.assertFalse(hasattr(restored.adjudication.outcome, "selected_id"))

    def test_construction_and_quote_holds_are_independent_of_recommendation(self):
        for code, prohibited, allowed in (("construction_restricted", "construct", "quote"),
                                          ("quotation_restricted", "quote", "construct")):
            hold = domain.Hold(code, "campus", "project", (prohibited,), ("owner",), "seek sign-off")
            restrictions = domain.HoldSet((hold,))
            receipt = replace(self.receipt, holds=restrictions)
            bindings = domain.ReceiptBinding("base", receipt), self.bindings[1]
            with self.assertRaisesRegex(ValueError, "discarded hold"):
                replace(self.decision, receipts=bindings)
            with self.assertRaisesRegex(ValueError, "prohibited use"):
                replace(self.decision, receipts=bindings, holds=restrictions)
            with self.assertRaisesRegex(ValueError, "recommendation hold mismatch"):
                replace(self.decision, receipts=bindings, holds=restrictions,
                        permitted_uses=("compare", "recommend", allowed))
            decision = replace(self.decision, receipts=bindings, holds=restrictions,
                               outcome=replace(self.decision.outcome, holds=restrictions),
                               permitted_uses=("compare", "recommend", allowed))
            self.assertEqual(decision.outcome.selected_id, "base")
        finding = replace(self.model.findings[0], status="review")
        reviewed = replace(self.model, findings=(*self.model.findings, finding))
        self.assertTrue(reviewed.feasible)

    def test_only_recommended_selects_and_missing_verification_cannot_win(self):
        needs = domain.NeedsVerification(("alt",), 2)
        missing = replace(self.decision, outcome=needs, receipts=self.bindings[:1], permitted_uses=("compare",))
        tied = replace(self.decision, outcome=domain.Tie(("base", "alt"), 1), permitted_uses=("compare",))
        withheld = replace(missing, outcome=domain.Withheld(("native_readback",)))
        for decision in (missing, tied, withheld):
            self.assertFalse(hasattr(decision.outcome, "selected_id"))
            with self.assertRaises(ValueError):
                replace(decision, permitted_uses=("recommend",))
        for patch in ({"selected_id": "outside"}, {"scope": "other"}, {"margin": 1}):
            with self.assertRaises(ValueError):
                replace(self.decision, outcome=replace(self.decision.outcome, **patch))
        with self.assertRaises(ValueError):
            replace(self.decision, receipts=self.bindings[:1])
        with self.assertRaises(ValueError):
            replace(missing, outcome=replace(needs, remaining_budget=1))
        with self.assertRaises(ValueError):
            replace(tied, outcome=domain.Tie(("base", "outside"), 1))
        with self.assertRaises(ValueError):
            replace(withheld, holds=None)

    def test_no_screened_run_or_infeasible_launch_and_no_unauthorized_subset(self):
        with self.assertRaises(ValueError):
            replace(self.plan, candidates=self.plan.candidates[:1])
        screened = domain.CandidatePlan("alt", self.alt_plan.model)
        shortlist = replace(self.plan, candidates=(self.plan.candidates[0], screened))
        with self.assertRaises(ValueError):
            replace(self.decision, plan=shortlist)
        with self.assertRaises(ValueError):
            replace(self.decision, plan=shortlist, receipts=self.bindings[:1])
        blocked = domain.Hold("hard_infeasible", "layout", "plane", ("launch",), ("survey",), "change layout")
        failed = replace(self.model.findings[0], status="hard_infeasible", detail="over capacity")
        impossible = replace(self.alt_plan.model, findings=(failed,), holds=domain.HoldSet((blocked,)))
        with self.assertRaises(ValueError):
            replace(self.execution, model=impossible)
        plan = replace(shortlist, candidates=(self.plan.candidates[0], domain.CandidatePlan("alt", impossible)))
        decision = replace(self.decision, plan=plan, receipts=self.bindings[:1])
        self.assertEqual(decision.outcome.selected_id, "base")
        with self.assertRaises(ValueError):
            replace(decision, receipts=self.bindings)

    def test_exhausted_budget_with_missing_proof_requires_withholding(self):
        plan = replace(self.plan, policy=replace(self.policy, budget=1))
        with self.assertRaises(ValueError):
            replace(self.decision, plan=plan)
        with self.assertRaises(ValueError):
            domain.NeedsVerification(("alt",), 0)
        withheld = replace(self.decision, plan=plan, receipts=self.bindings[:1],
                           outcome=domain.Withheld(("budget",)), permitted_uses=("compare",))
        self.assertEqual(withheld.budget_used, 1)
        with self.assertRaises(ValueError):
            replace(withheld, outcome=domain.NeedsVerification(("alt",), 1))

    def test_identity_partitions_and_stale_approval(self):
        source = replace(self.source, parser_version="1.0.1")
        self.assertNotEqual(replace(self.ledger, sources=(source,)).evidence_id, self.ledger.evidence_id)
        rules = replace(self.ledger, rules_version="1.1.0")
        self.assertEqual(rules.evidence_id, self.ledger.evidence_id)
        self.assertNotEqual(rules.ledger_id, self.ledger.ledger_id)
        self.assertNotEqual(replace(self.model, solver_version="2.0.0").model_id, self.model.model_id)
        for execution in (replace(self.execution, compiler_version="1.2.0"),
                          replace(self.execution, runtime=domain.Runtime("2" * 64, 1)),
                          replace(self.execution, output=replace(self.execution.output, output_version="1.0.1"))):
            self.assertNotEqual(replace(self.receipt, execution=execution).run_id, self.receipt.run_id)
        changed = replace(self.plan, authority_id="other")
        self.assertNotEqual(changed.plan_sha256, self.plan.plan_sha256)
        with self.assertRaisesRegex(ValueError, "stale approval"):
            replace(self.artifact, adjudication=replace(self.decision, plan=changed))
        with self.assertRaisesRegex(ValueError, "stale evidence"):
            replace(self.artifact, request=replace(self.artifact.request, evidence_id="8" * 64))
        self.assertNotEqual(domain.fingerprint("run", "same"), domain.fingerprint("model", "same"))

    def test_tariff_only_changes_study_not_physical_identity(self):
        studies = []
        for tariff in ("8" * 64, "9" * 64):
            request = replace(self.artifact.request, tariff_sha256=tariff)
            prices = tuple(domain.Settlement(binding.receipt.run_id, tariff, 100, "EUR") for binding in self.bindings)
            decision = replace(self.decision, settlement=prices)
            studies.append(replace(self.artifact, request=request, adjudication=decision))
        first, second = studies
        self.assertNotEqual(first.study_id, second.study_id)
        self.assertEqual(first.plan_sha256, second.plan_sha256)
        for left, right in zip(first.adjudication.receipts, second.adjudication.receipts):
            self.assertEqual(left.receipt.run_id, right.receipt.run_id)
            self.assertEqual(left.receipt.execution.model.model_id, right.receipt.execution.model.model_id)
        with self.assertRaises(ValueError):
            replace(first, request=second.request)
        priced = replace(self.policy, required_evidence=("native_readback", "settlement"))
        with self.assertRaises(ValueError):
            replace(self.decision, plan=replace(self.plan, policy=priced))

    def test_physical_locks_and_receipt_binding_are_not_advisory(self):
        policy = replace(self.policy, changes=(), locked_fields=("losses",))
        with self.assertRaisesRegex(ValueError, "locked physical input"):
            replace(self.plan, policy=policy)
        with self.assertRaisesRegex(ValueError, "design must acquire"):
            replace(self.plan, baseline=replace(self.receipt, original_request_sha256="f" * 64))
        with self.assertRaisesRegex(ValueError, "wrong native execution"):
            replace(self.decision, receipts=(replace(self.bindings[0], receipt=self.alt_receipt), self.bindings[1]))
        with self.assertRaisesRegex(ValueError, "wrong request"):
            replace(self.decision, plan=replace(self.plan, physical_request_sha256="f" * 64))
        with self.assertRaises(ValueError):
            replace(self.plan, policy=replace(self.policy, ledger=replace(self.ledger, scope="other")))

    def test_verified_revision_baseline_matches_parent_project_variant_and_coverage(self):
        parent = domain.ParentLineage(self.spec.spec_id, self.topology.topology_id)
        ledger = replace(self.ledger, purpose="revision")
        wiring = domain.ProposedWiring(replace(self.topology, name="child"), ("owner",), parent.topology_id)
        revised = replace(self.spec, parent=parent, wiring=wiring, ledger=ledger)
        execution = replace(self.execution, model=replace(self.model, spec=revised))
        change = domain.AuthorizedChange("wiring", "owner", wiring.topology.topology_id)
        policy = replace(self.policy, ledger=ledger, changes=(change,), allowed_candidates=("child",))
        plan = domain.StudyPlan("9" * 64, policy, (domain.CandidatePlan("child", execution),), "owner", self.receipt)
        self.assertEqual(plan.baseline.run_id, self.receipt.run_id)
        with self.assertRaisesRegex(ValueError, "unauthorized revision"):
            replace(plan, policy=replace(policy, changes=()))
        different = replace(execution, output=replace(execution.output, start_utc=3600))
        with self.assertRaisesRegex(ValueError, "baseline coverage mismatch"):
            replace(plan, candidates=(domain.CandidatePlan("child", different),))
        for role in ("PRJ", "variant"):
            files = tuple(replace(item, sha256="0" * 64) if item.role == role else item
                          for item in execution.dependencies)
            different = replace(execution, dependencies=files)
            with self.assertRaisesRegex(ValueError, "baseline project or variant mismatch"):
                replace(plan, candidates=(domain.CandidatePlan("child", different),))

    def test_commercial_gap_does_not_block_an_independent_physical_run(self):
        gap = domain.Hold("commercial_gap", "tariff", "commercial", ("quote",), ("owner",), "provide price")
        restrictions = domain.HoldSet((gap,))
        with self.assertRaises(ValueError):
            replace(self.ledger, gaps=("tariff",))
        ledger = replace(self.ledger, gaps=("tariff",), holds=restrictions)
        spec = replace(self.spec, ledger=ledger, holds=restrictions)
        model = replace(self.model, spec=spec, holds=restrictions)
        execution = replace(self.execution, model=model)
        receipt = replace(self.receipt, execution=execution, holds=restrictions)
        self.assertEqual(receipt.run_id, self.receipt.run_id)
        self.assertEqual(model.model_id, self.model.model_id)
        self.assertNotEqual(ledger.ledger_id, self.ledger.ledger_id)
        self.assertTrue(receipt.holds.prohibits("quote"))

    def test_decoding_rechecks_nested_holds_and_readback_not_only_outer_schema(self):
        data = json.loads(domain.encode_record(self.receipt))
        data["readback"]["series"][0]["samples"][1] = float("inf")
        with self.assertRaises(ValueError):
            domain.decode_record(json.dumps(data).encode())
        data = json.loads(domain.encode_record(self.decision))
        hold = domain.Hold("recommendation_restricted", "alt", "project", ("recommend",),
                           ("survey",), "verify independently")
        restricted = replace(self.bindings[1].receipt, holds=domain.HoldSet((hold,)))
        data["receipts"][1]["receipt"] = json.loads(domain.encode_record(restricted))
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            domain.decode_record(json.dumps(data).encode())
        data["holds"] = data["receipts"][1]["receipt"]["holds"]
        with self.assertRaisesRegex(ValueError, "prohibited use"):
            domain.decode_record(json.dumps(data).encode())

    def test_direct_decision_must_use_exact_positive_grants_and_accountability(self):
        for granted, accountable, expected in (
            (("recommend",), (), ("recommend",)),
            (("compare", "recommend", "quote"), (), ("compare", "recommend")),
            (("compare", "recommend", "quote"), ("quote",), ("compare", "recommend", "quote")),
        ):
            policy = replace(self.policy, granted_uses=granted, accountable_uses=accountable)
            plan = replace(self.plan, policy=policy)
            with self.assertRaisesRegex(ValueError, "positive authority"):
                replace(self.decision, plan=plan)
            valid = replace(self.decision, plan=plan, permitted_uses=expected)
            with self.assertRaises(ValueError):
                replace(valid, permitted_uses=expected[:-1])
        empty = replace(self.policy, granted_uses=(), accountable_uses=())
        with self.assertRaisesRegex(ValueError, "positive authority"):
            replace(self.decision, plan=replace(self.plan, policy=empty))

    def test_direct_recommendation_requires_explicit_unrestricted_claim(self):
        veto = domain.Hold("recommendation_restricted", "alt", "project", ("recommend",),
                           ("survey",), "verify layout")
        with self.assertRaises(TypeError):
            domain.Recommended("base", "campus", 2)
        with self.assertRaises(ValueError):
            domain.Recommended("base", "campus", 2, holds=domain.HoldSet((veto,)))
        valid = domain.Recommended("base", "campus", 2, holds=self.clear)
        for patch in ({"selected_id": " "}, {"scope": ""}, {"margin": True}, {"margin": float("nan")},
                      {"holds": None}, {"holds": domain.HoldSet((veto,))}):
            with self.assertRaises(ValueError):
                replace(valid, **patch)
        with self.assertRaises(ValueError):
            replace(self.decision, outcome=valid, holds=domain.HoldSet((veto,)))

    def test_conflict_hold_must_cover_actual_scope_and_candidate_evidence(self):
        conflict = domain.ConflictRecord("risk", "safety", ("survey",), ("launch",), "recheck deck")
        hold = domain.Hold("safety", "risk", "plane", ("launch", "recommend"), ("survey",), conflict.remedy)
        resolved = tuple(key for key in self.ledger.resolved_ids if key != "survey")
        ledger = replace(self.ledger, conflicts=(conflict,), resolved_ids=resolved, holds=domain.HoldSet((hold,)))
        for patch in ({"scope": "commercial"}, {"evidence_ids": ("owner",)}, {"subject": "unrelated"},
                      {"code": "unrecognized"}, {"scope": "unrecognized"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(ledger, holds=domain.HoldSet((replace(hold, **patch),)))
        with self.assertRaises(ValueError):
            domain.Hold("commercial_gap", "site", "project", ("quote",), ("owner",), "supply site")

    def test_keyed_evidence_order_is_canonical_but_diagnostics_are_sequential(self):
        extra = replace(self.source, source_id="survey", sha256="9" * 64)
        ledger = replace(self.ledger, sources=(self.source, extra), diagnostics=("parsed", "checked"))
        permuted = replace(ledger, sources=ledger.sources[::-1], facts=ledger.facts[::-1],
                           resolved_ids=ledger.resolved_ids[::-1], authority_ids=ledger.authority_ids[::-1])
        self.assertEqual(permuted.evidence_id, ledger.evidence_id)
        self.assertEqual(permuted.ledger_id, ledger.ledger_id)
        self.assertEqual(domain.encode_record(permuted), domain.encode_record(ledger))
        domain.EvidenceInput(ledger.sources[::-1], None).validate(ledger, ledger.sources[::-1])
        self.assertNotEqual(replace(ledger, diagnostics=ledger.diagnostics[::-1]).evidence_id, ledger.evidence_id)
        altered = replace(ledger.facts[0], locator="new citation")
        self.assertNotEqual(replace(ledger, facts=(altered, *ledger.facts[1:])).evidence_id, ledger.evidence_id)

    def test_colliding_names_and_ambiguous_ids_fail_closed(self):
        asset = self.artifact.assets[0]
        with self.assertRaises(ValueError):
            replace(self.artifact, assets=(asset, replace(asset, name=asset.name.upper())))
        with self.assertRaises(ValueError):
            replace(self.artifact, assets=(replace(asset, name="nested/../item"),))
        dependencies = self.execution.dependencies
        collision = replace(dependencies[-1], name=dependencies[0].name.lower())
        with self.assertRaises(ValueError):
            replace(self.execution, dependencies=(*dependencies[:-1], collision))
        with self.assertRaises(ValueError):
            replace(self.ledger, sources=(self.source, replace(self.source, sha256="0" * 64)))
        with self.assertRaises(ValueError):
            replace(self.plan, candidates=(self.plan.candidates[0], self.plan.candidates[0]))
        with self.assertRaises(ValueError):
            replace(self.decision, receipts=(self.bindings[0], self.bindings[0]))

    def test_unchanged_request_does_not_bypass_revision_topology_authority(self):
        parent = domain.ParentLineage(self.spec.spec_id, self.topology.topology_id)
        ledger = replace(self.ledger, purpose="revision")
        child = replace(self.topology, name="approved")
        wiring = domain.ProposedWiring(child, ("owner",), parent.topology_id)
        proposed = replace(self.spec, parent=parent, wiring=wiring, ledger=ledger)
        change = domain.AuthorizedChange("wiring", "owner", child.topology_id)
        policy = replace(self.policy, ledger=ledger, changes=(change,), allowed_candidates=("child",))
        candidate = domain.CandidatePlan("child", replace(self.model, spec=proposed))
        plan = replace(self.plan, candidates=(candidate,), policy=policy, baseline=self.receipt)
        for patch in ({"parent": replace(parent, spec_id="a" * 64)},
                      {"wiring": replace(wiring, authorization_ids=("other",))},
                      {"wiring": replace(wiring, topology=replace(child, name="swapped"))}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                model = replace(self.model, spec=replace(proposed, **patch))
                replace(plan, candidates=(domain.CandidatePlan("child", model),))
        with self.assertRaises(ValueError):
            replace(plan, baseline=None, policy=replace(policy, changes=()))

    def test_mutable_aliases_and_boolean_numbers_do_not_cross_value_boundaries(self):
        class MutableTuple(tuple):
            pass

        alias = ["owner"]
        for inner in (alias, (alias,), {"key": alias}, MutableTuple(("owner",))):
            with self.subTest(inner=inner), self.assertRaises(ValueError):
                replace(self.spec.wiring, authorization_ids=(inner,))
        for target, patch in ((self.decision, {"receipts": (self.bindings[0], alias)}),
                              (self.plan, {"candidates": MutableTuple(self.plan.candidates)}),
                              (self.execution.output, {"mapped_wind": 1}),
                              (self.execution.runtime, {"kernel_abi": True}),
                              (self.policy, {"budget": True}),
                              (self.topology.strings[0], {"mppt": False}),
                              (self.receipt.readback.series[0], {"samples": (1, True)}),
                              (self.receipt.readback.series[0], {"timestamps_utc": (False, 3600)})):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(target, **patch)
        alias.append("other")
        self.assertEqual(self.spec.wiring.authorization_ids, ("owner",))

    def test_both_clipping_signals_require_bound_zero_and_cannot_substitute_curtailment(self):
        observed = self.receipt.readback
        signals = ("IL_Imax", "IL_Pmax")
        series = tuple(replace(row, samples=(0, 0)) if row.variable in signals else row for row in observed.series)
        totals = tuple(domain.LossObservation(channel, 0, 10) for channel in signals)
        readback = replace(observed, series=series, loss_totals=totals)
        baseline = replace(self.receipt, readback=readback)
        curtailment = next(row for row in series if row.variable == "EGrdLim")
        self.assertGreater(sum(curtailment.samples), 0)
        for channel in signals:
            self.assertTrue(baseline.observed_loss(channel).observed_zero)
            policy = replace(self.policy, required_evidence=("native_readback", channel))
            with self.assertRaisesRegex(ValueError, "baseline_loss_not_observed"):
                replace(self.plan, baseline=baseline, policy=policy)
            independent = replace(policy, zero_loss_comparison_basis=domain.ZeroLossBasis("basis", "yield"))
            replace(self.plan, baseline=baseline, policy=independent)
            missing = tuple(row for row in series if row.variable != channel)
            omitted = tuple(key for key in readback.sfi_variables if key != "vi" + channel)
            filtered = tuple(item for item in totals if item.channel != channel)
            for patch in ({"series": missing}, {"sfi_variables": omitted}, {"loss_totals": filtered}):
                with self.subTest(channel=channel, key=next(iter(patch))), self.assertRaisesRegex(
                        ValueError, "required_channel_missing"):
                    replace(baseline, readback=replace(readback, **patch))
            for denominator in (0, -1, True, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    domain.LossObservation(channel, 0, denominator)
            with self.assertRaisesRegex(ValueError, "inconsistent_results"):
                domain.LossObservation(channel, -1, 10)

    def test_interval_denominator_and_aggregate_overflow_fail_closed(self):
        observed = self.receipt.readback
        for samples in ((0, 0), (1e308, 1e308)):
            series = tuple(replace(row, samples=samples) if row.variable == "EArray" else row
                           for row in observed.series)
            with self.assertRaisesRegex(ValueError, "inconsistent_results"):
                replace(self.receipt, readback=replace(observed, series=series))

    def test_unmapped_receipt_has_neither_wind_sfi_nor_readback(self):
        output = self.execution.output
        unmapped = replace(output, mapped_wind=False, required_variables=output.required_variables[1:])
        spec = replace(self.spec, intent=replace(self.spec.intent, mapped_wind=False))
        model = replace(self.model, spec=spec, required_observations=("E_Grid",))
        execution = replace(self.execution, model=model, output=unmapped)
        old = self.receipt.readback
        readback = replace(old, series=old.series[1:], sfi_variables=unmapped.sfi_variables)
        saved = replace(self.receipt.saved_model, model_id=model.model_id)
        receipt = replace(self.receipt, execution=execution, readback=readback, saved_model=saved)
        self.assertNotEqual(receipt.run_id, self.receipt.run_id)
        for patch in ({"series": old.series}, {"sfi_variables": old.sfi_variables}):
            with self.assertRaisesRegex(ValueError, "required_channel_missing"):
                replace(receipt, readback=replace(readback, **patch))
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            replace(old.series[0], unit="mph")

    def test_reused_challenger_cannot_shed_a_historical_restriction(self):
        hold = domain.Hold("sensitivity_only", "deck", "plane", ("recommend", "construct", "quote"),
                           ("study",), "document the section")
        restrictions = domain.HoldSet((hold,))
        prior = replace(self.alt_plan, model=replace(self.alt_plan.model, holds=restrictions))
        historical = replace(self.alt_receipt, execution=prior, holds=restrictions)
        self.assertEqual(historical.run_id, self.alt_receipt.run_id)
        self.assertNotEqual(historical, self.alt_receipt)
        bindings = self.bindings[0], domain.ReceiptBinding("alt", historical)
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            replace(self.decision, receipts=bindings)
        with self.assertRaisesRegex(ValueError, "material restriction"):
            replace(self.decision, receipts=bindings, holds=restrictions, permitted_uses=("compare",))
        withheld = replace(self.decision, receipts=bindings, holds=restrictions, permitted_uses=("compare",),
                           outcome=domain.Withheld(("roof_section",)))
        self.assertEqual(withheld.holds, restrictions)
        self.assertFalse(hasattr(withheld.outcome, "selected_id"))
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            replace(historical, holds=self.clear)

    def test_build_and_physical_mutations_invalidate_execution_and_approval_independently(self):
        build = replace(self.execution, runtime=replace(self.execution.runtime, build_sha256="9" * 64))
        altered = replace(self.model, losses=(domain.Loss("dc_wiring", 0.03),))
        physical = replace(self.execution, model=altered)
        self.assertEqual(build.model.model_id, self.model.model_id)
        self.assertNotEqual(physical.model.model_id, self.model.model_id)
        for execution in (build, physical):
            plan = replace(self.plan, candidates=(domain.CandidatePlan("base", execution), self.plan.candidates[1]))
            self.assertNotEqual(plan.plan_sha256, self.plan.plan_sha256)
            self.assertEqual(plan.policy.ledger.evidence_id, self.ledger.evidence_id)
            receipt = self.for_execution(execution, "first")
            self.assertNotEqual(receipt.run_id, self.receipt.run_id)
            with self.assertRaisesRegex(ValueError, "wrong native execution"):
                replace(self.decision, plan=plan)
            bindings = domain.ReceiptBinding("base", receipt), self.bindings[1]
            decision = replace(self.decision, plan=plan, receipts=bindings)
            artifact = replace(self.artifact, plan_sha256=plan.plan_sha256, adjudication=decision)
            self.assertNotEqual(artifact.study_id, self.artifact.study_id)

    def test_tariff_fact_and_authority_do_not_leak_into_physical_ids(self):
        tariff = domain.CandidateFact("rate", "sheet:rate", "register", "rev-a", "tariff", "0.15", 0.15,
                                      "currency/kWh", "rate", "declared", "campus", "commercial")
        identities = []
        for fact in (tariff, replace(tariff, raw="0.20", normalized=0.20)):
            ledger = replace(self.ledger, facts=(*self.ledger.facts, fact), resolved_ids=(*self.ledger.resolved_ids, "rate"))
            model = replace(self.model, spec=replace(self.spec, ledger=ledger))
            execution = replace(self.execution, model=model)
            receipt = replace(self.receipt, execution=execution)
            identities.append(ledger.evidence_id)
            self.assertEqual((model.model_id, receipt.run_id), (self.model.model_id, self.receipt.run_id))
        self.assertNotEqual(*identities)
        approved = replace(self.plan, authority_id="other")
        self.assertNotEqual(approved.plan_sha256, self.plan.plan_sha256)
        changed = replace(self.artifact, plan_sha256=approved.plan_sha256,
                          adjudication=replace(self.decision, plan=approved))
        self.assertNotEqual(changed.study_id, self.artifact.study_id)
        self.assertEqual(changed.adjudication.receipts, self.artifact.adjudication.receipts)

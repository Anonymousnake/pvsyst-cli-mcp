import json
import math
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import PurePath

import pvsyst_auto.domain as domain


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
            domain.ProposedWiring(cls.topology), None, cls.clear,
        )
        cls.model = domain.ModelPlan(
            cls.spec, (domain.Inverter("inv", "I", 2),), (domain.Loss("dc_wiring", 0.01),),
            ("E_Grid", "WindVel"), (domain.Finding("pass", "layout", ("survey",), "fits"),), cls.clear,
        )
        cls.execution = cls.make_execution()
        cls.receipt = cls.make_receipt()
        cls.policy = domain.ConstraintPolicy(cls.ledger, ("base", "alt"), cls.clear)
        alternate = replace(cls.model, losses=(domain.Loss("dc_wiring", 0.02),))
        cls.alt_plan = replace(cls.execution, model=alternate, materialization_sha256="f" * 64)
        cls.alt_receipt = cls.for_execution(cls.alt_plan, "second")
        cls.plan = domain.StudyPlan(
            cls.receipt.original_request_sha256, cls.policy,
            (domain.CandidatePlan("base", cls.execution), domain.CandidatePlan("alt", cls.alt_plan)),
        )
        cls.bindings = (domain.ReceiptBinding("base", cls.receipt), domain.ReceiptBinding("alt", cls.alt_receipt))
        cls.decision = domain.Adjudication(
            cls.plan, cls.bindings, (), domain.Recommended("base", "campus", 4, holds=cls.clear), 1,
            cls.clear,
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
            ("wires", "installed_wiring", cls.topology.topology_id, "project", "campus", "installed"),
        )
        facts = tuple(domain.CandidateFact(
            key, "sheet:" + key, "register", "rev-a", field, str(value), value,
            domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
        ) for key, field, value, scope, subject, condition in rows)
        return domain.EvidenceLedger(
            (cls.source,), facts, "design", "campus", tuple(fact.fact_id for fact in facts), cls.clear,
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
            citation = domain.CandidateFact("cap", "meter:2", "register", "rev-a", "export_limit",
                                            f"{limit} kW", limit, "kW", "meter", "declared", "campus", "project")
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
                    record.schema_version = 1
                with self.assertRaises(ValueError):
                    replace(record, schema_version=True)
                with self.assertRaises(ValueError):
                    domain.decode_record(payload.replace(b'"schema_version":2', b'"schema_version":1', 1))
        with self.assertRaises(ValueError):
            domain.encode_record(self.execution)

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

    def test_derived_facts_extend_resolved_inputs_only(self):
        total = self.ledger.cite("total", "total_quantity")
        base = replace(self.ledger, facts=tuple(f for f in self.ledger.facts if f != total),
                       resolved_ids=tuple(key for key in self.ledger.resolved_ids if key != "total"))
        link = domain.Derivation("total", ("wires",), "sum")
        result = domain.with_derived_facts(base, (total,), (link,))
        self.assertEqual(result.cite("total", "total_quantity"), total)
        self.assertEqual(result.derivations, (link,))
        with self.assertRaises(ValueError):
            domain.with_derived_facts(base, (total,), ())

    def test_pdf_report_spec_round_trip_and_checks(self):
        default = domain.PdfReportSpec()
        self.assertEqual((default.language, default.pages), ("zh", ()))
        value = domain.PdfReportSpec("en", ("cover", "results"))
        payload = json.loads(domain.canonical_bytes(value))
        self.assertEqual(domain.decode_value(domain.PdfReportSpec, payload), value)
        for bad in (("fr", ()), ("zh", ("unknown",)), ("zh", ("cover", "cover"))):
            with self.assertRaises(ValueError):
                domain.PdfReportSpec(*bad)

    def test_native_storage_and_power_sharing_contract(self):
        storage = domain.StorageSpec(domain.ComponentRef("BTR", "battery.BTR"), energy_kwh=100, series_count=2, parallel_count=3, max_charge_kw=50, max_discharge_kw=60)
        resolved = domain.ResolvedStorage("BTR", "battery.BTR", 2, 3, 800, 100, 90, "SelfConsumption", "auto", "auto", 50, 60, .1, .95, .5, .1, 97, 96, 97, 96)
        for value in (storage, resolved):
            self.assertEqual(domain.decode_value(type(value), json.loads(domain.canonical_bytes(value))), value)
        subarray = domain.SubarraySpec("A", "deck", domain.ComponentRef("PAN", "M"), domain.ComponentRef("OND", "I"), domain.WiringSpec(), inverter_group="shared")
        self.assertEqual(subarray.inverter_group, "shared")
        fact = domain.CandidateFact("battery", "sheet:battery", "register", "rev-a", "equipment", "BTR", "BTR", "id", "battery", "declared", "BTR", "battery")
        ledger = replace(self.ledger, facts=self.ledger.facts + (fact,), resolved_ids=self.ledger.resolved_ids + ("battery",))
        spec = replace(self.spec, ledger=ledger, equipment=self.spec.equipment + (domain.Equipment("battery", "BTR", "e" * 64, "battery"),))
        output = replace(self.execution.output, required_variables=self.execution.output.required_variables + ("EBatCh", "SOC_End"))
        dependencies = self.execution.dependencies + (domain.Dependency("BTR", "BTR", "e" * 64, True),)
        plan = replace(self.execution, model=replace(self.model, spec=spec), dependencies=dependencies, output=output)
        self.assertIn("viSOC_End", plan.output.sfi_variables)
        for factory in (lambda: domain.StorageSpec(domain.ComponentRef("PAN", "module.PAN")), lambda: replace(storage, soc_max=.05), lambda: replace(plan, dependencies=self.execution.dependencies)):
            with self.assertRaises(ValueError):
                factory()

    def test_inputs_are_immutable_typed_values_with_explicit_origin(self):
        origins = (domain.InputProvenance("module", "M", "document_fact", "module.PAN"),
                   domain.InputProvenance("geometry.tilt_deg", "15 deg", "user_assumption", "user_input"),
                   domain.InputProvenance("mismatch", "2%", "system_default", "default_mismatch"))
        plane = domain.GeometrySpec(tilt_deg=15, boundary=((0, 0), (5, 0), (0, 5)))
        design = domain.DirectDesignSpec("farm", "ci_roof", geometry=(plane,), provenance=origins,
                                         wiring=domain.WiringSpec(topology=self.topology), total_quantity=12)
        price = domain.PricingSpec(periods=(domain.TariffPeriodSpec(export_rate=0),))
        for value in (design, price):
            self.assertEqual(domain.decode_value(type(value), json.loads(domain.canonical_bytes(value))), value)
        self.assertEqual((price.currency, price.study_years, price.discount_rate), ("CNY", 25, 0.08))
        for bad in ({"total_quantity": 13}, {"wiring_loss": -1}, {"geometry": [plane]}, {"export_limit_kw": -1}):
            with self.assertRaises(ValueError):
                replace(design, **bad)
        with self.assertRaises(ValueError):
            replace(plane, origin_m=(1,))
        with self.assertRaises(ValueError):
            replace(origins[0], source="/outside/module.PAN")
        with self.assertRaises(ValueError):
            replace(price.periods[0], months=(13,))

    def test_detailed_inputs_preserve_base_encoding_and_bind_scene_to_model(self):
        plane = domain.GeometrySpec("deck", tilt_deg=15)
        base = domain.DirectDesignSpec("farm", "ci_roof", geometry=(plane,))
        legacy = domain.fingerprint("base", base, self.spec.intent, self.model.physical_inputs())
        self.assertEqual(legacy[:16], "77558266398034c3")
        mount = domain.PlaneMount("deck", "landscape", 0.02, 0, "flush")
        tree = domain.Tree("oak", (2, 3, 0), 3, 2, 1, 1, 2, 0.3)
        horizon = domain.HorizonProfile("ridge", ((-180, 2), (-90, 8), (90, 12), (180, 2)))
        losses = domain.PhysicalLossSpec(soiling=(0.05,) * 12, ac_wiring=domain.CableSpec(50, "copper", 50))
        features = domain.DesignFeatures((mount,), (tree,), horizon, None, (), losses)
        design = domain.DetailedDesignSpec("farm", "ci_roof", geometry=(plane,), features=features)
        self.assertEqual(domain.decode_value(type(design), json.loads(domain.canonical_bytes(design))), design)
        array = domain.ArrayBinding("A", 1, "deck", "M", "I", ("east",), ("inv",), (1,))
        table = domain.TablePlacement("A", 1, (0, 0, 0), 2, 6, 12.1, 2)
        effects = domain.ResolvedEffects(losses, (domain.ResolvedCable("inv", ("A",), losses.ac_wiring),))
        plant = domain.ResolvedPlant((mount,), (tree,), horizon, (array,), (table,), (), effects)
        intent = domain.DetailedIntent("farm", "site", "e" * 64, 12, "total", True, plant=plant)
        model = replace(self.model, spec=replace(self.spec, intent=intent))
        self.assertEqual(domain.decode_record(domain.encode_record(model)), model)
        taller = replace(plant, obstacles=(replace(tree, top_height_m=4),))
        changed = replace(model.spec, intent=replace(intent, plant=taller))
        self.assertNotEqual(model.model_id, replace(model, spec=changed).model_id)
        with self.assertRaisesRegex(ValueError, "array string coverage"):
            bad = replace(plant, arrays=(replace(array, string_ids=("unknown",)),))
            replace(self.spec, intent=replace(intent, plant=bad))

    def test_mesh_must_retain_area_at_native_precision(self):
        with self.assertRaisesRegex(ValueError, "degenerate triangle"):
            domain.Mesh("edge", ((0, 0, 0), (1, 0, 0), (2, 0, 0.0000001)), ((0, 1, 2),))

    def test_completed_requires_a_single_verified_run(self):
        plan = replace(self.plan, candidates=self.plan.candidates[:1],
                       policy=domain.ConstraintPolicy(self.ledger, ("base",), self.clear))
        result = domain.Adjudication(plan, self.bindings[:1], (), domain.Completed("base"), 0, self.clear)
        self.assertEqual(domain.decode_record(domain.encode_record(result)), result)
        for outcome in (domain.Completed("other"), domain.Withheld(("missing",)), self.decision.outcome):
            with self.assertRaises(ValueError):
                replace(result, outcome=outcome)
        with self.assertRaises(ValueError):
            replace(result, receipts=())
        with self.assertRaises(ValueError):
            replace(self.decision, outcome=result.outcome)
        replace(result, receipts=(), outcome=domain.NeedsVerification(("base",)))

    def test_comparison_needs_matching_receipts_and_required_pricing(self):
        with self.assertRaises(ValueError):
            replace(self.decision, receipts=self.bindings[:1])
        with self.assertRaises(ValueError):
            replace(self.decision, receipts=(replace(self.bindings[0], receipt=self.alt_receipt),))
        policy = replace(self.policy, objective="incremental_npv", reference_candidate="base",
                         required_evidence=("native_readback", "settlement", "incremental_npv"))
        plan = replace(self.plan, policy=policy)
        price = domain.Settlement(self.receipt.run_id, "1" * 64, 500, "CNY", incremental_npv_minor=0)
        pending = replace(self.decision, plan=plan, settlement=(price,), outcome=domain.NeedsVerification(("alt",)))
        with self.assertRaises(ValueError):
            replace(pending, outcome=domain.Tie(("base", "alt"), 1))
        replace(self.decision, outcome=domain.Tie(("base", "alt"), 1))
        replace(self.decision, outcome=domain.Withheld(("uncertain",)))

    def test_installed_topology_must_match_evidence(self):
        installed = domain.InstalledWiring(self.topology, ("wires",))
        original = replace(self.spec, ledger=replace(self.ledger, purpose="as_built"), wiring=installed)
        for wiring in (self.spec.wiring, replace(installed, topology=replace(self.topology, name="other"))):
            with self.assertRaises(ValueError):
                replace(original, wiring=wiring)

    def test_inventory_and_policy_are_checked_by_construction(self):
        for change in ({"module_count": 11}, {"mppt": 3}, {"plane_id": "west"},
                       {"module_model": "uncited"}, {"inverter_id": "unassigned"}):
            assignment = replace(self.topology.strings[0], **change)
            wiring = replace(self.spec.wiring, topology=replace(self.topology, strings=(assignment,)))
            with self.assertRaises(ValueError):
                replace(self.model, spec=replace(self.spec, wiring=wiring))
        for patch in ({"relative_tolerance": 1.1}, {"reference_candidate": "other"}, {"required_evidence": ()},
                      {"candidate_ids": ("base", "base")}, {"holds": None}):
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
        for attempts in ((), (timeout,), (success, success), (success, timeout)):
            with self.assertRaises(ValueError):
                replace(self.receipt, attempts=attempts)

    def test_verified_revision_baseline_matches_parent_project_variant_and_coverage(self):
        parent = domain.ParentLineage(self.spec.spec_id, self.topology.topology_id)
        ledger = replace(self.ledger, purpose="revision")
        wiring = domain.ProposedWiring(self.topology, parent.topology_id)
        revised = replace(self.spec, parent=parent, wiring=wiring, ledger=ledger,
                          planes=(replace(self.spec.planes[0], tilt_deg=20),))
        execution = replace(self.execution, model=replace(self.model, spec=revised))
        policy = domain.ConstraintPolicy(ledger, ("child",), self.clear, required_evidence=("native_readback", "IL_Imax"))
        plan = domain.StudyPlan("9" * 64, policy, (domain.CandidatePlan("child", execution),), self.receipt)
        self.assertEqual(plan.baseline.run_id, self.receipt.run_id)
        self.assertNotEqual(execution.model.model_id, self.model.model_id)
        self.assertEqual(wiring.topology.topology_id, parent.topology_id)
        with self.assertRaises(ValueError):
            replace(revised, parent=replace(parent, topology_id="0" * 64))
        different = replace(execution, output=replace(execution.output, start_utc=3600))
        with self.assertRaisesRegex(ValueError, "baseline coverage mismatch"):
            replace(plan, candidates=(domain.CandidatePlan("child", different),))
        for role in ("PRJ", "variant"):
            files = tuple(replace(item, sha256="0" * 64) if item.role == role else item
                          for item in execution.dependencies)
            different = replace(execution, dependencies=files)
            with self.assertRaisesRegex(ValueError, "baseline project or variant mismatch"):
                replace(plan, candidates=(domain.CandidatePlan("child", different),))

    def test_decoding_rechecks_nested_holds_and_readback_not_only_outer_schema(self):
        data = json.loads(domain.encode_record(self.receipt))
        data["readback"]["series"][0]["samples"][1] = float("inf")
        with self.assertRaises(ValueError):
            domain.decode_record(json.dumps(data).encode())
        data = json.loads(domain.encode_record(self.decision))
        hold = domain.Hold("mandatory_readback", "alt", "project", ("compare", "recommend"),
                           ("survey",), "verify independently")
        restricted = replace(self.bindings[1].receipt, holds=domain.HoldSet((hold,)))
        data["receipts"][1]["receipt"] = json.loads(domain.encode_record(restricted))
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            domain.decode_record(json.dumps(data).encode())
        data["holds"] = data["receipts"][1]["receipt"]["holds"]
        with self.assertRaisesRegex(ValueError, "material restriction"):
            domain.decode_record(json.dumps(data).encode())

    def test_conflict_hold_must_cover_actual_scope_and_candidate_evidence(self):
        conflict = domain.ConflictRecord("risk", "safety", ("survey",), ("launch",), "recheck deck")
        hold = domain.Hold("safety", "risk", "plane", ("launch", "recommend"), ("survey",), conflict.remedy)
        resolved = tuple(key for key in self.ledger.resolved_ids if key != "survey")
        ledger = replace(self.ledger, conflicts=(conflict,), resolved_ids=resolved, holds=domain.HoldSet((hold,)))
        for patch in ({"scope": "commercial"}, {"evidence_ids": ("site",)}, {"subject": "unrelated"},
                      {"code": "unrecognized"}, {"scope": "unrecognized"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(ledger, holds=domain.HoldSet((replace(hold, **patch),)))
        with self.assertRaises(ValueError):
            domain.Hold("commercial_gap", "site", "project", ("quote",), ("site",), "supply site")

    def test_keyed_evidence_order_is_canonical_but_diagnostics_are_sequential(self):
        extra = replace(self.source, source_id="survey", sha256="9" * 64)
        ledger = replace(self.ledger, sources=(self.source, extra), diagnostics=("parsed", "checked"))
        permuted = replace(ledger, sources=ledger.sources[::-1], facts=ledger.facts[::-1],
                           resolved_ids=ledger.resolved_ids[::-1])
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

    def test_interval_denominator_and_aggregate_overflow_fail_closed(self):
        observed = self.receipt.readback
        for samples in ((0, 0), (1e308, 1e308)):
            series = tuple(replace(row, samples=samples) if row.variable == "EArray" else row
                           for row in observed.series)
            with self.assertRaisesRegex(ValueError, "inconsistent_results"):
                replace(self.receipt, readback=replace(observed, series=series))

"""Synthetic in-memory SFI and W1 constructor proofs, without simulator I/O."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import localcontext
import json
from hashlib import sha256
import unittest

from pvsyst_auto import domain
from pvsyst_auto.decision import bound_schedule, calculate_economics, summarize_diagnostics
from pvsyst_auto.decision.adjudicate import adjudicate
from pvsyst_auto.decision.diagnostics import diagnose_simulation_csv
from pvsyst_auto.decision.screening import ScreeningInput, ScreeningScore, screen_candidates
from pvsyst_auto.decision.settlement import RatePeriod, TariffSchedule, settle_columnar_year1
from pvsyst_auto.decision.study import next_candidates


START = int(datetime(2025, 1, 31, 22, tzinfo=timezone.utc).timestamp())
WEATHER = "e" * 64
REQUEST = "4" * 64
CLEAR = domain.HoldSet(())


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        keys = ("E_Grid", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "GlobInc", "WindVel", "GlobShd")
        self.contract = domain.OutputContract(WEATHER, keys, "gregorian", START, 1800, 2, True)
        self.data = (
            "PVsyst simulation\r\n\r\n"
            "date;E_Grid;EArray;IL_Imax;IL_Pmax;EGrdLim;GlobInc;WindVel;PR;SOC_End;E_User;E_Miss;GlobShd\r\n"
            ";kWh;kWh;kWh;kWh;kWh;W/m2;m/s;%;%;kW;kW;W/m2\r\n"
            "31/01/25 22:00;3;4;0;0;1;800;2,5;80;5;2;1;600\r\n"
            "31/01/25 22:30;0;0;0;0.2;0;0;0;;95;2;0;0\r\n"
        ).encode()

    def test_six_stages_have_coverage_and_separate_loss_channels(self):
        result = diagnose_simulation_csv(self.data, contract=self.contract)
        self.assertEqual(result.rows, 2)
        self.assertEqual(result.csv_sha256, sha256(self.data).hexdigest())
        self.assertEqual(len(result.stages), 6)
        metrics = {metric.code: metric.value for stage in result.stages for metric in stage.metrics}
        self.assertEqual(metrics["duration"], 1)
        self.assertEqual(metrics["peak_grid"], 6)
        self.assertEqual(metrics["minimum_wind"], 0)
        self.assertEqual(metrics["weighted_pr"], 0.8)
        self.assertEqual(metrics["SHADING_LOSS_HIGH"], 25)
        self.assertEqual(metrics["GRID_CURTAILMENT_HIGH"], 25)
        self.assertEqual(metrics["UNMET_LOAD_HIGH"], 25)
        self.assertEqual(metrics["INVERTER_CURRENT_LIMIT"], 0)
        self.assertIsNone(metrics["E_GRID_EXCEEDS_EARRAY"])
        self.assertTrue(result.loss_totals[0].observed_zero)
        self.assertEqual(result.loss_totals[1], domain.LossObservation("IL_Pmax", 0.2, 4))
        self.assertIn("INVERTER_CLIPPING_HIGH", result.findings)
        self.assertIn("SOC_PINNED_HIGH", result.findings)
        self.assertIn("SOC_PINNED_LOW", result.findings)
        self.assertNotIn("INVERTER_CURRENT_LIMIT", result.findings)
        with self.assertRaises(FrozenInstanceError):
            result.rows = 3

    def test_iso_signed_grid_and_unavailable_metrics(self):
        contract = domain.OutputContract(WEATHER, ("E_Grid",), "gregorian", START, 3600, 2, False)
        data = (b'\xef\xbb\xbftimestamp,"E_Grid"\nISO8601,kWh\n2025-01-31T22:00Z,-0.5\n'
                b'2025-02-01T00:00:00+01:00,1.25\n')
        result = diagnose_simulation_csv(data, contract=contract)
        metrics = {metric.code: metric.value for stage in result.stages for metric in stage.metrics}
        self.assertEqual(metrics["E_Grid"], 0.75)
        for code in ("INVERTER_CURRENT_LIMIT", "INVERTER_CLIPPING_HIGH", "minimum_wind", "curtailed",
                     "SOC_PINNED_LOW", "NIGHTTIME_EXPORT", "ZERO_OUTPUT_HIGH_IRRADIANCE"):
            self.assertIsNone(metrics[code])
        self.assertEqual(result.loss_totals, ())

    def test_optional_grid_power_keeps_signed_interval_energy(self):
        data = self.data.replace(b"kWh", b"kW", 1).replace(b"22:30;0;", b"22:30;-1;")
        result = diagnose_simulation_csv(data, contract=replace(self.contract, required_variables=("WindVel",)))
        metrics = {metric.code: metric.value for stage in result.stages for metric in stage.metrics}
        self.assertEqual((metrics["E_Grid"], metrics["peak_grid"]), (1, 3))

    def test_failed_contract_is_not_a_zero_sample(self):
        cases = (
            (b"IL_Imax", b"IL_Vmax", "required_channel_missing"),
            (b"IL_Imax", b"EGrdLim", "duplicate"),
            (b"m/s", b"km/h", "incompatible_units"),
            (b"kWh", b"kW", "incompatible_units"),
            (b";3;4;0;", b";3;4;;", "missing_coverage"),
            (b"0.2;", b"-0.2;", "inconsistent_results"),
            (b"0.2;", b"1e-500;", "inconsistent_results: underflow"),
            (b"0.2;", b"-1e-500;", "inconsistent_results: underflow"),
            (b";3;4;", b";3;0;", "inconsistent_results"),
            (b";3;4;", b";3;0.01;", "inconsistent_results"),
            (b";2,5;", b";nan;", "inconsistent_results"),
            (b";2,5;", b";inf;", "inconsistent_results"),
            (b"22:30", b"22:00", "unaligned"),
            (b"22:30", b"23:30", "unaligned"),
            (b"22:00", b"25:00", "timestamp"),
            (b";80;5;", b";;5;", "missing_coverage"),
        )
        for original, altered, reason in cases:
            with self.subTest(original=original, altered=altered), self.assertRaisesRegex(ValueError, reason):
                diagnose_simulation_csv(self.data.replace(original, altered), contract=self.contract)
        for count in (1, 3):
            with self.assertRaisesRegex(ValueError, "missing_coverage"):
                diagnose_simulation_csv(self.data, contract=replace(self.contract, interval_count=count))

    def test_time_series_night_excess_zero_and_phase(self):
        keys = ("GlobInc", "EArray", "E_Grid")
        contract = domain.OutputContract(WEATHER, keys, "gregorian", 0, 3600, 48, False)
        lines = ["date;GlobInc;EArray;E_Grid", ";W/m2;kWh;kWh"]
        for index in range(48):
            hour = index % 24
            values = "0;2;4" if hour == 1 else "200;0;0"
            lines.append(f"0{1 + index // 24}/01/70 {hour:02}:00;{values}")
        result = diagnose_simulation_csv("\n".join(lines).encode(), contract=contract)
        self.assertEqual(set(result.findings), {"E_GRID_EXCEEDS_EARRAY", "NIGHTTIME_EXPORT",
                                                "ZERO_OUTPUT_HIGH_IRRADIANCE", "IRRADIANCE_OUTPUT_PHASE_MISMATCH"})

    def test_no_leap_does_not_drop_a_day(self):
        stamp = int(datetime(2024, 2, 29, tzinfo=timezone.utc).timestamp())
        output = domain.OutputContract(WEATHER, ("E_Grid",), "no_leap", stamp, 3600, 1, False)
        with self.assertRaisesRegex(ValueError, "calendar"):
            diagnose_simulation_csv(b"date;E_Grid\n;kWh\n29/02/24 00:00;1\n", contract=output)


class DecisionCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ledger = cls.ledger()
        topology = domain.Topology("array", (domain.StringAssignment("row", "east", "M", 8, "unit", 1),))
        spec = domain.ProjectSpec(
            ledger, "fixed_ground", domain.PhysicalIntent("site", "place", WEATHER, 8, "count", False),
            (domain.Plane("east", 18, 0, 8, "survey"),),
            (domain.Equipment("module", "M", "c" * 64, "module"),
             domain.Equipment("inverter", "I", "d" * 64, "inverter")),
            domain.ProposedWiring(topology), None, CLEAR,
        )
        model = domain.ModelPlan(
            spec, (domain.Inverter("unit", "I", 1),), (domain.Loss("dc_wiring", 0.01),), ("E_Grid",),
            (domain.Finding("pass", "east", ("survey",), "verified fit"),), CLEAR,
        )
        keys = ("E_Grid", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim")
        output = domain.OutputContract(WEATHER, keys, "gregorian", START, 3600, 3, False)
        roles = ("PRJ", "variant", "PAN", "OND", "MET", "SIT", "scene", "SFI")
        digests = {"MET": WEATHER, "PAN": "c" * 64, "OND": "d" * 64}
        dependencies = tuple(domain.Dependency(role, role, digests.get(role, "0" * 64), True) for role in roles)
        cls.first = domain.NativeExecutionPlan(model, dependencies, "a" * 64, domain.Runtime("b" * 64, 1), output)
        other = replace(model, losses=(domain.Loss("dc_wiring", 0.02),))
        cls.second = replace(cls.first, model=other, materialization_sha256="7" * 64)
        cls.policy = domain.ConstraintPolicy(ledger, ("a", "b"), CLEAR)
        candidates = domain.CandidatePlan("a", cls.first), domain.CandidatePlan("b", cls.second)
        cls.plan = domain.StudyPlan(REQUEST, cls.policy, candidates)
        cls.bindings = (domain.ReceiptBinding("a", cls.receipt(cls.first, "one", (4, 1, 3))),
                        domain.ReceiptBinding("b", cls.receipt(cls.second, "two", (1, 2, 1))))

    @staticmethod
    def ledger():
        source = domain.Source("inputs", "current", "1" * 64, "2" * 64)
        rows = (
            ("place", "site", "site", "project", "site", "declared"),
            ("count", "total_quantity", 8, "project", "site", "declared"),
            ("module", "equipment", "M", "module", "M", "declared"),
            ("inverter", "equipment", "I", "inverter", "I", "declared"),
            ("survey", "geometry", "drawing", "plane", "east", "declared"),
        )
        facts = tuple(domain.CandidateFact(key, "row:" + key, "inputs", "current", field, str(value), value,
                                           domain.FIELD_SPECS[field].unit, field, condition, subject, scope)
                      for key, field, value, scope, subject, condition in rows)
        return domain.EvidenceLedger((source,), facts, "design", "site", tuple(item.fact_id for item in facts), CLEAR)

    @staticmethod
    def receipt(execution, launch, grid, loss=(0, 0, 0), **channels):
        model = execution.model
        output = execution.output
        stamps = tuple(output.start_utc + index * output.cadence_seconds for index in range(output.interval_count))
        values = {"E_Grid": grid, "EArray": (5, 5, 5), "IL_Imax": loss, "IL_Pmax": loss, "EGrdLim": (1, 1, 1),
                  "GlobInc": (500, 250, 250), "EOutInv": (4, 4, 4), **channels}
        series = tuple(domain.IntervalSeries(name, "W/m2" if name == "GlobInc" else "kWh", stamps, values[name])
                       for name in output.required_variables)
        losses = tuple(domain.LossObservation(name, sum(loss), 15) for name in output.loss_channels)
        readback = domain.IntervalReadback(WEATHER, output.sfi_variables, output.calendar, series, losses)
        saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, "1" * 64)
        findings = tuple(domain.VerificationFinding(key, "a" * 64, "verified")
                         for key in ("intervals", "dependencies", "saved_model"))
        attempts = (domain.Attempt(launch, "success", "2" * 64),)
        return domain.NativeReceipt(execution, REQUEST, "5" * 64, attempts, "6" * 64, saved, readback,
                                    findings, model.holds)

    @staticmethod
    def load(samples, cadence=3600):
        stamps = tuple(START + index * cadence for index in range(len(samples)))
        return domain.LoadSeries("9" * 64, stamps, cadence, samples)


class PricingTests(DecisionCase):
    def setUp(self):
        self.flat = TariffSchedule("USD", 0, 0.25, 0.10)
        self.run = self.bindings[0].receipt

    def test_flat_export_self_use_signed_import_and_load_identity(self):
        exported = settle_columnar_year1(self.run, schedule=self.flat, load=None)
        load = self.load((3, 1, 1))
        used = settle_columnar_year1(self.run, schedule=self.flat, load=load)
        self.assertEqual((exported.amount_minor, used.amount_minor), (80, 155))
        self.assertEqual(exported.run_id, self.run.run_id)
        self.assertEqual(used.tariff_sha256, self.flat.terms_sha256(load))
        self.assertNotEqual(exported.tariff_sha256, used.tariff_sha256)
        auxiliary = self.receipt(self.first, "signed", (-1, 0, 0.5))
        charge = settle_columnar_year1(auxiliary, schedule=self.flat, load=None)
        self.assertEqual(charge.amount_minor, -20)

    def test_monthly_demand_recomputes_net_peak_on_coincident_intervals(self):
        schedule = replace(self.flat, demand_rate_per_kw=10)
        load = self.load((5, 6, 8))
        all_hours = settle_columnar_year1(self.run, schedule=schedule, load=load)
        self.assertEqual(all_hours.amount_minor, 4200)
        event = replace(schedule, coincident_peak_utc=(START + 3600,))
        self.assertEqual(settle_columnar_year1(self.run, schedule=event, load=load).amount_minor, 1200)
        shifted = replace(schedule, utc_offset_minutes=60)
        self.assertEqual(settle_columnar_year1(self.run, schedule=shifted, load=load).amount_minor, 7200)

    def test_peak_shifts_to_a_different_interval(self):
        load = self.load((7, 6, 0))
        schedule = replace(self.flat, demand_rate_per_kw=10)
        result = settle_columnar_year1(self.run, schedule=schedule, load=load)
        self.assertEqual(result.amount_minor, 2155)

    def test_tou_month_weekend_and_fixed_local_offset(self):
        peak = RatePeriod((2,), (0,), "weekend", 0.50, 0.20)
        schedule = replace(self.flat, periods=(peak,), utc_offset_minutes=60)
        result = settle_columnar_year1(self.run, schedule=schedule, load=self.load((0, 0.5, 0)))
        self.assertEqual(result.amount_minor, 105)
        self.assertNotEqual(result.tariff_sha256, self.flat.terms_sha256(self.load((0, 0.5, 0))))

    def test_subhourly_cap_and_auxiliary_energy(self):
        execution = replace(self.first, output=replace(self.first.output, cadence_seconds=1800))
        run = self.receipt(execution, "half-hour", (2, 0.25, -0.1))
        schedule = replace(self.flat, export_limit_kw=1)
        result = settle_columnar_year1(run, schedule=schedule, load=self.load((2, 4, 6), 1800))
        self.assertEqual(result.amount_minor, 34)
        zero = replace(schedule, export_limit_kw=0)
        self.assertEqual(settle_columnar_year1(run, schedule=zero, load=None).amount_minor, -3)

    def test_round_once_at_final_minor_unit_in_isolated_decimal_context(self):
        run = self.receipt(self.first, "fractions", (0.1, 0.1, 0.1))
        schedule = replace(self.flat, export_rate=0.05)
        with localcontext() as context:
            context.prec = 1
            result = settle_columnar_year1(run, schedule=schedule, load=None)
        self.assertEqual(result.amount_minor, 2)
        mills = replace(schedule, minor_digits=3)
        self.assertEqual(settle_columnar_year1(run, schedule=mills, load=None).amount_minor, 15)

    def test_price_rejects_unknown_load_unaligned_and_incomplete_evidence(self):
        demand = replace(self.flat, demand_rate_per_kw=0)
        with self.assertRaisesRegex(ValueError, "missing_load"):
            settle_columnar_year1(self.run, schedule=demand, load=None)
        for load in (self.load((2, 1)), self.load((1, 2, 3), 900)):
            with self.assertRaisesRegex(ValueError, "unaligned load"):
                settle_columnar_year1(self.run, schedule=self.flat, load=load)
        with self.assertRaisesRegex(ValueError, "unaligned coincident"):
            settle_columnar_year1(self.run, schedule=replace(demand, coincident_peak_utc=(START + 1,)),
                                  load=self.load((0, 1, 2)))
        with self.assertRaisesRegex(ValueError, "mandatory_readback"):
            settle_columnar_year1(None, schedule=self.flat, load=None)
        missing = replace(self.first, model=replace(self.first.model, required_observations=("EArray",)),
                          output=replace(self.first.output, required_variables=("EArray",)))
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            settle_columnar_year1(self.receipt(missing, "missing", ()), schedule=self.flat, load=None)

    def test_frozen_schedule_rejects_overlap_and_bad_scalars(self):
        window = RatePeriod((2,), (0,), "weekday", 0.5, 0.2)
        with self.assertRaisesRegex(ValueError, "overlapping"):
            replace(self.flat, periods=(window, replace(window, day_type="all")))
        for patch in ({"currency": "usd"}, {"periods": [window]}, {"import_rate": float("nan")},
                      {"export_rate": True}, {"export_limit_kw": -1}, {"utc_offset_minutes": 900},
                      {"coincident_peak_utc": (START,)}, {"minor_digits": -1}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(self.flat, **patch)
        for patch in ({"hours": (24,)}, {"months": (0,)}, {"day_type": "unknown"}, {"hours": (0, 0)}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(window, **patch)

    def test_screening_shares_rates_and_peaks_but_not_final_rounding(self):
        peak = RatePeriod((2,), (0,), "weekend", 0.25, 0.2)
        schedule = replace(self.flat, demand_rate_per_kw=10, periods=(peak,))
        profile = ScreeningInput("a", START, 3600, "gregorian", (4, 1, 3))
        other = replace(profile, candidate_id="b", grid_kwh=(4, 1, 3.0001))
        scores = screen_candidates((profile, other), schedule=schedule, load=self.load((5, 6, 8)))
        self.assertEqual(tuple(score.candidate_id for score in scores), ("b", "a"))
        self.assertAlmostEqual(scores[0].estimated_value, 42.001025)
        self.assertEqual(scores[1].estimated_value, 42)
        self.assertFalse(hasattr(scores[0], "selected_id"))
        tied = screen_candidates((replace(profile, candidate_id="z"), profile), schedule=self.flat, load=None)
        self.assertEqual(tuple(item.candidate_id for item in tied), ("a", "z"))

    def test_screening_does_not_hide_axis_or_evidence_errors(self):
        profile = ScreeningInput("a", START, 3600, "gregorian", (4, 1, 3))
        other = replace(profile, candidate_id="b", start_utc=START + 1)
        for candidates in ((), (profile, profile), (profile, other)):
            with self.assertRaises(ValueError):
                screen_candidates(candidates, schedule=self.flat, load=None)
        with self.assertRaisesRegex(ValueError, "missing_load"):
            screen_candidates((profile,), schedule=replace(self.flat, demand_rate_per_kw=1), load=None)
        with self.assertRaises(ValueError):
            replace(profile, grid_kwh=(0, float("inf")))


class ComparisonTests(DecisionCase):
    def setUp(self):
        self.scores = ScreeningScore("a", 1), ScreeningScore("b", 10)

    def test_screening_only_orders_never_selects(self):
        self.assertEqual(next_candidates(self.plan, (), scores=self.scores), ("b", "a"))
        self.assertEqual(next_candidates(self.plan, (), scores=self.scores[1:]), ("b", "a"))
        self.assertEqual(next_candidates(self.plan, self.bindings, scores=()), ())
        pending = adjudicate(self.plan, self.bindings[1:], settlement=(), uncertainty=0)
        self.assertEqual(pending.outcome, domain.NeedsVerification(("a",)))
        self.assertFalse(hasattr(pending.outcome, "selected_id"))
        result = adjudicate(self.plan, self.bindings, settlement=(), uncertainty=3.99)
        self.assertEqual(result.outcome, domain.Recommended("a", "site", 4, holds=CLEAR))
        self.assertEqual(domain.decode_record(domain.encode_record(result)), result)

    def test_uncertainty_is_inclusive_and_not_a_tie_breaker(self):
        for uncertainty in (4, 10):
            result = adjudicate(self.plan, self.bindings[::-1], settlement=(), uncertainty=uncertainty)
            self.assertEqual(result.outcome, domain.Tie(("a", "b"), uncertainty))
        for invalid in (-1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                adjudicate(self.plan, self.bindings, settlement=(), uncertainty=invalid)

    def test_exact_energy_tie_and_context_independent_margin(self):
        first = domain.ReceiptBinding("a", self.receipt(self.first, "one", (0.1, 0.2, 0)))
        second = domain.ReceiptBinding("b", self.receipt(self.second, "two", (0, 0, 0.3)))
        equal = adjudicate(self.plan, (first, second), settlement=(), uncertainty=0)
        self.assertEqual(equal.outcome, domain.Tie(("a", "b"), 0))
        larger = domain.ReceiptBinding("a", self.receipt(self.first, "one", (0.1, 1.2, 0.04)))
        with localcontext() as context:
            context.prec = 1
            winner = adjudicate(self.plan, (larger, second), settlement=(), uncertainty=1)
        self.assertEqual(winner.outcome, domain.Recommended("a", "site", 1.04, holds=CLEAR))

    def test_different_observation_periods_block_comparison(self):
        execution = replace(self.second, output=replace(self.second.output, start_utc=START + 3600))
        plan = replace(self.plan, candidates=(self.plan.candidates[0], domain.CandidatePlan("b", execution)))
        with self.assertRaisesRegex(ValueError, "missing_coverage"):
            next_candidates(plan, (), scores=())
        result = adjudicate(plan, (), settlement=(), uncertainty=0)
        self.assertIsInstance(result.outcome, domain.Withheld)

    def test_single_completion_is_independent_of_pricing(self):
        policy = replace(self.policy, candidate_ids=("a",), objective="npv")
        plan = domain.StudyPlan(REQUEST, policy, self.plan.candidates[:1])
        self.assertEqual(adjudicate(plan, ()).outcome, domain.NeedsVerification(("a",)))
        self.assertEqual(adjudicate(plan, self.bindings[:1]).outcome, domain.Completed("a"))
        with self.assertRaisesRegex(ValueError, "wrong native execution"):
            adjudicate(plan, (replace(self.bindings[1], candidate_id="a"),))

    def financial(self, costs, *, objective="incremental_npv", tolerance=0):
        ledger = self.policy.ledger
        facts = list(ledger.facts)
        for index, (key, field, value) in enumerate(costs):
            spec = domain.FIELD_SPECS[field]
            facts.append(domain.CandidateFact(f"f{index}", f"line:{index}", "inputs", "current", field,
                                              str(value), value, spec.unit, "candidate=" + key if key else "project",
                                              spec.conditions[0], "site", spec.scopes[0]))
        selected = tuple(item.fact_id for item in facts if item.model_column != "candidate=c")
        ledger = replace(ledger, facts=tuple(facts), resolved_ids=selected,
                         tariffs=(domain.TariffBand("site", "export", "CNY", 1),))
        evidence = ("native_readback", "settlement")
        if objective == "incremental_npv":
            evidence += ("incremental_npv",)
        policy = domain.ConstraintPolicy(ledger, ("a", "b", "c"), CLEAR, objective, "b",
                                         relative_tolerance=tolerance, required_evidence=evidence)
        candidates = []
        bindings = []
        for item in self.bindings:
            execution = item.receipt.execution
            model = replace(execution.model, spec=replace(execution.model.spec, ledger=ledger))
            execution = replace(execution, model=model)
            candidates.append(domain.CandidatePlan(item.candidate_id, execution))
            bindings.append(replace(item, receipt=replace(item.receipt, execution=execution)))
        finding = domain.Finding("hard_infeasible", "east", ("survey",), "exceeds footprint")
        hold = domain.Hold("hard_infeasible", "east", "plane", ("launch",), ("survey",), "reduce capacity")
        excluded = replace(model, findings=(finding,), holds=domain.HoldSet((hold,)))
        candidates.append(domain.CandidatePlan("c", excluded))
        plan = domain.StudyPlan(REQUEST, policy, tuple(candidates))
        schedule = bound_schedule(ledger, utc_offset_minutes=0)
        prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=None) for item in bindings)
        return adjudicate(plan, tuple(bindings), settlement=prices)

    def test_unshifted_reference_and_excluded_candidate_costs(self):
        terms = (("", "study_years", 1), ("", "discount_rate", 0), ("", "annual_opex", 0),
                 ("a", "capital_cost", 104), ("b", "capital_cost", 104), ("c", "incremental_cost", 200))
        decision = self.financial(terms, tolerance=0.04)
        self.assertEqual(decision.outcome, domain.Tie(("a", "b"), 400))
        self.assertEqual([price.incremental_npv_minor for price in decision.settlement], [400, 0])
        winner = self.financial(terms, objective="npv", tolerance=0.039)
        self.assertEqual(winner.outcome, domain.Recommended("a", "site", 400, holds=CLEAR))

    def test_cost_bases_are_independent(self):
        for capital, annual in (("incremental_cost", "annual_opex"), ("capital_cost", "incremental_opex")):
            terms = (("b", capital, 0), ("b", annual, 0), ("a", "capital_cost", 1), ("a", "annual_opex", 1))
            result = self.financial(terms)
            self.assertIsInstance(result.outcome, domain.NeedsVerification)
            self.assertTrue(all(item.incremental_npv_minor is None for item in result.settlement))


class QuickEstimateTests(DecisionCase):
    def test_irr_and_lcoe_use_unrounded_cashflows_and_energy(self):
        pricing = domain.PricingSpec(export_rate=0.5, capex=2, annual_opex=0,
                                     study_years=1, discount_rate=0, degradation=0)
        result = calculate_economics(self.bindings[0].receipt, pricing, dc_kwp=1)
        self.assertAlmostEqual(result["irr_pct"], 100.0)
        self.assertEqual(result["lcoe"], 0.25)

    def test_export_only_absolute_npv_and_explicit_default(self):
        price = domain.PricingSpec(export_rate=0.5, cost_per_w=0.1, study_years=2, discount_rate=0, degradation=0)
        result = calculate_economics(self.bindings[0].receipt, price, dc_kwp=1)
        self.assertEqual((result["status"], result["capex"], result["annual_opex"]), ("estimated", 100, 1))
        self.assertIn("annual_opex", result["defaults"][0])
        self.assertEqual((result["year1_revenue"], result["year1_net_cashflow"], result["npv"]), (4, 3, -94))
        self.assertAlmostEqual(result["simple_payback_years"], 100 / 3)
        self.assertEqual([row["net_cashflow"] for row in result["cashflows"]], [-100, 3, 3])
        json.dumps(result, allow_nan=False)
        direct = replace(price, cost_per_w=None, capex=100, annual_opex=1)
        explicit = calculate_economics(self.bindings[0].receipt, direct, dc_kwp=1)
        self.assertEqual((explicit["status"], explicit["defaults"], explicit["npv"]), ("calculated", [], -94))
        exported = calculate_economics(self.bindings[0].receipt, direct, dc_kwp=1, load=self.load((3, 1, 1)))
        self.assertEqual(exported["year1_revenue"], 4)

    def test_periods_with_load_and_partial_financial_inputs(self):
        run = self.bindings[0].receipt
        period = domain.TariffPeriodSpec((2,), 0, 1, "weekend", import_rate=0.5)
        price = domain.PricingSpec(export_rate=0.1, import_rate=0.25, capex=4, annual_opex=0, periods=(period,))
        result = calculate_economics(run, price, dc_kwp=1, load=self.load((3, 1, 1)))
        self.assertEqual((result["status"], result["year1_revenue"]), ("calculated", 1.8))
        for field in ("capex", "export_rate", "import_rate"):
            result = calculate_economics(run, replace(price, **{field: None}), dc_kwp=1, load=self.load((3, 1, 1)))
            self.assertEqual(result["status"], "incomplete")
            self.assertIn(field, str(result["warnings"]))
            self.assertIsNone(result["npv"])

    def test_months_pr_and_distinct_loss_channels(self):
        keys = self.first.output.required_variables + ("GlobInc", "EOutInv")
        execution = replace(self.first, output=replace(self.first.output, required_variables=keys))
        result = summarize_diagnostics(self.receipt(execution, "run", (4, 1, 3)), dc_kwp=10)
        self.assertEqual(result["monthly_kwh"], [5, 3] + [0] * 10)
        self.assertEqual(result["useful_yield_kwh"], result["grid_kwh"])
        self.assertEqual((result["grid_kwh"], result["specific_yield"], result["pr"]), (8, 0.8, 0.8))
        self.assertEqual((result["clipping_kwh"], result["current_limit_kwh"], result["curtailment_kwh"],
                          result["inverter_loss_kwh"]), (0, 0, 3, 3))
        self.assertNotIn(WEATHER, json.dumps(result, allow_nan=False))

    def test_zero_export_uses_energy_supplied_to_load_for_pr(self):
        # Reproduce the reference energy and irradiation with constant hourly samples.
        hours = 2000
        values = dict(GlobInc=748.05, E_User=51, EFrGrid=5.55395, E_Miss=6, EDirUse=30, EBatDis=10, CL_InvB=0.55395)
        output = replace(self.first.output, required_variables=("E_Grid", *values), interval_count=hours)
        run = self.receipt(replace(self.first, output=output), "storage", (0,) * hours,
                           **{key: (value,) * hours for key, value in values.items()})
        result = summarize_diagnostics(run, dc_kwp=62.64)
        self.assertEqual((result["grid_kwh"], result["monthly_kwh"]), (0, [0] * 12))
        self.assertEqual((result["useful_yield_kwh"], result["unmet_load_kwh"], result["unmet_load_ratio"]),
                         (78892.1, 12000, 6 / 51))
        self.assertEqual((result["autarky_ratio"], result["self_consumption_ratio"]), (78892.1 / 102000, 1))
        self.assertEqual(result["specific_yield"], 78892.1 / 62.64)
        self.assertEqual(result["pr"], 78892.1 / 62.64 / 1496.1)
        codes = [item["code"] for item in result["findings"]]
        self.assertNotIn("PR_OUT_OF_RANGE", codes)
        self.assertIn("UNMET_LOAD_HIGH", codes)
        pricing = domain.PricingSpec(export_rate=0.5, capex=1000, annual_opex=0, study_years=1, discount_rate=0)
        self.assertAlmostEqual(calculate_economics(run, pricing, dc_kwp=62.64)["lcoe"], 1000 / 78892.1, places=15)

    def test_irradiance_loss_units_and_ac_balance_gate(self):
        run = self.bindings[0].receipt
        stamps = tuple(run.execution.output.start_utc + index * run.execution.output.cadence_seconds for index in range(3))
        series = run.readback.series + (domain.IntervalSeries("SlgLoss", "W/m2", stamps, (100, 100, 100)),
                                        domain.IntervalSeries("GlobBak", "W/m2", stamps, (50, 50, 50)))
        output = replace(run.execution.output, required_variables=run.execution.output.required_variables + ("SlgLoss", "GlobBak"))
        readback = replace(run.readback, sfi_variables=output.sfi_variables, series=series)
        run = replace(run, execution=replace(run.execution, output=output), readback=readback)
        result = summarize_diagnostics(run, dc_kwp=10)
        self.assertEqual((result["soiling_loss_kwh_m2"], result["bifacial_rear_kwh_m2"]), (0.3, 0.15))
        self.assertIsNone(result["ac_energy_balance_kwh"])

    def test_native_self_consumption_settlement_and_export_only_warning(self):
        # Hour 0: surplus export; Hour 1: outage with E_Miss; Hour 2: off-peak grid charge.
        ch = dict(E_User=(10, 8, 5), EFrGrid=(0, 0, 7), E_Miss=(0, 2, 0),
                  EDirUse=(14, 6, 0), EBatDis=(0, 0, 0), CL_InvB=(0, 0, 0))
        output = replace(self.first.output, required_variables=("E_Grid", *ch))
        run = self.receipt(replace(self.first, output=output), "native-sc", (4, 0, 0), **ch)
        self_use = domain.PricingSpec(currency="USD", mode="self_use", import_rate=0.20, export_rate=0.05,
                                      demand_rate_per_kw=10, capex=100, annual_opex=0, study_years=1, discount_rate=0)
        res = calculate_economics(run, self_use, dc_kwp=10)
        # Avoided import: (10-0)+(6-0)+(5-7)=14 kWh @ 0.20 = 2.80; export: 4 @ 0.05 = 0.20;
        # Jan peak (22:00,23:00): 10->0 (+10 kW); Feb peak (00:00 grid charge): 5->7 (-2 kW) => +8 kW @ 10 = 80.00
        self.assertEqual((res["status"], res["year1_revenue"]), ("calculated", 83.0))
        self.assertTrue(res["assumptions"]["native_self_consumption"])
        export_only = domain.PricingSpec(currency="USD", mode="export", export_rate=0.05)
        warned = calculate_economics(run, export_only, dc_kwp=10)
        self.assertEqual(warned["year1_revenue"], 0.2)
        self.assertTrue(warned["assumptions"]["export_only_on_native_self_use"])
        self.assertTrue(any("import_rate" in w for w in warned["warnings"]))

"""Synthetic in-memory SFI and W1 constructor proofs, without simulator I/O."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import localcontext
from hashlib import sha256
import unittest

from pvsyst_auto import domain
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
        keys = ("E_Grid", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "GlobInc", "WindVel")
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
            domain.ProposedWiring(topology, ("approval",), None), None, CLEAR,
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
        cls.policy = domain.ConstraintPolicy(ledger, (), (), ("native_readback",), 3, ("a", "b"), None, CLEAR)
        candidates = domain.CandidatePlan("a", cls.first), domain.CandidatePlan("b", cls.second)
        cls.plan = domain.StudyPlan(REQUEST, cls.policy, candidates, "approval", None)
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
            ("preview", "study_only_authority", "study", "plane", "east", "study_only"),
            ("approval", "authorization", "study", "project", "site", "approved"),
            ("basis", "zero_loss_comparison_basis", "yield", "project", "site", "approved"),
        )
        facts = tuple(domain.CandidateFact(key, "row:" + key, "inputs", "current", field, str(value), value,
                                           domain.FIELD_SPECS[field].unit, field, condition, subject, scope)
                      for key, field, value, scope, subject, condition in rows)
        return domain.EvidenceLedger((source,), facts, "design", "site", ("approval", "basis", "preview"),
                                     tuple(item.fact_id for item in facts), (), (), (), (), ("parsed",), CLEAR)

    @staticmethod
    def receipt(execution, launch, grid, loss=(0, 0, 0)):
        model = execution.model
        output = execution.output
        stamps = tuple(output.start_utc + index * output.cadence_seconds for index in range(output.interval_count))
        values = {"E_Grid": grid, "EArray": (5, 5, 5), "IL_Imax": loss, "IL_Pmax": loss, "EGrdLim": (1, 1, 1)}
        series = tuple(domain.IntervalSeries(name, "kWh", stamps, values[name]) for name in output.required_variables)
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
        self.sensitivity = domain.HoldSet((domain.Hold(
            "sensitivity_only", "east", "plane", ("recommend", "construct", "quote"), ("preview",),
            "document the roof section",
        ),))

    def test_screening_only_orders_never_selects(self):
        self.assertEqual(next_candidates(self.plan, (), scores=self.scores), ("b", "a"))
        self.assertEqual(next_candidates(self.plan, (), scores=self.scores[1:]), ("b", "a"))
        self.assertEqual(next_candidates(self.plan, self.bindings, scores=()), ())
        pending = adjudicate(self.plan, self.bindings[1:], settlement=(), uncertainty=0)
        self.assertEqual(pending.outcome, domain.NeedsVerification(("a",), 2))
        self.assertFalse(hasattr(pending.outcome, "selected_id"))
        result = adjudicate(self.plan, self.bindings, settlement=(), uncertainty=3.99)
        self.assertEqual(result.outcome, domain.Recommended("a", "site", 4, holds=CLEAR))
        self.assertEqual(result.budget_used, 2)
        self.assertEqual(domain.decode_record(domain.encode_record(result)), result)

    def test_uncertainty_is_inclusive_and_not_a_tie_breaker(self):
        for uncertainty in (4, 10):
            result = adjudicate(self.plan, self.bindings[::-1], settlement=(), uncertainty=uncertainty)
            self.assertEqual(result.outcome, domain.Tie(("a", "b"), uncertainty))
            self.assertEqual(result.permitted_uses, ("compare",))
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

    def test_attempts_charge_only_post_start_and_count_acquisition_once(self):
        baseline = self.receipt(self.first, "baseline", (2, 1, 1))
        attempts = (domain.Attempt("no-start", "pre_start_failure", "9" * 64),
                    domain.Attempt("timed", "timeout", "8" * 64), *baseline.attempts)
        plan = replace(self.plan, baseline=replace(baseline, attempts=attempts))
        self.assertEqual(next_candidates(plan, (), scores=self.scores), ("b",))
        partial = self.bindings[1:]
        self.assertEqual(next_candidates(plan, partial, scores=self.scores), ())
        result = adjudicate(plan, partial, settlement=(), uncertainty=0)
        self.assertEqual(result.budget_used, 3)
        self.assertEqual(result.outcome, domain.Withheld(("budget_exhausted",)))
        with self.assertRaisesRegex(ValueError, "budget exceeded"):
            next_candidates(plan, self.bindings, scores=())

    def test_zero_loss_requires_bound_independent_authority_before_spending(self):
        baseline = self.receipt(self.first, "baseline", (3, 0, 1))
        for channel in ("IL_Imax", "IL_Pmax"):
            policy = replace(self.policy, required_evidence=("native_readback", channel))
            self.assertTrue(baseline.observed_loss(channel).observed_zero)
            with self.assertRaisesRegex(ValueError, "baseline_loss_not_observed"):
                replace(self.plan, policy=policy, baseline=baseline)
            with self.assertRaisesRegex(ValueError, "required_channel_missing"):
                replace(self.plan, policy=policy)
            with self.assertRaises(ValueError):
                replace(policy, zero_loss_comparison_basis=domain.ZeroLossBasis("approval", "review"))
            basis = domain.ZeroLossBasis("basis", "compare net yield independently of clipping")
            independent = replace(policy, zero_loss_comparison_basis=basis)
            approved = replace(self.plan, policy=independent, baseline=baseline)
            self.assertEqual(next_candidates(approved, (), scores=self.scores), ("b", "a"))
            positive = self.receipt(self.first, "positive", (3, 0, 1), (0, 1, 0))
            allowed = replace(self.plan, policy=policy, baseline=positive)
            self.assertEqual(next_candidates(allowed, (), scores=()), ("a", "b"))
            self.assertNotEqual(approved.plan_sha256, allowed.plan_sha256)

    def test_missing_channel_even_with_basis_and_wrong_denominator_are_not_zero(self):
        output = replace(self.first.output, required_variables=("E_Grid", "EArray", "EGrdLim"))
        baseline = self.receipt(replace(self.first, output=output), "base", (3, 1, 1))
        policy = replace(self.policy, required_evidence=("native_readback", "IL_Imax"),
                         zero_loss_comparison_basis=domain.ZeroLossBasis("basis", "compare yield"))
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            replace(self.plan, policy=policy, baseline=baseline)
        run = self.bindings[0].receipt
        observations = tuple(replace(item, denominator_kwh=20) for item in run.readback.loss_totals)
        with self.assertRaisesRegex(ValueError, "inconsistent_results"):
            replace(run, readback=replace(run.readback, loss_totals=observations))

    def test_clipping_blockers_have_one_order_across_receipt_permutations(self):
        codes = ("required_channel_missing", "inconsistent_results", "baseline_loss_not_observed")
        holds = tuple(domain.Hold(code, "base", "project", ("compare", "recommend"), ("survey",), "Review proof")
                      for code in codes)
        first, second = self.bindings
        first = replace(first, receipt=replace(first.receipt, holds=domain.HoldSet(holds[1:])))
        second = replace(second, receipt=replace(second.receipt, holds=domain.HoldSet(holds[:1])))
        expected = tuple(code + ": Review proof" for code in codes)
        for bindings in ((first, second), (second, first)):
            with self.assertRaisesRegex(ValueError, "^" + "; ".join(expected) + "$"):
                next_candidates(self.plan, bindings, scores=())
            result = adjudicate(self.plan, bindings, settlement=(), uncertainty=0)
            self.assertEqual(result.outcome, domain.Withheld(expected))
            self.assertEqual(result.permitted_uses, ())

    def test_binding_controls_apply_before_debit_and_at_adjudication(self):
        first, second = self.bindings
        foreign = replace(first.receipt, original_request_sha256="8" * 64)
        reused = replace(second.receipt, attempts=first.receipt.attempts)
        for bad in ((replace(first, candidate_id="unknown"),), (first, first),
                    (replace(first, receipt=foreign),), (replace(first, receipt=second.receipt),),
                    (first, replace(second, receipt=reused))):
            with self.assertRaises(ValueError):
                next_candidates(self.plan, bad, scores=())
            with self.assertRaises(ValueError):
                adjudicate(self.plan, bad, settlement=(), uncertainty=0)
        for scores in ((ScreeningScore("unknown", 1),), self.scores * 2):
            with self.assertRaises(ValueError):
                next_candidates(self.plan, (), scores=scores)

    def test_missing_roof_authority_stops_before_spending(self):
        hold = domain.Hold("roof_authority_missing", "east", "plane", ("launch",), ("survey",),
                           "document the section or cite study-only authority")
        restrictions = domain.HoldSet((hold,))
        spec = replace(self.second.model.spec, family="ci_roof", holds=restrictions)
        model = replace(self.second.model, spec=spec, holds=restrictions)
        plan = replace(self.plan, candidates=(self.plan.candidates[0], domain.CandidatePlan("b", model)))
        with self.assertRaisesRegex(ValueError, "roof_authority_missing: document the section"):
            next_candidates(plan, (), scores=self.scores)
        result = adjudicate(plan, (), settlement=(), uncertainty=0)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertTrue(result.holds.prohibits("launch"))

    def test_study_only_unverified_challenger_vetoes_even_the_verified_leader(self):
        original = self.second.model.spec
        plane = replace(original.planes[0], roof_authority_id="preview")
        roof = replace(original, family="ci_roof", planes=(plane,), holds=self.sensitivity)
        model = replace(self.second.model, spec=roof, holds=self.sensitivity)
        execution = replace(self.second, model=model)
        plan = replace(self.plan, candidates=(self.plan.candidates[0], domain.CandidatePlan("b", execution)))
        self.assertEqual(next_candidates(plan, self.bindings[:1], scores=()), ("b",))
        result = adjudicate(plan, self.bindings[:1], settlement=(), uncertainty=0)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertEqual(result.holds, self.sensitivity)
        self.assertEqual(result.permitted_uses, ("compare",))
        self.assertFalse(hasattr(result.outcome, "selected_id"))

    def test_historical_receipt_and_baseline_holds_survive_identity_reuse(self):
        prior = replace(self.second, model=replace(self.second.model, holds=self.sensitivity))
        historical = replace(self.bindings[1].receipt, execution=prior, holds=self.sensitivity)
        self.assertEqual(historical.run_id, self.bindings[1].receipt.run_id)
        bindings = self.bindings[0], domain.ReceiptBinding("b", historical)
        result = adjudicate(self.plan, bindings, settlement=(), uncertainty=10)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertEqual(result.holds, self.sensitivity)
        baseline = self.receipt(prior, "prior", (0, 1, 0))
        plan = replace(self.plan, baseline=baseline)
        result = adjudicate(plan, self.bindings, settlement=(), uncertainty=0)
        self.assertEqual(result.holds, self.sensitivity)
        self.assertIsInstance(result.outcome, domain.Withheld)

    def test_only_documented_infeasibility_excludes_a_challenger(self):
        reason = domain.Finding("hard_infeasible", "east", ("survey",), "exceeds footprint")
        hold = domain.Hold("hard_infeasible", "east", "plane", ("launch",), ("survey",), "reduce capacity")
        with self.assertRaisesRegex(ValueError, "missing infeasibility hold"):
            replace(self.second.model, findings=(reason,))
        excluded = replace(self.second.model, findings=(reason,), holds=domain.HoldSet((hold,)))
        plan = replace(self.plan, candidates=(self.plan.candidates[0], domain.CandidatePlan("b", excluded)))
        self.assertEqual(next_candidates(plan, (), scores=self.scores), ("a",))
        with self.assertRaisesRegex(ValueError, "unapproved execution"):
            next_candidates(plan, self.bindings, scores=self.scores)
        decision = adjudicate(plan, self.bindings[:1], settlement=(), uncertainty=0)
        self.assertIsInstance(decision.outcome, domain.Withheld)
        self.assertIn("comparison_reference_required", decision.outcome.required_evidence[0])
        self.assertEqual(decision.holds, CLEAR)

    def test_construction_and_quote_are_independent_of_review_and_recommendation(self):
        model = self.first.model
        review = domain.Finding("review", "east", ("survey",), "confirm access")
        execution = replace(self.first, model=replace(model, findings=model.findings + (review,)))
        for code, blocked, allowed in (("construction_restricted", "construct", "quote"),
                                       ("quotation_restricted", "quote", "construct")):
            restriction = domain.Hold(code, "east", "plane", (blocked,), ("survey",), "obtain approval")
            policy = replace(self.policy, holds=domain.HoldSet((restriction,)))
            candidates = domain.CandidatePlan("a", execution), self.plan.candidates[1]
            result = adjudicate(replace(self.plan, policy=policy, candidates=candidates), self.bindings,
                                settlement=(), uncertainty=0)
            self.assertEqual(result.outcome.selected_id, "a")
            self.assertIn(allowed, result.permitted_uses)
            self.assertNotIn(blocked, result.permitted_uses)

    def test_unknown_or_reduced_restriction_is_not_accepted(self):
        hold = self.sensitivity.holds[0]
        for patch in ({"code": "unknown"}, {"prohibited_uses": ()}, {"prohibited_uses": ("recommend",)},
                      {"prohibited_uses": ("other",)}, {"evidence_ids": ()}):
            with self.assertRaises(ValueError):
                replace(hold, **patch)
        with self.assertRaises(ValueError):
            replace(self.policy, holds=None)

    def test_required_prices_must_cover_the_verified_runs_on_identical_terms(self):
        policy = replace(self.policy, required_evidence=("native_readback", "settlement"))
        plan = replace(self.plan, policy=policy)
        schedule = TariffSchedule("USD", 0, 0.6, 0.01)
        load = self.load((0, 2, 0))
        prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=load) for item in self.bindings)
        missing = adjudicate(plan, self.bindings, settlement=prices[:1], uncertainty=0)
        self.assertEqual(missing.outcome, domain.NeedsVerification(("b",), 1))
        result = adjudicate(plan, self.bindings, settlement=prices[::-1], uncertainty=1)
        self.assertEqual(result.outcome, domain.Recommended("b", "site", 55, holds=CLEAR))
        for bad in ((prices[0], prices[0]), (replace(prices[0], run_id="0" * 64),),
                    (prices[0], replace(prices[1], tariff_sha256="0" * 64)),
                    (prices[0], replace(prices[1], currency="EUR"))):
            with self.assertRaises(ValueError):
                adjudicate(plan, self.bindings, settlement=bad, uncertainty=1)

    def test_minor_unit_ranking_preserves_small_gaps_at_large_signed_offsets(self):
        plan = replace(self.plan, policy=replace(self.policy, required_evidence=("native_readback", "settlement")))
        for offset in (10 ** 700, -(10 ** 700)):
            prices = tuple(domain.Settlement(binding.receipt.run_id, "a" * 64, offset + increment, "EUR")
                           for binding, increment in zip(self.bindings, (0, 3), strict=True))
            for bindings in (self.bindings, self.bindings[::-1]):
                with self.subTest(negative=offset < 0, first=bindings[0].candidate_id):
                    result = adjudicate(plan, bindings, settlement=prices[::-1], uncertainty=2)
                    self.assertEqual(result.outcome, domain.Recommended("b", "site", 3, holds=CLEAR))
                    tie = adjudicate(plan, bindings, settlement=prices, uncertainty=3)
                    self.assertEqual(tie.outcome, domain.Tie(("b", "a"), 3))

    def test_unrepresentable_minor_unit_margin_cannot_be_rounded_into_a_claim(self):
        plan = replace(self.plan, policy=replace(self.policy, required_evidence=("native_readback", "settlement")))
        for gap in (2 ** 53 + 1, 10 ** 500):
            prices = tuple(domain.Settlement(binding.receipt.run_id, "b" * 64, amount, "USD")
                           for binding, amount in zip(self.bindings, (gap, 0), strict=True))
            with self.subTest(digits=len(str(gap))), self.assertRaises(ValueError):
                adjudicate(plan, self.bindings, settlement=prices, uncertainty=0)

    def test_different_observation_periods_block_comparison_before_spend(self):
        execution = replace(self.second, output=replace(self.second.output, start_utc=START + 3600))
        plan = replace(self.plan, candidates=(self.plan.candidates[0], domain.CandidatePlan("b", execution)))
        with self.assertRaisesRegex(ValueError, "missing_coverage"):
            next_candidates(plan, (), scores=())
        result = adjudicate(plan, (), settlement=(), uncertainty=0)
        self.assertIsInstance(result.outcome, domain.Withheld)

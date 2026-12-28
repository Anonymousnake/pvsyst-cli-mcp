"""Business acceptance of priced cashflows, PV-only screening and handover evidence."""
from datetime import datetime, timedelta
from io import BytesIO, StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.workflows._handover_scope import verify_scope
from pvsyst_auto.workflows._physical_checks import record_inverter_check
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.engineering_delivery import Inventory, build_delivery, engineering_documents
from tests.unit.workflows import test_v099_handover as handover
from tests.unit.workflows.test_v100_settlement import TERMS

from .delivery_checks import assert_public_documents, assert_staged_pricing, assert_zero_bess


FINANCE = dict(fixed_capex=600, project_life_years=1, discount_rate_pct=0, first_year_degradation_pct=0,
               annual_degradation_pct=0, tariff_escalation_pct=0, opex_escalation_pct=0)
NOON = dict(name="noon", hours=[12], import_rate=.50, export_rate=.20)
STORAGE_FINANCE = dict(FINANCE, project_life_years=2, battery_capex_per_kwh=150,
                       battery_replacement_year=2, battery_replacement_cost=90)


class StagedPricingTests(unittest.TestCase):
    def test_inclusive_sale_then_local_use_and_independent_opex_step(self):
        for through, months, ratio, buy, value in (
            ("2032-02", 5, .60, .30, 60 * .30 + 40 * .10),
            ("2032-11", 14, .25, .42, 25 * .42 + 75 * .10),
        ):
            with self.subTest(through=through):
                result = evaluate_economics(
                    scenarios=[dict(label="Roof", annual_yield_kwh=1200, annual_opex=120)],
                    financial=dict(FINANCE, project_life_years=2,
                                   opex_tiers=[dict(start_year=2, end_year=2, annual_opex=240)]),
                    calendar=dict(commissioning_month="2031-10", allow_annual_uniform_split=True, phases=[
                        dict(label="Sell", mode="feed_in", through=through, feed_in_tariff=.20),
                        dict(label="Local", mode="self_consumption_flat", self_consumption_ratio=ratio,
                             import_tariff=buy, feed_in_tariff=.10),
                    ]),
                )
                scenario = result["scenarios"][0]
                self.assertIn("uniform", " ".join(scenario["warnings"]).lower())
                financials = scenario["financials"]
                rows = financials["monthly_cashflow_schedule"]
                self.assertEqual(rows[months - 1]["calendar_month"], through)
                assert_staged_pricing(self, financials, months, value)
                for index, field, wrong, reason in ((months, "effective_tariff", .20, "unit price"),
                                                    (12, "opex", 10, "operating cost")):
                    with patch.dict(rows[index], {field: wrong}), self.assertRaisesRegex(AssertionError, reason):
                        assert_staged_pricing(self, financials, months, value)
                local = financials["calendar_summary"]["phase_breakdown"][1]
                for field, wrong, reason in (("start_month", through, "phase coverage"),
                                             ("energy_kwh", local["energy_kwh"] + 100, "phase energy"),
                                             ("gross_benefit", local["gross_benefit"] + 20, "phase benefit")):
                    with patch.dict(local, {field: wrong}), self.assertRaisesRegex(AssertionError, reason):
                        assert_staged_pricing(self, financials, months, value)

    def test_annual_total_cannot_supply_seasonality_or_hourly_prices(self):
        for uniform, phase, reason in (
            (False, dict(mode="feed_in", feed_in_tariff=.20), "allow_annual_uniform_split"),
            (True, dict(mode="tou", import_tariff=.30, feed_in_tariff=.10, tou_periods=[NOON]), "hourly CSV"),
        ):
            with self.subTest(uniform=uniform), self.assertRaisesRegex(ValueError, reason):
                evaluate_economics(scenarios=[dict(label="Roof", annual_yield_kwh=1200)], financial=FINANCE,
                                   calendar=dict(commissioning_month="2031-10", phases=[phase],
                                                 allow_annual_uniform_split=uniform))


def pv_outputs(with_load, days=365):
    source = Path("Daylight.csv")
    lines = ["date;E_Grid;E_User", ";kWh;kWh"] if with_load else ["date;E_Grid", ";kWh"]
    grid = {11: 0, 12: 2} if with_load else {0: -.5, 11: 1, 12: 4}
    for hour in range(days * 24):
        stamp = datetime(2025, 1, 1) + timedelta(hours=hour)
        reading = grid.get(stamp.hour, -1 if with_load else 0)
        lines.append(f"{stamp:%d/%m/%y %H:%M};{reading}" + (";1" if with_load else ""))
    csv = "\n".join(lines)

    def read_csv(path, mode="r", **options):
        if Path(path) != source or mode not in ("r", "rb"):
            raise AssertionError("Unexpected file access")
        return BytesIO(csv.encode()) if mode == "rb" else StringIO(csv)

    tariff = dict(mode="tou", import_tariff=.30, feed_in_tariff=.10, tou_schedule=[NOON])
    with (patch.object(Path, "is_file", lambda path: path == source),
          patch.object(Path, "open", read_csv), patch("builtins.open", read_csv)):
        evaluation = evaluate_economics(
            scenarios=[dict(label="PV", csv_name=source.name, installed_dc_kw=4, battery_kwh=0)],
            financial=STORAGE_FINANCE, tariff=tariff,
        )
        screening = optimize_bess_sizing(
            baseline_csv=source, installed_dc_kw=4, bess_kwh_values=[0], pcs_kw_values=[2, 4],
            pcs_capex_per_kw=100, financial=STORAGE_FINANCE, tariff=tariff, verbose=True,
        )
    return evaluation, screening


class ZeroBessTests(unittest.TestCase):
    def test_signed_load_and_no_load_with_night_import(self):
        for with_load, revenue, savings in ((True, 2 * .20, .30 + .50), (False, .10 + 4 * .20, -.5 * .30)):
            with self.subTest(with_load=with_load):
                evaluation, screening = pv_outputs(with_load)
                scenario = evaluation["scenarios"][0]
                assert_zero_bess(self, scenario, screening, revenue, savings)
                wrong = dict(screening["best"], year1_gross_benefit=365 * revenue)
                with (patch.dict(scenario["financials"], year1_gross_benefit=365 * revenue),
                      self.assertRaisesRegex(AssertionError, "PV benefit")):
                    assert_zero_bess(self, scenario, dict(screening, best=wrong, candidates=[wrong]), revenue, savings)
                phantom = dict(screening["best"], battery_discharge_kwh=1)
                wrong_screening = dict(screening, best=phantom, candidates=[phantom])
                with self.assertRaisesRegex(AssertionError, "battery_discharge_kwh"):
                    assert_zero_bess(self, scenario, wrong_screening, revenue, savings)
                financials = scenario["financials"]
                second_year = financials["cashflow_schedule"][1]
                for target, field, wrong_cost, reason in (
                    (financials, "capex_total", 600 + 2 * 100, "PV capital cost"),
                    (second_year, "replacement_cost", 90, "storage replacement"),
                    (second_year, "opex", 5, "unexpected operating cost"),
                ):
                    with patch.dict(target, {field: wrong_cost}), self.assertRaisesRegex(AssertionError, reason):
                        assert_zero_bess(self, scenario, screening, revenue, savings)

    def test_positive_capacity_activates_the_same_replacement_terms(self):
        result = evaluate_economics(
            scenarios=[dict(label="Storage cost control", annual_yield_kwh=1500, battery_kwh=2)],
            financial=STORAGE_FINANCE, tariff=dict(mode="feed_in", feed_in_tariff=.20),
        )
        financials = result["scenarios"][0]["financials"]
        self.assertEqual([row["replacement_cost"] for row in financials["cashflow_schedule"]], [0, 90])
        self.assertAlmostEqual(financials["capex_total"], 600 + 2 * 150)
        self.assertAlmostEqual(financials["npv"], 2 * 1500 * .20 - 600 - 2 * 150 - 90)

    def test_one_day_screening_is_not_an_annual_investment_case(self):
        evaluation, screening = pv_outputs(True, days=1)
        scenario = evaluation["scenarios"][0]
        self.assertEqual(scenario["evaluation_scope"], "interval_settlement_only")
        self.assertAlmostEqual(scenario["financials"]["year1_gross_benefit"], 1.20)
        self.assertIsNone(scenario["financials"]["npv"])
        self.assertIsNone(evaluation["best_scenario"])
        self.assertIsNone(evaluation["ranking"][0]["rank"])
        self.assertEqual(screening["recommendation"]["scope"], "screening")
        with self.assertRaisesRegex(AssertionError, "annual evidence required"):
            assert_zero_bess(self, scenario, screening, .40, .80)


def handover_documents(blocked, **extra):
    locator = "../sample.csv" if blocked else "https://fixture.invalid/data"
    detail = {"count": 3, "sunpath": "E/W", "unit": "kWh/kWp", "drawdown_pct": 5,
              "rawPayload": "OMIT_SAMPLE", "credentials": {"note": "OMIT_SAMPLE"}, "accessToken": None,
              locator: "OMIT_SAMPLE", "sourcePath": locator, "note": f"see {locator}", **extra}
    result = {
        "status": "completed",
        "verification_gate": {"suppress_headline_economics": blocked},
        "financing_summary": {"principal": 320, "terms": [detail]},
        "design_facts": {"review_required": blocked, "questions": [{"topic": "tilt", "options": [detail]}],
                         "sources": [{"id": "survey", "source_text": "OMIT_SAMPLE"}]},
        "scene_summary": {"zones": [{"arrays": [detail]}]},
        "input_handoff": {"declarations": {"basis": "survey", "customer_id": "OMIT_SAMPLE"}},
    }
    identity = {"project": "Grove.PRJ", "variant": "VC1"}
    documents = engineering_documents(Inventory(None), identity, result, {}, [], {})
    return {name: json.loads(data) for name, data in documents.items()}


class ReadinessTests(handover.HandoverFixture):
    def test_one_readback_reuses_bound_channels_limits_and_settlement(self):
        data = handover.annual(step=30)
        self.bind(data)
        definition = self.root / 'Models/Study.SFI'
        definition.parent.mkdir()
        definition.write_text('viEOutInv\nviE_Grid\nviTArray\n')
        checksum = handover.digest(definition.read_bytes())
        self.inventory.add('sfi', 'Models', definition.name, '.sfi', expected=checksum)
        self.result.update(native_consumption_verified=True, owner_settlement=TERMS.copy(),
                           wind_thermal_check={'status': 'verified', 'csv_sha256': handover.digest(data),
                                               'wind_factor': 0, 'u_factor': 24, 'issues': []})
        record_inverter_check(self.result, self.source, 2025, limit={'source': 'Test', 'max_active_kw': 2})
        summary, documents, roles = self.export()
        verify_scope(self.inventory, summary, documents)
        readback = summary['readiness']
        self.assertEqual(readback, json.loads(documents[handover.SCOPE])['readiness'])
        self.assertNotIn(TERMS['source'], json.dumps(readback, allow_nan=False))
        self.assertEqual(readback['replay']['inputs'], dict(project='Hill.PRJ', variant='VC2', sfi_name='Study.SFI',
                                                           time_step='subhour', start_date='2025.01.01', end_date='2025.12.31'))
        self.assertTrue(readback['revision']['dry_run'])
        self.assertEqual(readback['revision']['spec']['source_variant'], 'VC2')
        parity = readback['source_sfi_parity']
        self.assertEqual((parity['run_binding'], parity['replay_comparison']), ('recorded_hashes', 'not_assessed'))
        self.assertEqual((parity['sfi_sha256'], parity['csv_sha256']), (checksum, handover.digest(data)))
        self.assertEqual(parity['units']['E_Grid'], 'Wh')
        self.assertEqual(readback['ac_ceiling']['peak_kw'], roles['hourly_ac']['source_inverter_peak_kw'])
        self.assertEqual(readback['ac_ceiling']['status'], summary['physical_checks']['inverter_output_check']['status'])
        self.assertEqual(readback['thermal']['status'], 'verified')
        self.assertEqual(readback['settlement']['annual'], roles['owner_settlement']['annual'])
        self.assertEqual(readback['settlement']['status'], 'comparison_only')
        self.assertFalse(readback['settlement']['native_settlement_verified'])
        self.assertEqual(summary['owner_acceptance'], 'not_assessed')
        readback['thermal']['status'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'Conflicting handover'):
            verify_scope(self.inventory, summary, documents)

    def test_incomplete_evidence_and_conflicts_cannot_become_acceptance(self):
        self.bind(b'incomplete', bound=False)
        self.result.update(status='completed', native_consumption_verified=True, package_complete=True,
                           design_facts={'issues': [{'field': 'wiring_status'}, {'field': 'settlement_boundary'}]},
                           wind_thermal_check={'status': 'verified', 'csv_sha256': handover.digest(b'foreign')})
        summary, documents, _ = self.export()
        verify_scope(self.inventory, summary, documents)
        readback = summary['readiness']
        self.assertEqual(readback['review']['status'], 'INCOMPLETE')
        self.assertGreater(readback['review']['reserve_seconds'], 0)
        self.assertGreater(readback['review']['reserve_actions'], 0)
        self.assertEqual(readback['review']['conflict_stops'], ['settlement_boundary', 'wind_thermal_check', 'wiring_status'])
        self.assertNotIn('sfi_name', readback['replay']['inputs'])
        self.assertEqual(readback['source_sfi_parity']['run_binding'], 'unverified')
        self.assertEqual(readback['thermal']['status'], 'unverified')
        self.assertEqual(readback['settlement']['status'], 'not_assessed')
        self.assertEqual(summary['recommendation'], 'withheld')


class HandoverPrivacyTests(unittest.TestCase):
    def test_preserves_review_evidence_but_not_sources_or_blocked_finance(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                documents = handover_documents(blocked)
                assert_public_documents(self, documents)
                summary = documents["engineering/summary.json"]["engineering_summary"]
                ledger = documents["engineering/assumptions.json"]["assumptions_and_gaps"]
                self.assertIs(summary["design_facts_summary"]["review_required"], blocked)
                self.assertEqual(ledger["input_handoff"]["declarations"], {"basis": "survey"})
                self.assertEqual(ledger["design_facts"]["sources"], [{"id": "survey"}])
                public = [{"count": 3, "sunpath": "E/W", "unit": "kWh/kWp", "drawdown_pct": 5,
                           "note": "[location omitted]"}]
                self.assertEqual(ledger["design_facts"]["questions"], [{"topic": "tilt", "options": public}])
                self.assertEqual(summary["scene_summary"]["zones"][0]["arrays"], public)
                if blocked:
                    self.assertNotIn("financing_summary", summary)
                else:
                    self.assertEqual(summary["financing_summary"], {"principal": 320, "terms": public})

    def test_safe_units_and_field_names_survive_nested_redaction(self):
        documents = handover_documents(False)
        physical = documents["engineering/physical.json"]["physical_inventory"]
        detail = physical["scene_summary"]["zones"][0]["arrays"][0]
        self.assertEqual((detail["sunpath"], detail["unit"], detail["drawdown_pct"]), ("E/W", "kWh/kWp", 5))
        assert_public_documents(self, documents)

    def test_unstructured_material_and_aliases_require_redaction_or_veto(self):
        for field, value, reason in (("customerId", 41, "restricted field"),
                                     ("description", "OMIT_SAMPLE", "source material")):
            with self.subTest(field=field):
                documents = handover_documents(False, **{field: value})
                physical = documents["engineering/physical.json"]["physical_inventory"]
                detail = physical["scene_summary"]["zones"][0]["arrays"][0]
                if detail.get(field) == value:
                    with self.assertRaisesRegex(AssertionError, reason):
                        assert_public_documents(self, documents)
                else:
                    assert_public_documents(self, documents)

    def test_rejects_nested_leaks_outside_the_headline_summary(self):
        documents = handover_documents(False)
        physical = documents["engineering/physical.json"]["physical_inventory"]
        for leak, reason in (
            ({"API_KEY": None}, "restricted field"), ({"backup_password": None}, "restricted field"),
            ({"OMIT_SAMPLE": 1}, "source material"), ({"label": "OMIT_SAMPLE"}, "source material"),
            ({"https://fixture.invalid/source": 1}, "source locator"), ({"label": "../sample.csv"}, "source locator"),
        ):
            with self.subTest(reason=reason), patch.dict(physical, extra=[{"items": [leak]}]):
                with self.assertRaisesRegex(AssertionError, reason):
                    assert_public_documents(self, documents)

    def test_unfinished_run_cannot_be_handed_over(self):
        receipt = build_delivery(None, result={"status": "ready"}, spec={}, filename="Grove.zip", dry_run=True)
        self.assertEqual(receipt["status"], "blocked")
        self.assertFalse(receipt["package_complete"])
        self.assertIsNone(receipt["artifact"])

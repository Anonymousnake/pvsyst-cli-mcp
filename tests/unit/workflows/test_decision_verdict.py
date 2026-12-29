import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from pvsyst_auto.engineering._decision_economics import check_terms
from pvsyst_auto.engineering._decision_report import render_decision
from pvsyst_auto.engineering.decision import adjudicate
from tests._fixtures import write_sfi_csv


_IDS = ("base", "more_ac", "less_dc")
_BASIS = dict(source_id="study", locator="table 1", sha256="a" * 64)


def _study(*totals, cost=None, pct=0.5, hours=8760, order=None):
    ids = _IDS[:len(totals)]
    request = dict(study_id="clip", objective="incremental_npv" if cost else "net_grid_kwh",
                   authorized_variables=[dict(candidate_id=label) for label in ids[1:]],
                   uncertainty_pct=pct, uncertainty_basis=_BASIS, cost_evidence=cost, locked_constraints=[],
                   grid_evidence=dict(point="injection", quantity="active", limit_kw=100, approval=_BASIS))
    plan = dict(route="revision", request=request, order=order or sorted(ids), cli_build="test")
    rows = []
    for index, (label, grid) in enumerate(zip(ids, totals)):
        native = None if grid is None else dict(
            grid_kwh=grid, dc_kwp=50 - index, timebase_sha256="t", weather_sha256="w",
            point="injection", register="E_Grid", limit_kw=100, peak_kw=80, excess_hours=0,
            rows=hours, step_minutes=60,
        )
        rows.append(dict(candidate_id=label, native=native, economics=None, deltas=None, reason_codes=[],
                         state="verified_eligible" if native else "screened_only", constraint_checks=[],
                         screen=dict(rank=len(ids) - index, estimate_kwh=index * 200000),
                         launch_ids=[index] if native and index else []))
    starts = sum(value is not None for value in totals[1:])
    usage = dict(remaining=0, limit=starts, launches=starts, usable_count=starts,
                 verified_count=sum(value is not None for value in totals), reused_run_ids=["base"],
                 operator_active_minutes=None, machine_wait_minutes=None)
    return dict(plan=plan, plan_sha256="b" * 64, candidates=rows, usage=usage, phase="executed",
                blockers=check_terms(request=request))


def _terms():
    financial = dict(currency="EUR", project_life_years=1, discount_rate_pct=0, first_year_degradation_pct=0,
                     annual_degradation_pct=0, opex_escalation_pct=0, tariff_escalation_pct=0)
    tariff = dict(mode="tou", feed_in_tariff=0, import_tariff=0, tou_schedule=[
        dict(name="night", hours=[0], import_rate=0.5, export_rate=0),
        dict(name="day", hours=list(range(1, 24)), import_rate=0.25, export_rate=2),
    ])
    quotes = [dict(candidate_id="base", capex_total=100, annual_opex=2, basis=_BASIS),
              dict(candidate_id="more_ac", capex_total=102.001, annual_opex=3, basis=_BASIS)]
    return dict(financial=financial, tariff=tariff, tariff_basis=_BASIS, quotes=quotes,
                npv_scale_amount=200, scale_basis=_BASIS)


class DecisionVerdictTests(unittest.TestCase):
    def project(self, study, paths=None):
        original = json.loads(json.dumps(study, allow_nan=False))
        ledger = adjudicate(study=study, csv_paths=paths or {})
        self.assertEqual(study, original)
        markdown, text = render_decision(ledger=ledger)
        self.assertNotIn("\r", markdown + text)
        self.assertIn(ledger["summary"], markdown)
        verdict = ledger["verdict"]
        self.assertIn(f"Selected ID: {verdict['selected_id'] or '—'};", markdown)
        rows = list(csv.DictReader(text.splitlines()))
        expected_ids = [row["candidate_id"] for row in study["candidates"]]
        self.assertEqual([row["candidate_id"] for row in rows], expected_ids)
        for row in rows:
            self.assertEqual(row["summary"], ledger["summary"])
            self.assertEqual(row["selected_id"], verdict["selected_id"] or "")
            self.assertEqual(row["verdict"], verdict["status"])
        return verdict, ledger["study"]["candidates"], rows

    def test_decision_table(self):
        for totals, status, selected, tied in [
            ((100000, 100499, 99000), "tie", None, ["base", "more_ac"]),
            ((100000, 100500, 99000), "tie", None, ["base", "more_ac"]),
            ((100000, 100501, 99000), "recommended", "more_ac", []),
            ((100000, 100800, 100400), "tie", None, ["less_dc", "more_ac"]),
            ((100000, 98000, 99000), "recommended", "base", []),
            ((100000, 105000, None), "needs_verification", None, []),
            ((None, 105000), "needs_verification", None, []),
            ((0, 10), "withheld", None, []),
        ]:
            with self.subTest(totals=totals):
                verdict, rows, _ = self.project(_study(*totals))
                self.assertEqual((verdict["status"], verdict["selected_id"], verdict["tied_ids"]),
                                 (status, selected, tied))
                if selected:
                    self.assertEqual(verdict["scope"], "physical_only")
                    self.assertEqual(rows[1]["economics"]["pricing"], "unpriced_pending_cost_evidence")
                if totals[0] == 0:
                    self.assertIsNone(rows[1]["deltas"]["grid_pct"])

    def test_pending_and_conflict_precedence(self):
        study = _study(10, None, None)
        checks = [dict(kind="grid_injection", field="kW", status="conflict",
                       observed="42", required="40", source=None)]
        study["candidates"][1]["constraint_checks"] = checks
        study["blockers"] = ["cost_required", "grid_conflict", "cost_required"]
        verdict, _, rows = self.project(study)
        self.assertEqual(verdict["status"], "withheld")
        self.assertEqual(verdict["pending_ids"], ["less_dc", "more_ac"])
        codes = ["grid_conflict", "cost_required", "budget_exhausted", "challenger_pending"]
        self.assertEqual(verdict["reason_codes"], codes)
        self.assertEqual(json.loads(rows[1]["remaining_constraints"]), checks)
        self.assertEqual(rows[1]["grid_kwh"], "")

    def test_only_feasible_and_justified_zero(self):
        self.assertIsNone(self.project(_study(10, 20, hours=8759))[0]["selected_id"])
        study = _study(10, 10, pct=0)
        self.assertEqual(self.project(study)[0]["status"], "tie")
        study["candidates"][1]["state"] = "verified_ineligible"
        self.assertEqual(self.project(study)[0]["reason_codes"], ["only_feasible"])
        study["candidates"][0]["state"] = "verified_ineligible"
        self.assertEqual(self.project(study)[0]["reason_codes"], ["no_feasible_option"])

    def test_price_preflight(self):
        request = _study(6, 7, cost=_terms())["plan"]["request"]
        cost = request["cost_evidence"]
        self.assertEqual(check_terms(request=request), [])
        cost["quotes"].pop()
        self.assertEqual(check_terms(request=request), ["cost_required"])
        cost["tariff"]["tou_schedule"][1]["hours"].append(0)
        cost["scale_basis"] = None
        expected = ["cost_conflict", "cost_required", "uncertainty_missing"]
        self.assertEqual(check_terms(request=request), expected)
        request.update(cost_evidence=None, uncertainty_pct=0)
        self.assertEqual(check_terms(request=request), ["cost_required"])

    def test_interval_pricing_and_replay(self):
        study = _study(6, 7, cost=_terms())
        with tempfile.TemporaryDirectory() as folder:
            paths = {}
            start = datetime(2023, 1, 1)
            stamps = [(start + timedelta(hours=hour)).strftime("%d/%m/%y %H:%M") for hour in range(8760)]
            for label, export in (("base", 10), ("more_ac", 11)):
                values = [-4, export] + [0] * 8758
                paths[label] = write_sfi_csv(
                    Path(folder) / f"{label}.csv", [("E_Grid", "kWh")], zip(stamps, values),
                )
            verdict, rows, _ = self.project(study, paths)
            self.assertEqual(verdict["selected_id"], "base")
            self.assertEqual((verdict["margin"], verdict["threshold"]), (1.001, 1))
            self.assertEqual(rows[0]["economics"]["npv"], -84)
            self.assertEqual(rows[1]["deltas"]["year1_net_benefit"], 1)
            self.assertEqual(rows[1]["deltas"]["capex"], 2.001)
            self.assertEqual(rows[1]["deltas"]["npv"], -1.001)
            rows[1]["deltas"]["npv"] = rows[1]["economics"]["npv"] = 9999
            study["candidates"] = rows
            self.assertEqual(self.project(study, paths)[0], verdict)
            self.assertEqual(self.project(study)[0]["status"], "needs_verification")
            cost = _terms()
            cost["tariff"] = dict(mode="feed_in", feed_in_tariff=2, import_tariff=0.5)
            cost["quotes"].append(dict(cost["quotes"][1], candidate_id="less_dc"))
            for grid in (None, 7):
                partial = _study(6, grid, None, cost=cost, order=list(_IDS))
                priced = adjudicate(study=partial, csv_paths=paths)
                self.assertEqual(priced["study"]["candidates"][0]["economics"]["pricing"], "priced")
                self.assertEqual(priced["verdict"]["reason_codes"], ["budget_exhausted", "challenger_pending"])
                self.assertEqual(adjudicate(study=priced["study"], csv_paths=paths), priced)
            paths["base"] = paths["more_ac"]
            self.assertIn("inconsistent_results", self.project(study, paths)[0]["reason_codes"])

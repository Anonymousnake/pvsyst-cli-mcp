"""Match calendar sizing against both hand settlement and the public evaluator."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.api.runtime import ServerConfig


FINANCIAL = dict(fixed_capex=1000, project_life_years=1, discount_rate_pct=0,
                 first_year_degradation_pct=0, annual_degradation_pct=0, tariff_escalation_pct=0,
                 opex_per_kw_year=0, opex_pct_capex=0, currency="USD")
FLAT = dict(mode="self_consumption_flat", import_tariff=1, feed_in_tariff=0)
FIT = dict(mode="feed_in", feed_in_tariff=0, through="2027-06")


class CalendarParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        for folder in ("Results", "UserData"):
            (self.workspace / folder).mkdir()
        stub = self.workspace / "PVsystCLI.exe"
        stub.touch()
        self.server = create_mcp_server(config=ServerConfig(cli_path=stub, workspace=self.workspace))

    def profiles(self, noon, shift=0):
        result = ["date;E_Grid", ";kW"]
        demand = ["datetime,load_kw"]
        for index in range(8760):
            stamp = datetime(2023, 1, 1) + timedelta(hours=index)
            pv, load = noon(stamp.month) if stamp.hour == 12 else (0, 0)
            result.append(f"{stamp:%d/%m/%y %H:%M};{pv}")
            demand.append(f"{(stamp + timedelta(hours=shift)).isoformat()},{load}")
        (self.workspace / "Results" / "pv.csv").write_text("\n".join(result) + "\n", encoding="utf-8")
        (self.workspace / "UserData" / "load.csv").write_text("\n".join(demand) + "\n", encoding="utf-8")

    def call(self, name, **arguments):
        response = asyncio.run(self.server.call_tool(name, arguments))
        blocks = response[0] if isinstance(response, tuple) else getattr(response, "content", response)
        return json.loads("".join(block.text for block in blocks))

    def compare(self, phases, expected, *, commissioning="2027-01", financial=FINANCIAL, **calendar):
        common = dict(financial=financial, calendar=dict(commissioning_month=commissioning,
                      phases=phases, load_profile_csv="load.csv", **calendar))
        scenario = dict(label="PV", csv_name="pv.csv", installed_dc_kw=10)
        evaluator = self.call("pvsyst_evaluate_economics", scenarios=[scenario], **common)
        metrics = evaluator["scenarios"][0]["financials"]
        sizing = self.call("pvsyst_optimize_bess_sizing", baseline_csv="pv.csv", installed_dc_kw=10,
                           bess_kwh_values=[0, 10], pcs_kw_values=[10], strategies=["self_consumption"],
                           verbose=True, **common)
        zero, = [row for row in sizing["candidates"] if row["bess_kwh"] == 0]
        for key in ("year1_gross_benefit", "year1_demand_savings", "npv", "monthly_cashflow_schedule",
                    "cashflow_schedule", "simple_payback_years", "discounted_payback_years"):
            self.assertEqual(zero[key], metrics[key], key)
        self.assertEqual([row["gross_benefit"] for row in zero["monthly_cashflow_schedule"]], expected)
        self.assertEqual(zero["cashflow_schedule"][0]["net_cashflow"], sum(expected))
        self.assertEqual(zero["year1_gross_benefit"], sum(expected))
        self.assertEqual([row["gross_benefit"] for row in zero["phase_breakdown"]],
                         [row["gross_benefit"] for row in metrics["calendar_summary"]["phase_breakdown"]])
        return sizing, zero

    def test_half_year_coincidence_and_flat_controls(self):
        days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        for first_half in (True, False):
            self.profiles(lambda month: (10, 10 if (month <= 6) == first_half else 0))
            for phased in (True, False):
                with self.subTest(first_half=first_half, phased=phased):
                    expected = [10 * count if (month <= 6) == first_half and (not phased or month > 6) else 0
                                for month, count in enumerate(days, 1)]
                    result, zero = self.compare([FIT, FLAT] if phased else [FLAT], expected)
                    self.assertEqual(zero["npv"], sum(expected) - 1000)
                    if phased:
                        self.assertEqual(result["recommendation"]["scope"], "withheld")
                        self.assertIsNone(result["best"])
                        self.assertEqual([row["gross_benefit"] for row in zero["phase_breakdown"]], [0, sum(expected)])
                    else:
                        self.assertEqual(result["recommendation"]["selected"]["label"], result["best"]["label"])
                        self.assertEqual(result["best"]["rank"], 1)

    def test_rotated_seasons_tou_and_billed_months(self):
        self.profiles(lambda month: (4, 9) if month <= 6 else (12, 3))
        tou = dict(mode="tou", import_tariff=1, feed_in_tariff=0,
                   tou_periods=[dict(name="noon", hours=[12], import_rate=2, export_rate=0)])
        expected = [0, 0, 0, 186, 180, 186, 288, 224, 248, 240, 248, 240]
        _, zero = self.compare([dict(FIT, through="2027-09"), tou], expected, commissioning="2027-07",
                               demand_charge=dict(months=[1, 8], demand_rate_per_kw_month=10),
                               financial=dict(FINANCIAL, discount_rate_pct=12))
        self.assertEqual(zero["year1_demand_savings"], 40)
        self.assertAlmostEqual(zero["npv"], -1000 + sum(amount / 1.12 ** (index / 12)
                                                        for index, amount in enumerate(expected, 1)), delta=.01)

    def test_shifted_load_is_rejected_by_both_tools(self):
        self.profiles(lambda month: (5, 2), shift=1)
        calendar = dict(commissioning_month="2027-01", phases=[FIT, FLAT], load_profile_csv="load.csv")
        for name, args in (("pvsyst_evaluate_economics", dict(scenarios=[dict(label="pv", csv_name="pv.csv",
                                                                            installed_dc_kw=10)])),
                           ("pvsyst_optimize_bess_sizing", dict(baseline_csv="pv.csv", installed_dc_kw=10,
                                                               bess_kwh_values=[0, 10], pcs_kw_values=[10]))):
            with self.subTest(name=name), self.assertRaisesRegex(Exception, "not aligned"):
                self.call(name, calendar=calendar, financial=FINANCIAL, **args)

    def test_signed_native_load_tou_across_tariff_change(self):
        rows = ["date;E_Grid;E_User", ";kW;kW"]
        for index in range(8760):
            stamp = datetime(2023, 1, 1) + timedelta(hours=index)
            net = 0 if stamp.hour == 12 else -2
            rows.append(f"{stamp:%d/%m/%y %H:%M};{net};2")
        (self.workspace / "Results" / "pv.csv").write_text("\n".join(rows), encoding="utf-8")
        tou = dict(mode="tou", import_tariff=1, feed_in_tariff=0,
                   tou_periods=[dict(name="noon", hours=[12], import_rate=3, export_rate=0)])
        calendar = dict(commissioning_month="2027-01", phases=[FIT, tou])
        result = self.call("pvsyst_optimize_bess_sizing", baseline_csv="pv.csv", installed_dc_kw=10,
                           bess_kwh_values=[0], pcs_kw_values=[10], calendar=calendar, financial=FINANCIAL,
                           verbose=True)
        self.assertEqual(result["best"]["year1_gross_benefit"], 184 * 2 * 3)
        self.assertEqual(result["recommendation"]["selected"]["npv"], 104)

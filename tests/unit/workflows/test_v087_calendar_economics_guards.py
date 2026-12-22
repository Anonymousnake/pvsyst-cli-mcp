"""v0.87 calendar economics boundary guards."""
from __future__ import annotations

import math
import unittest

from pvsyst_auto.engineering._economics_monthly_bess import measured_annual_discharge
from pvsyst_auto.engineering._economics_monthly_bankable import settle_bankable_monthly


class CalendarEconomicsGuardTests(unittest.TestCase):
    def test_measured_discharge_rejects_nonfinite_and_bool(self):
        base = {"has_battery_discharge": True, "energy_summary": {}}
        for value in (True, False, float("nan"), float("inf"), float("-inf")):
            settlement = {**base, "energy_summary": {"battery_discharge_kwh": value}}
            self.assertEqual(measured_annual_discharge(settlement), (None, False))
        settlement = {**base, "energy_summary": {"battery_discharge_kwh": 1234.5}}
        self.assertEqual(measured_annual_discharge(settlement), (1234.5, True))

    def test_months_with_empty_annual_do_not_index_error(self):
        months = [{
            "year": 1,
            "month_index": 0,
            "gross_benefit": 100.0,
            "opex": 10.0,
            "replacement_cost": 0.0,
            "salvage_value": 0.0,
            "net_cashflow": 90.0,
        }]
        financial = {
            "project_life_years": 1,
            "discount_rate_pct": 5.0,
            "vat": {"rate_pct": 10.0, "tariff_includes_vat": True},
            "cit": {"rate_pct": 20.0, "depreciation_years": 1},
            "financing": {
                "equity_ratio_pct": 50.0,
                "loan_tenor_years": 1,
                "loan_grace_years": 0,
                "loan_interest_rate_pct": 5.0,
                "repayment_method": "equal_principal",
            },
        }
        result = settle_bankable_monthly(months, [], financial, 1000.0)
        self.assertEqual(result["annual"], [])
        self.assertTrue(math.isfinite(result["npv"]))
        self.assertEqual(len(result["months"]), 1)
        self.assertTrue(math.isfinite(result["months"][0]["net_cashflow"]))


if __name__ == "__main__":
    unittest.main()

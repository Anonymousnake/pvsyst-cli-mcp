"""v0.86 calendar BESS coverage."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta
from pvsyst_auto.engineering.economics import evaluate_economics


def _csv(path: Path) -> Path:
    rows = ["PVsyst simulated hourly results", "", "date;E_Grid;EBatDis", ";kW;kW"]
    start = datetime(1990, 1, 1)
    for i in range(8760):
        stamp = start + timedelta(hours=i)
        rows.append(f"{stamp.day:02d}/{stamp.month:02d}/90 {stamp.hour:02d}:00;1.0;0.25")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


class CalendarBessTests(unittest.TestCase):
    def _base(self, csv: str | None = None, battery: float = 0.0, aug: dict | None = None):
        scenario = {"label": "B", "annual_yield_kwh": 8760.0, "installed_dc_kw": 10.0}
        if csv is not None:
            scenario.pop("annual_yield_kwh")
            scenario["csv_path"] = csv
        if battery:
            scenario["battery_kwh"] = battery
        financial = {
            "currency": "USD", "project_life_years": 5, "fixed_capex": 1000.0,
            "battery_capex_per_kwh": 100.0,
            "bess_augmentation": aug,
        }
        calendar = {"commissioning_month": "2027-01", "allow_annual_uniform_split": True,
                    "phases": [{"mode": "feed_in", "feed_in_tariff": 0.2}]}
        return evaluate_economics(scenarios=[scenario], financial=financial,
                                 tariff={"mode": "feed_in", "feed_in_tariff": 0.2},
                                 calendar=calendar)

    def test_positive_battery_requires_hourly_csv(self):
        with self.assertRaisesRegex(ValueError, "hourly CSV"):
            self._base(battery=10.0)

    def test_augmentation_uses_measured_discharge_and_year_end_event(self):
        with tempfile.TemporaryDirectory() as td:
            path = _csv(Path(td) / "native.csv")
            result = self._base(str(path), battery=100.0, aug={
                "augmentation_years": [2], "augmentation_cost_per_kwh": 20.0})
            fin = result["scenarios"][0]["financials"]
            self.assertIn("bess_augmentation", fin)
            self.assertEqual(fin["bess_augmentation"]["augmentation_years"], [2])
            self.assertEqual(fin["calendar_summary"]["bess_augmentation_summary"]["tranche_count"], 1)
            self.assertTrue(fin["calendar_summary"]["cashflow_accounting_guard"]["passed"])
            self.assertTrue(any(row["replacement_cost"] > 0 for row in fin["cashflow_schedule"]))

    def test_zero_bess_has_no_augmentation_summary(self):
        result = self._base()
        fin = result["scenarios"][0]["financials"]
        self.assertNotIn("bess_augmentation", fin)


if __name__ == "__main__":
    unittest.main()

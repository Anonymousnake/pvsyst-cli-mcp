"""Unit tests for v0.85.0 bankable monthly phased calendar economics (VAT, CIT, Financing, Capacity/Compare)."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.engineering.economics import evaluate_economics


def _write_pv_and_load_csvs(ws: Path, *, peak_irradiance=550.0, peak_kw=80.0, hourly_load=None) -> tuple[str, str]:
    res_dir = ws / "Results"
    ud_dir = ws / "UserData"
    res_dir.mkdir(parents=True, exist_ok=True)
    ud_dir.mkdir(parents=True, exist_ok=True)
    pv_lines = [
        "PVsyst simulated hourly results",
        "",
        "date;GlobInc;E_Grid",
        ";W/m2;kW",
    ]
    load_lines = ["hour,load_kw"]
    if hourly_load is None:
        hourly_load = [120.0 if 8 <= hour <= 17 else 45.0 for hour in range(24)]
    days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    h_idx = 0
    for m_idx, nd in enumerate(days, 1):
        for d in range(1, nd + 1):
            for hr in range(24):
                h_idx += 1
                sun = math.sin(math.pi * (hr - 7) / 11.0) if 8 <= hr <= 17 else 0.0
                pv_lines.append(f"{d:02d}/{m_idx:02d}/90 {hr:02d}:00;{peak_irradiance * sun:.2f};{peak_kw * sun:.3f}")
                load_lines.append(f"{h_idx},{hourly_load[hr]:.2f}")
    (res_dir / "pv_8760.csv").write_text("\n".join(pv_lines) + "\n", encoding="utf-8")
    (ud_dir / "load_8760.csv").write_text("\n".join(load_lines) + "\n", encoding="utf-8")
    return "pv_8760.csv", "load_8760.csv"


class BankableMonthlyCalendarTests(unittest.TestCase):
    def test_vat_cit_financing_and_exact_bisection_roots(self):
        calendar = {
            "commissioning_month": "2027-01",
            "allow_annual_uniform_split": True,
            "phases": [
                {"label": "FiT", "through": "2031-12", "mode": "feed_in", "feed_in_tariff": 0.20},
                {"label": "PostFiT", "mode": "self_consumption_flat", "self_consumption_ratio": 0.8,
                 "import_tariff": 0.16, "feed_in_tariff": 0.05},
            ],
        }
        financial = {
            "currency": "USD",
            "project_life_years": 20,
            "discount_rate_pct": 7.0,
            "capex_per_kw_dc": 950.0,
            "opex_per_kw_year": 14.0,
            "vat": {
                "rate_pct": 13.0,
                "tariff_includes_vat": True,
                "deductible_capex_share": 0.85,
                "surtax_pct": 10.0,
                "opex_input_vat_pct": 6.0,
            },
            "cit": {
                "rate_pct": 25.0,
                "exempt_years": 3,
                "half_rate_years": 3,
                "depreciation_years": 15,
                "residual_value_pct": 5.0,
                "loss_carryforward_years": 5,
            },
            "financing": {
                "equity_ratio_pct": 30.0,
                "loan_tenor_years": 10,
                "loan_grace_years": 1,
                "loan_interest_rate_pct": 4.5,
                "repayment_method": "equal_principal",
            },
        }

        def evaluate(config=financial, *, sensitivity=None, **options):
            scenario = dict(label="Bankable", annual_yield_kwh=160000, installed_dc_kw=100)
            scenario.update(options)
            return evaluate_economics(scenarios=[scenario], financial=config, calendar=calendar,
                                      sensitivity=sensitivity, include_cashflow_schedule=True)["scenarios"][0]

        untaxed = {key: value for key, value in financial.items() if key not in ("vat", "cit", "financing")}
        pre_tax_npv = evaluate(untaxed)["financials"]["npv"]
        bankable = evaluate(sensitivity={"enabled": True, "variation_pct": 10})
        fin = bankable["financials"]
        self.assertLess(fin["npv"], pre_tax_npv)
        self.assertIn("tax_summary", fin)
        self.assertIn("financing_summary", fin)
        self.assertGreater(fin["tax_summary"]["total_cit"], 0.0)
        self.assertGreater(fin["tax_summary"]["total_vat_payable"], 0.0)
        self.assertIsNotNone(fin["tax_summary"]["vat_credit_exhausted_year"])
        fs = fin["financing_summary"]
        self.assertAlmostEqual(fs["equity_ratio_pct"], 30.0, places=2)
        self.assertGreater(fs["min_dscr"], 1.0)
        self.assertGreater(fs["llcr"], 1.0)
        self.assertGreater(fs["equity_irr_pct"], fin["irr_pct"])
        # Verify monthly sum matches annual net_cashflow (no double-counting!)
        ann = fin["cashflow_schedule"]
        months = fin["monthly_cashflow_schedule"]
        y1_month_sum = sum(m["net_cashflow"] for m in months[:12])
        self.assertAlmostEqual(y1_month_sum, ann[0]["net_cashflow"], places=4)
        for field, root in (("capex_total", "break_even_capex"), ("annual_yield_kwh", "break_even_yield_kwh")):
            with self.subTest(root=root):
                self.assertIsNotNone(fin[root])
                self.assertAlmostEqual(evaluate(**{field: fin[root]})["financials"]["npv"], 0.0, delta=1.0)
        # Sensitivity ran on full after-tax model
        sens = bankable.get("sensitivity")
        self.assertIsNotNone(sens)
        self.assertAlmostEqual(sens["base"]["npv"], fin["npv"], places=2)

    def test_equal_payment_financing_and_demand_capacity_compare(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            pv_csv, load_csv = _write_pv_and_load_csvs(ws)
            calendar_cap = {
                "commissioning_month": "2027-01",
                "load_profile_csv": load_csv,
                "demand_charge": {
                    "billing_mode": "capacity",
                    "demand_rate_per_kw_month": 40.0,
                    "capacity_rate_per_kva_month": 25.0,
                    "contract_capacity_kva": 180.0,
                },
                "phases": [
                    {"label": "SC", "mode": "self_consumption_flat", "import_tariff": 0.18, "feed_in_tariff": 0.05},
                ],
            }
            financial = {
                "currency": "USD",
                "project_life_years": 15,
                "discount_rate_pct": 6.5,
                "capex_per_kw_dc": 900.0,
                "opex_per_kw_year": 12.0,
                "financing": {
                    "equity_ratio_pct": 25.0,
                    "loan_tenor_years": 10,
                    "loan_grace_years": 0,
                    "loan_interest_rate_pct": 5.0,
                    "repayment_method": "equal_payment",
                },
            }
            scenario = dict(label="PV", csv_name=pv_csv, installed_dc_kw=100)
            for mode in ("capacity", "compare"):
                with self.subTest(mode=mode):
                    charge = dict(calendar_cap["demand_charge"], billing_mode=mode)
                    result = evaluate_economics(scenarios=[scenario], financial=financial, workspace=ws,
                                                calendar=dict(calendar_cap, demand_charge=charge))
                    finance = result["scenarios"][0]["financials"]
                    summary = finance["calendar_summary"]["demand_charge_summary"]
                    self.assertEqual(summary["billing_mode"], mode)
                    self.assertEqual(finance["financing_summary"]["repayment_method"], "equal_payment")
                    self.assertGreater(finance["financing_summary"]["min_dscr"], 1.0)
                    if mode == "capacity":
                        self.assertEqual(summary["recommended_mode"], "capacity")
                        self.assertAlmostEqual(summary["year1_demand_savings"], 0.0, places=4)
                        self.assertAlmostEqual(summary["annual_capacity_charge"], 12 * 180 * 25, places=2)
                    else:
                        self.assertIn(summary["recommended_mode"], ("demand", "capacity"))
                        self.assertGreater(summary["year1_demand_savings"], 0.0)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for v0.85.0 bankable monthly phased calendar economics (VAT, CIT, Financing, Capacity/Compare)."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.engineering.economics import evaluate_economics


def _write_pv_and_load_csvs(ws: Path) -> tuple[str, str]:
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
    days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    h_idx = 0
    for m_idx, nd in enumerate(days, 1):
        for d in range(1, nd + 1):
            for hr in range(24):
                h_idx += 1
                if 8 <= hr <= 17:
                    g = 550.0 * math.sin(math.pi * (hr - 7) / 11.0)
                    p = 80.0 * math.sin(math.pi * (hr - 7) / 11.0)
                    load = 120.0
                else:
                    g = 0.0
                    p = 0.0
                    load = 45.0
                pv_lines.append(f"{d:02d}/{m_idx:02d}/90 {hr:02d}:00;{g:.2f};{p:.3f}")
                load_lines.append(f"{h_idx},{load:.2f}")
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
        base_no_tax = evaluate_economics(
            scenarios=[{"label": "Base", "annual_yield_kwh": 160000.0, "installed_dc_kw": 100.0}],
            financial={k: v for k, v in financial.items() if k not in ("vat", "cit", "financing")},
            calendar=calendar,
            include_cashflow_schedule=True,
        )
        res = evaluate_economics(
            scenarios=[{"label": "Bankable", "annual_yield_kwh": 160000.0, "installed_dc_kw": 100.0}],
            financial=financial,
            calendar=calendar,
            sensitivity={"enabled": True, "variation_pct": 10.0},
            include_cashflow_schedule=True,
        )
        fin = res["scenarios"][0]["financials"]
        pre_tax_npv = base_no_tax["scenarios"][0]["financials"]["npv"]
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
        # Verify exact non-linear bisection break_even_capex gives NPV ≈ 0!
        be_capex = fin["break_even_capex"]
        self.assertIsNotNone(be_capex)
        check_capex = evaluate_economics(
            scenarios=[{"label": "CheckCapex", "annual_yield_kwh": 160000.0, "installed_dc_kw": 100.0, "capex_total": be_capex}],
            financial=financial,
            calendar=calendar,
        )
        self.assertAlmostEqual(check_capex["scenarios"][0]["financials"]["npv"], 0.0, delta=1.0)
        # Verify exact non-linear bisection break_even_yield_kwh gives NPV ≈ 0!
        be_yield = fin["break_even_yield_kwh"]
        self.assertIsNotNone(be_yield)
        check_yield = evaluate_economics(
            scenarios=[{"label": "CheckYield", "annual_yield_kwh": be_yield, "installed_dc_kw": 100.0}],
            financial=financial,
            calendar=calendar,
        )
        self.assertAlmostEqual(check_yield["scenarios"][0]["financials"]["npv"], 0.0, delta=1.0)
        # Sensitivity ran on full after-tax model
        sens = res["scenarios"][0].get("sensitivity")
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
            calendar_cmp = {
                **calendar_cap,
                "demand_charge": {**calendar_cap["demand_charge"], "billing_mode": "compare"},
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
            res_cap = evaluate_economics(
                scenarios=[{"label": "CapMode", "csv_name": pv_csv, "installed_dc_kw": 100.0}],
                financial=financial,
                calendar=calendar_cap,
                workspace=ws,
            )
            dcs_cap = res_cap["scenarios"][0]["financials"]["calendar_summary"]["demand_charge_summary"]
            self.assertEqual(dcs_cap["billing_mode"], "capacity")
            self.assertEqual(dcs_cap["recommended_mode"], "capacity")
            self.assertAlmostEqual(dcs_cap["year1_demand_savings"], 0.0, places=4)
            self.assertAlmostEqual(dcs_cap["annual_capacity_charge"], 12 * 180.0 * 25.0, places=2)

            res_cmp = evaluate_economics(
                scenarios=[{"label": "CmpMode", "csv_name": pv_csv, "installed_dc_kw": 100.0}],
                financial=financial,
                calendar=calendar_cmp,
                workspace=ws,
            )
            fin_cmp = res_cmp["scenarios"][0]["financials"]
            dcs_cmp = fin_cmp["calendar_summary"]["demand_charge_summary"]
            self.assertEqual(dcs_cmp["billing_mode"], "compare")
            self.assertIn(dcs_cmp["recommended_mode"], ("demand", "capacity"))
            self.assertGreater(dcs_cmp["year1_demand_savings"], 0.0)
            self.assertEqual(fin_cmp["financing_summary"]["repayment_method"], "equal_payment")
            self.assertGreater(fin_cmp["financing_summary"]["min_dscr"], 1.0)


if __name__ == "__main__":
    unittest.main()

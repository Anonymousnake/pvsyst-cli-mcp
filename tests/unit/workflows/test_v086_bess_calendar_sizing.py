"""Unit tests for v0.86.0 calendar-aware phased BESS sizing and feasibility study integration."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.workflows._optimize_helpers import validate_calendar_storage
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.optimize import run_feasibility_study


def _seed_pv_and_load(ws: Path) -> tuple[str, str]:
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
                    g = 600.0 * math.sin(math.pi * (hr - 7) / 11.0)
                    p = 90.0 * math.sin(math.pi * (hr - 7) / 11.0)
                else:
                    g = 0.0
                    p = 0.0
                load = 140.0 if 10 <= hr <= 21 else 40.0
                pv_lines.append(f"{d:02d}/{m_idx:02d}/90 {hr:02d}:00;{g:.2f};{p:.3f}")
                load_lines.append(f"{h_idx},{load:.2f}")
    (res_dir / "pv_8760.csv").write_text("\n".join(pv_lines) + "\n", encoding="utf-8")
    (ud_dir / "load_8760.csv").write_text("\n".join(load_lines) + "\n", encoding="utf-8")
    return "pv_8760.csv", "load_8760.csv"


class CalendarBessSizingTests(unittest.TestCase):
    def _calendar(self, load_csv: str) -> dict:
        return {
            "commissioning_month": "2027-01",
            "load_profile_csv": load_csv,
            "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 35.0},
            "phases": [
                {"label": "FiT", "through": "2031-12", "mode": "feed_in", "feed_in_tariff": 0.22},
                {
                    "label": "PostFiT_TOU",
                    "mode": "tou",
                    "import_tariff": 0.18,
                    "feed_in_tariff": 0.04,
                    "tou_periods": [
                        {"name": "Peak", "hours": [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21], "import_rate": 0.34, "export_rate": 0.04},
                        {"name": "Valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 22, 23], "import_rate": 0.07, "export_rate": 0.03},
                    ],
                },
            ],
        }

    def _financial(self) -> dict:
        return {
            "currency": "USD",
            "project_life_years": 20,
            "discount_rate_pct": 7.0,
            "capex_per_kw_dc": 900.0,
            "battery_capex_per_kwh": 220.0,
            "opex_per_kw_year": 14.0,
            "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85},
            "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 10, "loan_interest_rate_pct": 4.5},
        }

    def test_calendar_bess_sizing_dual_accounting_and_bankable(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            pv_csv, load_csv = _seed_pv_and_load(ws)
            res = optimize_bess_sizing(
                workspace=ws,
                baseline_csv=pv_csv,
                installed_dc_kw=100.0,
                bess_kwh_values=[0.0, 100.0, 200.0],
                pcs_kw_values=[50.0, 100.0],
                tariff=None,
                financial=self._financial(),
                calendar=self._calendar(load_csv),
                strategies=["tou_arbitrage"],
                dry_run=True,
                verbose=True,
            )
            self.assertTrue(res["calendar_mode"])
            self.assertEqual(res["evaluated_count"], 5)
            self.assertEqual(res["calendar_summary"]["phase_count"], 2)
            self.assertIsNotNone(res["best"])
            nonzero = [c for c in res["candidates"] if c["bess_kwh"] > 0]
            self.assertTrue(all("accounting_breakdown" in c for c in nonzero))
            self.assertTrue(all("pvsyst_native_pv_only" in c["accounting_breakdown"] for c in nonzero))
            self.assertTrue(all("extended_grid_charge_delta" in c["accounting_breakdown"] for c in nonzero))
            self.assertTrue(all("financing_summary" in c and "tax_summary" in c for c in nonzero))
            self.assertTrue(all(len(c["phase_breakdown"]) == 2 for c in res["candidates"]))

    def test_multiphase_stage2_verify_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            pv_csv, load_csv = _seed_pv_and_load(ws)
            with self.assertRaisesRegex(ValueError, "Stage 2|verify_top_k"):
                optimize_bess_sizing(
                    workspace=ws,
                    baseline_csv=pv_csv,
                    installed_dc_kw=100.0,
                    bess_kwh_values=[0.0, 100.0],
                    pcs_kw_values=[50.0],
                    tariff=None,
                    financial=self._financial(),
                    calendar=self._calendar(load_csv),
                    verify_top_k=1,
                    dry_run=True,
                )

    def test_feasibility_study_calendar_with_bess_sizing_preflight_and_exec(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            pv_csv, load_csv = _seed_pv_and_load(ws)
            spec = {
                "study_name": "CalendarBessStudy",
                "existing_csv": pv_csv,
                "installed_dc_kw": 100.0,
                "financial": self._financial(),
                "calendar": self._calendar(load_csv),
                "bess_sizing": {
                    "bess_kwh_values": [0.0, 100.0],
                    "pcs_kw_values": [50.0],
                    "strategies": ["tou_arbitrage"],
                },
            }
            validate_calendar_storage(spec)
            with self.assertRaisesRegex(ValueError, "Stage 2|verify_top_k"):
                validate_calendar_storage({**spec, "bess_sizing": {**spec["bess_sizing"], "verify_top_k": 1}})

            class _DummyStore:
                workspace = ws
                components = None

            out = run_feasibility_study(_DummyStore(), _DummyStore(), spec=spec, dry_run=True, verbose=True)
            bess_out = out.get("bess_optimization") or {}
            self.assertTrue(bess_out.get("calendar_mode"), out)
            self.assertEqual(bess_out.get("evaluated_count"), 2)


if __name__ == "__main__":
    unittest.main()

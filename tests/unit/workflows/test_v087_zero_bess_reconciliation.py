"""Zero-capacity Stage 1 must reconcile to independently settled PV cashflows."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.engineering._economics_monthly import prepare_calendar
from pvsyst_auto.engineering.economics import _validate_financial, _validate_tariff, evaluate_economics
from pvsyst_auto.results import RegularResultCsv
from pvsyst_auto.workflows import _bess_calendar
from pvsyst_auto.workflows._bess_series import load_baseline_series
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing


RULES = [dict(name="peak", hours=[12], import_rate=2.0, export_rate=0.0)]
TOU = dict(mode="tou", import_tariff=2.0, feed_in_tariff=0.0, tou_schedule=RULES)
PHASE = dict(mode="tou", import_tariff=2.0, feed_in_tariff=0.0, tou_periods=RULES)
FIN = dict(fixed_capex=1000.0, project_life_years=1, first_year_degradation_pct=0.0,
           annual_degradation_pct=0.0, discount_rate_pct=0.0, tariff_escalation_pct=0.0)
START = datetime(2023, 1, 1)


class ZeroBessReconciliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ws = Path(tmp.name)
        res = cls.ws / "Results"
        res.mkdir()
        cls.ud = cls.ws / "UserData"
        cls.ud.mkdir()
        signed = ["date;E_Grid;E_User", ";kW;kW"]
        pure = ["date;E_Grid", ";kW"]
        external = ["datetime,load_kw"]
        for i in range(8760):
            stamp = START + timedelta(hours=i)
            t = stamp.strftime("%d/%m/%y %H:%M")
            # 920 kWh consumed onsite. Remaining signed intervals are entirely grid-supplied.
            signed.append(f"{t};{0 if i < 920 else -1};1")
            pure.append(f"{t};{2 if i < 920 else 0}")
            external.append(f"{stamp.isoformat()},{1 if i < 920 else stamp.month}")
        for path, rows in ((res / "signed.csv", signed), (res / "pure.csv", pure),
                           (cls.ud / "external.csv", external)):
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def size(self, csv_name="pure.csv", tariff=None, calendar=None, **kwargs):
        return optimize_bess_sizing(workspace=self.ws, baseline_csv=csv_name,
                                   installed_dc_kw=10.0, bess_kwh_values=[0.0], pcs_kw_values=[1.0],
                                   financial=FIN, tariff=tariff, calendar=calendar, verbose=True, **kwargs)

    def test_external_calendar_and_peak_metadata(self):
        spot = dict(mode="spot", spot_price=dict(import_prices=[2.0] * 8760, export_prices=[0.0] * 8760))
        ratio = dict(commissioning_month="2023-01", phases=[dict(PHASE, self_consumption_ratio=0.5)])
        external = dict(commissioning_month="2023-01", phases=[PHASE], load_profile_csv="external.csv")
        for csv_name, tariff, calendar in (
            ("signed.csv", TOU, None), ("signed.csv", spot, None),
            ("pure.csv", dict(TOU, self_consumption_ratio=0.5), None),
            ("pure.csv", None, ratio), ("pure.csv", None, external),
        ):
            with self.subTest(csv=csv_name, mode=tariff and tariff["mode"], calendar=calendar):
                scenario = dict(label="PV", csv_name=csv_name, installed_dc_kw=10)
                result = evaluate_economics(workspace=self.ws, scenarios=[scenario], financial=FIN,
                                            tariff=tariff, calendar=calendar)
                measured = result["scenarios"][0]["financials"]["year1_gross_benefit"]
                self.assertAlmostEqual(measured, 1840.0, delta=1e-6)
                capture = nullcontext()
                if calendar is external:
                    capture = patch.object(_bess_calendar, "sweep_bess_batch_opt", wraps=_bess_calendar.sweep_bess_batch_opt)
                with capture as dispatch:
                    candidate = self.size(csv_name, tariff, calendar)["best"]
                self.assertEqual(candidate["bess_kwh"], 0.0)
                self.assertAlmostEqual(candidate["year1_gross_benefit"], measured, delta=1e-6)
                if dispatch is not None:
                    series = dispatch.call_args.kwargs["series"]
                    self.assertTrue(series["has_load"])
                    self.assertEqual(series["max_load"], 12)
                    self.assertEqual(series["base_month_peaks"], list(range(13)))

    def test_external_load_alignment_and_conflict(self):
        rows = (self.ud / "external.csv").read_text(encoding="utf-8").splitlines()
        rows[1] = rows[2]
        (self.ud / "shift.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        cal = dict(commissioning_month="2023-01", phases=[PHASE], load_profile_csv="shift.csv")
        with self.assertRaisesRegex(ValueError, "not aligned"):
            self.size(calendar=cal)
        with self.assertRaisesRegex(ValueError, "Specify either load_profile or calendar.load_profile_csv, not both"):
            self.size(calendar=cal, load_profile=dict(mode="constant", power_kw=1))

    def test_external_indexed_profiles(self):
        name = "indexed.csv"
        cal = dict(commissioning_month="2023-01", phases=[PHASE], load_profile_csv=name)
        def profile(indices):
            (self.ud / name).write_text("hour,load_kw\n" + "".join(f"{i},1\n" for i in indices), encoding="utf-8")
        for offset in (0, 1):
            with self.subTest(offset=offset):
                profile(range(offset, offset + 8760))
                self.assertEqual(self.size(calendar=cal)["best"]["year1_gross_benefit"], 1840.0)
        for indices, error in ((range(2, 8762), "sequential"),
                               ([0, 0, *range(2, 8760)], "sequential"), (range(8759), "row count")):
            with self.subTest(error=error):
                profile(indices)
                with self.assertRaisesRegex(ValueError, error):
                    self.size(calendar=cal)

    def test_cashflow_does_not_double_count_or_degrade_demand_savings(self):
        cal = dict(commissioning_month="2023-01", phases=[PHASE])
        tl = prepare_calendar(cal, FIN, None, None)
        for degradation, expected_gross in ((0.0, 120.0), (10.0, 110.0)):
            with self.subTest(degradation=degradation):
                result = _bess_calendar._evaluate_candidate_calendar_cashflow(
                    timeline=tl, phase_sims=[dict(year1_gross_benefit=120, year1_demand_savings=20)],
                    monthly_pv_kwh=[1.] * 12, pv_shares=[1. / 12] * 12,
                    fin_cfg=_validate_financial(dict(FIN, first_year_degradation_pct=degradation)),
                    dc_kw=10., bess_kwh=0., capex=1000., base_opex=0., replacements=[])
                self.assertEqual(result["year1_gross_benefit"], expected_gross)
                self.assertEqual(result["year1_demand_savings"], 20.0)

    def test_signed_grid_and_explicit_import_precedence_in_both_readers(self):
        for streaming in (False, True):
            ctx = patch.object(RegularResultCsv, "load_columnar", return_value=None) if streaming else nullcontext()
            with self.subTest(streaming=streaming), ctx:
                for extra, expected in ((False, [2., 7.]), (True, [1., 6.])):
                    path = self.ws / "Results" / f"source_{int(extra)}.csv"
                    rows = ["date;E_Grid;E_User" + (";EFrGrid" if extra else ""),
                            ";kW;kW" + (";kW" if extra else ""),
                            "01/01/23 00:00;-3;5" + (";4" if extra else ""),
                            "01/01/23 01:00;2;5" + (";1" if extra else "")]
                    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                    args = dict(tariff=_validate_tariff(TOU), load_profile=None)
                    s = load_baseline_series(path, return_stamps=True, **args)
                    self.assertEqual(list(s["pv_kw"]), expected)
                    self.assertEqual(s["pv_stamps"], [START, START + timedelta(hours=1)])
                    self.assertNotIn("pv_stamps", load_baseline_series(path, **args))

    def test_streaming_spot_rejects_shifted_start(self):
        prices = self.ws / "UserHourly"
        prices.mkdir(exist_ok=True)
        path = prices / "shifted_spot.csv"
        text = "datetime,spot_price\n" + "".join(
            f"{(START + timedelta(hours=i + 1)).isoformat()},1\n" for i in range(8760))
        path.write_text(text, encoding="utf-8")
        tariff = _validate_tariff(dict(mode="spot", spot_price=dict(csv_name=path.name)))
        with patch.object(RegularResultCsv, "load_columnar", return_value=None):
            with self.assertRaisesRegex(ValueError, "starts at.*matching baseline PV CSV"):
                load_baseline_series(self.ws / "Results" / "signed.csv", tariff=tariff,
                                     load_profile=None, workspace=self.ws)


if __name__ == "__main__":
    unittest.main()

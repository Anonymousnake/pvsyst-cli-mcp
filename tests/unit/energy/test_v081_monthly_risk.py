"""Independent scenario repricing for phased monthly projections."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.engineering.economics import evaluate_economics
from tests._fixtures import write_sfi_csv


class MonthlyRiskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        csv = Path(tmp.name).resolve() / "pv.csv"
        start = datetime(2023, 1, 1)
        write_sfi_csv(csv, [("E_Grid", "kWh")], [
            [(start + timedelta(hours=i)).strftime("%d/%m/%y %H:%M"), 1 + int(i % 24 == 12)]
            for i in range(8760)])
        cls.sc = dict(label="pv", csv_paths=[csv], csv_weights=[1.0],
                      capex_total=5000, installed_dc_kw=10, reference_ghi_kwh_m2=1000)
        cls.fin = dict(project_life_years=2, discount_rate_pct=5, upfront_opex=30,
                       opex_pct_capex=1, opex_per_kw_year=2, first_year_degradation_pct=1,
                       annual_degradation_pct=.5, opex_tiers=[dict(start_year=2, end_year=2,
                       annual_opex=100, extra_annual_opex=2)])
        cls.cal = dict(commissioning_month="2030-01", phases=[
            dict(mode="feed_in", feed_in_tariff=.2, through="2030-09"),
            dict(mode="tou", import_tariff=.5, feed_in_tariff=.3,
                 self_consumption_ratio=.4, tou_periods=[dict(name="peak", hours=[12],
                 import_rate=.9, export_rate=.7)])])

    def project(self, sc=None, fin=None, cal=None, **kw):
        return evaluate_economics(scenarios=[sc or self.sc], financial=fin or self.fin,
                                  calendar=cal or self.cal, **kw)["scenarios"][0]

    def test_tornado_matches_independent_repricing(self):
        factors = ["capex", "yield", "opex", "tariff", "discount_rate", "degradation"]
        got = self.project(sensitivity=dict(factors=factors, variation_pct=15))
        self.assertEqual(set(factors), {r["factor"] for r in got["sensitivity"]["factors"]})
        for row in got["sensitivity"]["factors"]:
            for side, scale in (("low", .85), ("high", 1.15)):
                sc, fin, cal = map(deepcopy, (self.sc, self.fin, self.cal))
                f = row["factor"]
                if f == "capex":
                    sc["capex_total"] *= scale
                elif f == "yield":
                    sc["csv_weights"] = [scale]
                elif f == "tariff":
                    for phase in cal["phases"]:
                        for key in ("import_tariff", "feed_in_tariff"):
                            if key in phase:
                                phase[key] *= scale
                        for period in phase.get("tou_periods", []):
                            for key in ("import_rate", "export_rate"):
                                period[key] *= scale
                elif f == "opex":
                    for key in ("upfront_opex", "opex_pct_capex", "opex_per_kw_year"):
                        fin[key] *= scale
                    for key in ("annual_opex", "extra_annual_opex"):
                        fin["opex_tiers"][0][key] *= scale
                elif f == "discount_rate":
                    fin["discount_rate_pct"] *= scale
                else:
                    for key in ("first_year_degradation_pct", "annual_degradation_pct"):
                        fin[key] *= scale
                with self.subTest(factor=f, side=side):
                    expected = self.project(sc, fin, cal)["financials"]
                    self.assertAlmostEqual(row[side]["npv"], expected["npv"], delta=1e-4)

    def test_quantile_reruns_and_precedence(self):
        cfg = dict(meteo_annual_variab_pct=5)
        base = self.project(p50_p90=cfg)
        risk = base["p50_p90"]
        rows = risk["financials"]
        self.assertEqual(base["financials"]["npv"], rows["P50"]["npv"])
        for key in ("annual_yield_kwh", "npv"):
            self.assertLess(rows["P90"][key], rows["P75"][key])
            self.assertLess(rows["P75"][key], rows["P50"][key])
        for p in ("P50", "P75", "P90", "P99"):
            direct = self.project(sc=dict(self.sc, csv_weights=[risk["factors_vs_sim"][p]]))
            self.assertAlmostEqual(direct["financials"]["npv"], rows[p]["npv"], delta=1e-6)
        def alt(**kw):
            return self.project(**kw)["p50_p90"]["financials"]
        self.assertEqual(rows, alt(uncertainty=cfg))
        self.assertEqual(rows, alt(fin=dict(self.fin, p50_p90=cfg)))
        self.assertEqual(rows, alt(sc=dict(self.sc, uncertainty=cfg),
                                   p50_p90=dict(meteo_annual_variab_pct=9)))

    def test_unsupported_still_blocked(self):
        for kw in ([dict(fin=dict(self.fin, **{k: {}})) for k in
                    ("vat", "cit", "financing", "bess_augmentation", "revenue_stacking")] +
                   [dict(tariff={k: {}}) for k in ("demand_charge", "spot_price", "tou_schedule")] +
                   [dict(tariff=dict(mode=k)) for k in ("spot", "tou")] +
                   [dict(sc=dict(self.sc, battery_kwh=1)), dict(monte_carlo={}),
                    dict(meter_settlement={}), dict(batch_summary_csv="x.csv")]):
            with self.subTest(kw=kw), self.assertRaisesRegex(ValueError, "calendar does not support"):
                self.project(**kw)

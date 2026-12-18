"""Independent interval settlement for an external measured load."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering._economics_monthly import prepare_calendar
from pvsyst_auto.engineering._economics_monthly_tou import _load_file, external_profile
from tests._fixtures import write_sfi_csv


class LoadCalendarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ws = Path(tmp.name).resolve()
        for folder in ("UserData", "Results"):
            (cls.ws / folder).mkdir()
        cls.pv = cls.ws / "Results" / "pv.csv"
        cls.hours = [datetime(2023, 1, 1) + timedelta(hours=i) for i in range(8760)]
        write_sfi_csv(cls.pv, [("E_Grid", "kWh")], [[t.strftime("%d/%m/%y %H:%M"), 8 if t.hour < 15 else 2]
                                                    for t in cls.hours])
        (cls.ws / "UserData/measured.csv").write_text("timestamp,load_kw\n" +
            "".join(f"{t.isoformat()},4\n" for t in cls.hours), encoding="utf-8-sig")
        write_sfi_csv(cls.ws / "Results/site.csv", [("E_User", "Wh")],
                      [[t.strftime("%d/%m/%y %H:%M"), 4000] for t in cls.hours])
        cls.sc = dict(label="pv", csv_paths=[cls.pv], installed_dc_kw=10, capex_total=40000,
                      annual_opex=0, reference_ghi_kwh_m2=1000)
        cls.fin = dict(project_life_years=2, discount_rate_pct=0, first_year_degradation_pct=0,
                       annual_degradation_pct=10, tariff_escalation_pct=0, salvage_value_pct=0)

    def calendar(self, tou=True):
        phase = dict(mode="self_consumption_flat", import_tariff=1., feed_in_tariff=.2)
        if tou:
            phase.update(mode="tou", tou_periods=[dict(name="peak", hours=[12], import_rate=3.)])
        return dict(commissioning_month="2030-01", load_profile_csv="measured.csv" if tou else "site.csv",
                    phases=[dict(mode="feed_in", through="2030-02", feed_in_tariff=.4), phase])

    def project(self, cal, sc=None, **kw):
        return evaluate_economics(workspace=self.ws, scenarios=[sc or self.sc], financial=self.fin,
                                  calendar=cal, **kw)["scenarios"][0]

    def test_hourly_ledger(self):
        for tou in (False, True):
            f = self.project(self.calendar(tou))["financials"]
            summary = f["calendar_summary"]
            y1_used, peak, ratios = 0., 0., []
            for year in range(2):
                total = used = gross = 0.
                for t in self.hours:
                    pv = (8 if t.hour < 15 else 2) * (.9 ** year)
                    fit = not year and t.month < 3
                    self_use = 0 if fit else min(pv, 4)
                    buy = 3 if tou and t.hour == 12 else 1
                    revenue = self_use * buy + (pv-self_use) * (.4 if fit else .2)
                    used += self_use
                    total += pv
                    gross += revenue
                    if not fit and t.hour == 12:
                        peak += revenue
                ratios.append(used / total)
                if not year:
                    y1_used = used
                self.assertAlmostEqual(f["cashflow_schedule"][year]["gross_benefit"], gross, places=5)
            self.assertGreater(ratios[1], ratios[0])
            self.assertEqual(summary["load_profile_summary"]["annual_load_kwh"], 4*8760)
            self.assertAlmostEqual(summary["load_profile_summary"]["year1_self_consumed_kwh"], y1_used)
            phase = summary["phase_breakdown"][-1]
            self.assertAlmostEqual(phase["energy_kwh"], phase["self_consumed_kwh"]+phase["exported_kwh"])
            if tou:
                self.assertAlmostEqual(phase["tou_period_summary"][0]["gross_benefit"], peak, places=2)

    def test_nonlinear_roots_and_risk(self):
        cal = self.calendar()
        r = self.project(cal, sensitivity=dict(variation_pct=10, factors=["capex","yield","tariff"]),
                         p50_p90=dict(meteo_annual_variab_pct=6))
        raw = 365*(15*8+9*2)
        def direct(scale):
            return self.project(cal, dict(self.sc, csv_weights=[scale]))["financials"]["npv"]
        self.assertAlmostEqual(direct(r["financials"]["break_even_yield_kwh"]/raw), 0., delta=1e-5)
        self.assertAlmostEqual(r["p50_p90"]["financials"]["P90"]["npv"],
                               direct(r["p50_p90"]["factors_vs_sim"]["P90"]), delta=1e-6)
        rows = {row["factor"]: row for row in r["sensitivity"]["factors"]}
        self.assertAlmostEqual(rows["yield"]["low"]["npv"], direct(.9), delta=1e-4)
        cheaper = self.project(cal, dict(self.sc, capex_total=.9*self.sc["capex_total"]))
        self.assertAlmostEqual(rows["capex"]["low"]["npv"], cheaper["financials"]["npv"], delta=1e-4)
        changed = deepcopy(cal)
        for phase in changed["phases"]:
            for d in [phase]+phase.get("tou_periods", []):
                for k in ("feed_in_tariff","import_tariff","import_rate","export_rate"):
                    if k in d:
                        d[k] *= .9
        self.assertAlmostEqual(rows["tariff"]["low"]["npv"], self.project(changed)["financials"]["npv"], delta=1e-4)

    def test_invalid(self):
        cal = self.calendar()
        for name in ("../load.csv", 3, "bad.txt"):
            with self.assertRaises(ValueError):
                prepare_calendar(dict(cal,load_profile_csv=name), self.fin, {}, [])
        cal["phases"][1]["self_consumption_ratio"] = .5
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            prepare_calendar(cal,self.fin,{},[])
        with self.assertRaises(FileNotFoundError):
            _load_file(self.ws, "missing.csv")
        with self.assertRaises(ValueError):
            self.project(dict(self.calendar(),allow_annual_uniform_split=True),
                         dict(label="PV",annual_yield_kwh=1000,capex_total=1000))
        for data in ("", "hour,load_kw\n0,2", "hour,load_kw\n0,-1", "hour,load_kw\n0,nan",
                     "timestamp,load_kwh\n2023-01-02T01:00,5"):
            (self.ws/"UserData/bad.csv").write_text(data,encoding="utf8")
            with self.assertRaises(ValueError):
                external_profile([self.pv],None,self.ws,"bad.csv")

    def test_subhourly_units_and_alignment(self):
        from pvsyst_auto.engineering._economics_monthly_tou import _load_rows, _check_stamp
        src = self.ws / "UserData" / "units.csv"
        for unit, value in (("W",4000), ("kW",4), ("MW",.004), ("Wh",2000),
                            ("kWh",2), ("MWh",.002)):
            src.write_text(f"info\ndate;E_Load\n;{unit}\n01/01/23 00:30;{value}\n", encoding="utf8")
            stamp, n, (factor, power), _ = next(_load_rows(src))
            self.assertEqual(n*factor*(.5 if power else 1), 2)
            _check_stamp(stamp,datetime(2023,1,1,0,30))
            with self.assertRaises(ValueError):
                _check_stamp(stamp,datetime(2023,1,1,0,0))

    def test_symlink(self):
        link = self.ws/"UserData/link.csv"
        try:
            link.symlink_to(self.ws/"UserData/measured.csv")
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            _load_file(self.ws,"link.csv")

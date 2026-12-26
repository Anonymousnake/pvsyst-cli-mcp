"""Hourly load-unit normalization and conservative spot settlement regressions."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.engineering._spot_prices import load_spot_price_series, validate_spot_price_config
from pvsyst_auto.engineering.economics import _settle_multi_csv_year1
from pvsyst_auto.workflows.bess_dispatch import resolve_hourly_csv_load


class HourlyBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "UserHourly"
        self.folder.mkdir()
        self.start = datetime(2025, 1, 1)
        self.stamps = [self.start + timedelta(hours=i) for i in range(3)]

    def load(self, header, raw, units=None):
        rows = [f"Date,Unrelated,{header}"]
        if units is not None:
            rows.append(f",,{units}")
        rows.extend(f"{s:%Y-%m-%d %H:%M},999,{v}" for s, v in zip(self.stamps, raw))
        (self.folder / "load.csv").write_text("\n".join(rows), encoding="utf-8")
        return resolve_hourly_csv_load(self.root, {"csv_name": "load.csv"}, 3, pv_stamps=self.stamps)

    def test_equivalent_hourly_power_and_energy_headers(self):
        for header, scale, units in (
            ("Load_Wh", .001, None), ("Load [Wh]", .001, None), ("Load_W", .001, None),
            ("Load_MW", 1000, None), ("Load_kW", 1, None), ("Load (MWh)", 1000, None),
            ("Load kWH", 1, None), ("Load [w]", .001, None), ("load", 1, None),
            ("E_User", 1, None), ("power", 1, None), ("E_User", .001, "[Wh]"), ("Load_W", .001, "(Wh)"),
        ):
            with self.subTest(header=header, units=units):
                self.assertEqual(self.load(header, [value / scale for value in (5, 10, 30)], units), [5, 10, 30])

    def test_explicit_unsupported_units_rejected(self):
        for header in ("Load [BTU]", "Load (MJ)", "Load [kVA]"):
            with self.subTest(header=header):
                with self.assertRaises(ValueError) as exc:
                    self.load(header, [5, 10, 30])
                self.assertEqual(str(exc.exception), f"Unsupported load unit in column header {header!r}")
        with self.assertRaisesRegex(ValueError, "(?i)conflict"):
            self.load("Load_kW", [5, 10, 30], "[W]")

    def pv_csv(self, name, columns):
        rows = ["PVsyst Simulated Data", "Project;Spot", "", "date;" + ";".join(columns),
                ";" + ";".join(["kWh"] * len(columns))]
        for i, s in enumerate(self.stamps):
            rows.append(";".join([s.strftime("%d/%m/%y %H:%M")] + [str(v[i]) for v in columns.values()]))
        path = self.root / name
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return path

    def settle(self, *column_sets):
        cfg = validate_spot_price_config({"import_prices": [.5, 2., 4.], "export_prices": [.2, .4, .8]})
        paths = [self.pv_csv(f"pv{i}.csv", cols) for i, cols in enumerate(column_sets)]
        return _settle_multi_csv_year1(paths, [1.] * len(paths), {"mode": "spot", "spot_price": cfg})

    def test_gross_export_and_load_do_not_establish_avoided_import(self):
        export = {"EToGrid": [4, 1, 0], "E_User": [10, 8, 5]}
        signed = {"E_Grid": [4, -2, 0], "E_User": [10, 8, 5]}
        explicit = dict(export, EFrGrid=[0, 2, 5])
        for sources, imported, consumed, savings, revenue in (
            ((export,), 0, 0, 0, 1.2), ((signed,), 2, 21, 37, .8),
            ((explicit,), 7, 16, 17, 1.2), ((export, signed), 2, 21, 37, 2.),
        ):
            with self.subTest(sources=sources):
                result = self.settle(*sources)
                energy = result["energy_summary"]
                self.assertEqual(energy["load_kwh"], 23 * len(sources))
                self.assertEqual(energy["grid_import_kwh"], imported)
                self.assertEqual(energy["self_consumed_kwh"], consumed)
                self.assertEqual(energy["avoided_import_savings"], savings)
                self.assertEqual(result["monthly_summary"][0]["avoided_import_savings"], savings)
                self.assertEqual(energy["export_revenue"], revenue)
                if export in sources:
                    self.assertTrue(any("uninferable" in msg for msg in result["warnings"]))
                else:
                    self.assertFalse(result["warnings"])
                if not imported:
                    self.assertEqual(energy["pv_export_kwh"], 5)
                    self.assertAlmostEqual(result["year1_gross_benefit"], 1.2)

    def test_timestamped_prices_reject_one_hour_shift(self):
        cfg = validate_spot_price_config({"csv_name": "prices.csv"})
        path = self.folder / "prices.csv"
        expected = int((self.start - datetime(1970, 1, 1)).total_seconds())
        def read_prices(shift):
            stamps = [s + timedelta(hours=shift) for s in self.stamps]
            rows = ["Timestamp,spot_price"] + [f"{s:%Y-%m-%d %H:%M},0.5" for s in stamps]
            path.write_text("\n".join(rows), encoding="utf-8")
            return load_spot_price_series(cfg, n_rows=3, workspace=self.root,
                                          expected_start_sec=expected, expected_step_sec=3600)
        self.assertEqual(list(read_prices(0)[0]), [.5, .5, .5])
        with self.assertRaisesRegex(ValueError, "starts at .*expected"):
            read_prices(1)

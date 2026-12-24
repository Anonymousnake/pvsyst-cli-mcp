import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.api import context, results
from pvsyst_auto.workflows.attachments import checked_meter_file, read_attachment
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests.unit.workflows.test_v094_blind_m4_fixes import METER_REQUEST


_HEADER = "Year;Month;Day;Hour;Minute;GHI;DHI;Tamb"
_WEATHER = "\ufeff" + "#metadata;comment,other\n" * 10 + "\n" + _HEADER + "\n;;;;;W/m2;W/m2;deg.C\n"
_METER = '"timestamp";"energy,kWh"\n2023-12-31 23:00;1\n2024-01-01 00:00;2\n'


def resolve(root, kind, path, **spec):
    source = {"id": "data", "kind": kind, "path": path}
    return resolve_design_facts(root, {**spec, "design_sources": {"sources": [source]}})


class SourcePathTests(unittest.TestCase):
    def test_normalized_sources_and_meter_request_keep_distinct_shapes(self):
        root = Path.cwd()
        path = root / "UserData/readings.csv"
        raw = b"timestamp,energy_kwh\n2023-01-01 00:00,1\n"
        with patch("pvsyst_auto.workflows._design_facts_extract.read_attachment", return_value=(path, raw)) as read:
            _, report = resolve(root, "meter", r"UserData\readings.csv", year=2024)
        read.assert_called_once_with(root, "UserData/readings.csv", limit=32 * 1024**2)
        self.assertEqual(report["facts"][0]["source"]["path"], "UserData/readings.csv")
        self.assertIn("meter_year", [issue["field"] for issue in report["issues"]])
        with patch.object(context, "cli", return_value=SimpleNamespace(workspace=root)):
            for name in ("UserData/readings.csv", r"UserData\readings.csv", "../readings.csv"):
                request = results.MeterComparisonRequest(**dict(METER_REQUEST, csv_name=name))
                with self.assertRaisesRegex(ValueError, "filename without directories.*folder='UserData'.*csv_name='readings.csv'"):
                    results.pvsyst_read_results("simulation.csv", meter_comparison=request)

    def test_workspace_relative_source_and_bare_meter_name_reach_the_same_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ("UserData", "Meteo", "Results"):
                (root / folder).mkdir()
            meter = root / "UserData/readings.csv"
            meter.write_text("timestamp,energy_kwh\n2023-01-01 00:00,1\n", encoding="utf-8")
            (root / "Meteo/weather.csv").write_text(_WEATHER, encoding="utf-8")
            for separator in ("/", "\\"):
                _, report = resolve(root, "meter", f"UserData{separator}readings.csv", year=2024)
                self.assertEqual(report["sources"][0]["path"], "UserData/readings.csv")
                self.assertIn("meter_year", [issue["field"] for issue in report["issues"]])
                weather, report = resolve(root, "weather", f"Meteo{separator}weather.csv")
                self.assertEqual(weather["weather"], {"mode": "csv", "csv_name": "weather.csv"})
                self.assertEqual(report["sources"][0]["header"], _HEADER)
            _, missing = resolve(root, "meter", "readings.csv")
            self.assertIn("UserData/readings.csv", missing["issues"][0]["message"])
            request = results.MeterComparisonRequest(**dict(METER_REQUEST, csv_name="readings.csv"))
            compared = {"expected_intervals": 1, "paired_intervals": 1, "meter": {}}
            with patch.object(context, "cli", return_value=SimpleNamespace(workspace=root)), patch(
                    "pvsyst_auto.engineering.meter_comparison.compare_meter", return_value=compared) as compare:
                results.pvsyst_read_results("simulation.csv", meter_comparison=request)
                self.assertEqual(compare.call_args.args[1], meter.resolve())
                self.assertEqual(compared["meter"]["folder"], "UserData")
                self.assertEqual(compared["meter"]["csv_name"], "readings.csv")

    def test_wrong_shapes_traversal_and_reparse_points_are_not_stripped(self):
        for path in ("../data.csv", "UserData/../data.csv", r"UserData\.\data.csv", "UserData//data.csv",
                     "/data.csv", r"C:\data.csv", " data.csv", "data.csv:stream"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                read_attachment(Path.cwd(), path)
        for name in ("UserData/readings.csv", r"UserData\readings.csv", "../readings.csv", "elsewhere/readings.csv"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "folder='UserData'.*csv_name='readings.csv'"):
                checked_meter_file(Path.cwd(), "UserData", name)
        for reparse in ("UserData", "readings.csv"):
            with patch("pvsyst_auto.workflows.attachments.is_reparse_point", side_effect=lambda path: path.name == reparse):
                with self.assertRaisesRegex(ValueError, "reparse"):
                    checked_meter_file(Path.cwd(), "UserData", "readings.csv")
                with self.assertRaisesRegex(ValueError, "reparse"):
                    read_attachment(Path.cwd(), "UserData/readings.csv")

    def test_bounded_quote_aware_weather_header_and_meter_boundary(self):
        root = Path.cwd()
        for header in (_HEADER, _HEADER + ';"notes, units"', _HEADER.replace(";", ",") + ',"notes; units"'):
            raw = _WEATHER.replace(_HEADER, header).encode()
            with patch("pvsyst_auto.workflows._design_facts_extract.read_attachment", return_value=(root / "Meteo/weather.csv", raw)):
                spec, report = resolve(root, "weather", "Meteo/weather.csv")
            self.assertEqual(report["issues"], [])
            self.assertEqual(report["sources"][0]["header_line"], 12)
            self.assertEqual(report["facts"][0]["source"]["line"], 12)
            self.assertEqual(report["sources"][0]["header"], header)
            self.assertEqual(spec["weather"]["csv_name"], "weather.csv")
        for bad in ("#empty\n", "Year;Month,Day;Hour;GHI", _HEADER + ";ghi", _HEADER + ";;wind", _HEADER + ';"open',
                    'Date;other', 'Date;GH"I";Tamb', "Month;Hour;GHI", "#meta\n" * 200 + _HEADER,
                    "#" + "a" * 65536 + "\n" + _HEADER):
            with patch("pvsyst_auto.workflows._design_facts_extract.read_attachment", return_value=(root / "Meteo/weather.csv", bad.encode())):
                spec, report = resolve(root, "weather", "Meteo/weather.csv")
            self.assertTrue(report["issues"])
            self.assertNotIn("weather", spec)
        with patch("pvsyst_auto.workflows._design_facts_extract.read_attachment", return_value=(root / "UserData/m.csv", _METER.encode())):
            _, report = resolve(root, "meter", "UserData/m.csv")
        self.assertEqual(report["sources"][0]["detected_years"], [2023, 2024])
        self.assertNotIn("meter_year", report["resolved"])

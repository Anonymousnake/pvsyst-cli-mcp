import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._weather_csv_routing import classify_csv_entry
from pvsyst_auto.workflows.design_facts import resolve_design_facts


def weather_csv(rows=()):
    lines = ["timestamp,ghi,tamb,wind_ms,status"]
    lines.extend(rows)
    return ("\n".join(lines) + "\n").encode("utf-8")


def hourly_rows(count, *, start=datetime(2024, 1, 1)):
    return [f"{start + timedelta(hours=index):%Y-%m-%dT%H:%M:%S},{index % 100},-5,2,normal" for index in range(count)]


class WeatherCsvRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        (self.workspace / "Meteo").mkdir()
        (self.workspace / "UserData").mkdir()

    def write_csv(self, relative, raw):
        path = self.workspace / relative
        path.write_bytes(raw)
        return path

    def source(self, path, raw):
        return {
            "id": "weather",
            "path": path.relative_to(self.workspace).as_posix(),
            "kind": "design",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    def test_semicolon_and_classic_pvsyst_weather_formats_route(self):
        samples = (
            b"stamp_start;ghi_wm2;dhi_wm2;tair_c;wind_ms\n"
            b"2024-01-01 00:00:00;0;0;-5;2\n2024-01-01 01:00:00;0;0;-5;2\n2024-01-01 02:00:00;0;0;-5;2\n",
            b"Month;Day;Hour;GHI;DHI;Tamb;WindVel\n"
            b"1;1;1;0;0;-5;2\n1;1;2;0;0;-5;2\n1;1;3;0;0;-5;2\n",
        )
        for index, raw in enumerate(samples):
            path = self.write_csv(f"Meteo/format{index}.csv", raw)
            with self.subTest(index=index):
                self.assertEqual(classify_csv_entry(self.source(path, raw), path, raw, self.workspace)["kind"], "weather")

    def test_omitted_kind_uses_same_weather_source_for_ground_and_house(self):
        raw = weather_csv(hourly_rows(3))
        path = self.write_csv("Meteo/defaulted.csv", raw)
        entry = self.source(path, raw)
        entry.pop("kind")

        _, ground = resolve_design_facts(self.workspace, {"design_sources": {"sources": [entry]}})
        self.assertFalse(ground["issues"], ground)
        self.assertNotIn("kind", entry)
        store = type("Store", (), {"workspace": self.workspace})()
        _, house = resolve_house_design_sources(store, {"design_sources": {"sources": [entry], "inspect_only": True}})
        for route, report in (("ground", ground), ("house", house)):
            with self.subTest(route=route):
                self.assertEqual(report["sources"][0]["kind"], "weather")
                self.assertEqual(report["sources"][0]["sha256"], entry["sha256"])

    def test_recorder_requires_a_matching_ordered_station_key_even_for_explicit_weather(self):
        header = "interval_start,CH11,CH14,CH07,CH08,station"
        rows = [f"2023-01-01 {hour:02}:00,0,0,4,2,AB" for hour in range(3)]
        raw = "\n".join([header, *rows]).encode()
        entry = self.source(self.write_csv("Meteo/logger.csv", raw), raw)
        key = (f"Meteo/logger.csv | {header}\nIn order: start of hour YYYY-MM-DD HH:MM, horizontal diffuse W/m2, "
               "horizontal global W/m2, ambient degC, wind m/s, station ID. Comma separated, UTF-8.")
        for kind in ("design", "weather"):
            for text in (key, "", key.replace("logger.csv", "other.csv"), key.replace("CH14", "CH19"),
                         key.replace("W/m2", "kWh"), key.replace("diffuse", "global")):
                with self.subTest(kind=kind, text=text):
                    sources = [dict(entry, kind=kind), {"id": "station", "kind": "weather", "text": text}]
                    _, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": sources}})
                    self.assertEqual("weather.csv_name" in report["resolved"], text == key)
                    if text == key:
                        self.assertFalse(report["issues"], report["issues"])
                        self.assertEqual(report["sources"][0]["channel_mapping"]["GHI"], "CH14")
                        self.assertEqual(report["sources"][0]["sha256"], entry["sha256"])
                    elif kind == "weather":
                        self.assertTrue(report["issues"])

    def test_oversized_default_design_csv_routes_before_document_budget(self):
        rows = hourly_rows(8760)
        rows[:3] = [f"2024-01-01T{hour:02}:00:00,-3,-18,-1,normal" for hour in range(3)]
        raw = weather_csv(rows)
        self.assertGreater(len(raw), 300_000)
        path = self.write_csv("Meteo/year.csv", raw)
        entry = self.source(path, raw)
        routed = classify_csv_entry(entry, path, raw, self.workspace)
        self.assertEqual(routed["kind"], "weather")
        self.assertEqual(routed["sha256"], entry["sha256"])
        self.assertEqual(entry["kind"], "design")
        self.assertIsNot(routed, entry)

        _, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": [entry]}})

        self.assertFalse(report["issues"], report)
        self.assertEqual(report["sources"][0]["kind"], "weather")
        self.assertEqual(report["sources"][0]["sha256"], entry["sha256"])
        self.assertEqual(report["sources"][0]["header_line"], 1)
        self.assertIn("timestamp", report["sources"][0]["header"])

    def test_wrong_folder_keeps_weather_kind_and_existing_guidance(self):
        raw = weather_csv(hourly_rows(3))
        path = self.write_csv("UserData/weather.csv", raw)
        entry = self.source(path, raw)
        for kind in ("meter", "schedule", "single_line"):
            with self.subTest(explicit=kind):
                self.assertEqual(classify_csv_entry(dict(entry, kind=kind), path, raw, self.workspace)["kind"], kind)

        _, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": [entry]}})

        self.assertEqual(report["sources"][0]["kind"], "weather")
        self.assertTrue(any("Meteo/weather.csv" in item["message"] for item in report["issues"]))


if __name__ == "__main__":
    unittest.main()

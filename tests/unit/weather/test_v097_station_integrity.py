"""Declared station CSV integrity and native import provenance."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.weather.preparation import load_weather_manifest, prepare_weather
from pvsyst_auto.workflows.design_facts import resolve_design_facts


HEADER = "sample,total,diffuse,air,flag,Wind_ms"
FIRST_ROW = "2023-01-01T00:00,0,0,14,ok,3"
LOGGER = "record_time,CH19,CH03,CH14,CH08,station_id"
LEGEND = ("record_time = interval start YYYY-MM-DD HH:MM; CH19 = horizontal global W/m2; "
          "CH03 = horizontal diffuse W/m2; CH14 = ambient degC; CH08 = wind m/s; station_id = station ID.")


def station_format(offset=330, *, auxiliary=None, **changes):
    fields = dict(
        site=dict(name="Hill", country="AU", data_source="Synthetic", latitude=-25, longitude=132,
                  altitude_m=300, utc_offset_minutes=offset),
        columns=dict(ghi=dict(column="total", unit="W/m2"), dhi=dict(column="diffuse", unit="W/m2"),
                     temperature=dict(column="air", unit="degC")),
        quality=dict(column="flag", valid_values=["ok"]), timestamp_column="sample",
        source_utc_offset_minutes=offset, interval_label="start",
    )
    if auxiliary:
        fields["columns"][auxiliary] = dict(column="sensor", unit="W/m2")
    return WeatherSourceFormat.model_validate({**fields, **changes})


def hourly_text(year, delimiter=",", *, leap_only=False, auxiliary=False):
    rows = [HEADER.replace("flag,", "flag,sensor,") if auxiliary else HEADER]
    stamp = datetime(year, 1, 1)
    while stamp.year == year:
        if ((stamp.month, stamp.day) == (2, 29)) == leap_only:
            total = 250 if 7 <= stamp.hour < 17 else 0
            suffix = f"{total // 2},3" if auxiliary else "3"
            rows.append(f"{stamp.isoformat(timespec='minutes')},{total},{total // 5},14,ok,{suffix}")
        stamp += timedelta(hours=1)
    return "\n".join(rows).replace(",", delimiter) + "\n"


def write_site(name, latitude, longitude, monthly, target, **options):
    with monthly.open(newline="") as stream:
        series = zip(*list(csv.reader(stream, delimiter=";"))[2:])
        fields = [key + "=" + ",".join(values) + ",0" for key, values in zip(("GlobalH", "TAmb", "DiffuseH"), series)]
    target.write_text(f"PVObject_=pvSite\nSite={name}\nCountry=AU\nLatitude={latitude}\nLongitude={longitude}\n"
                      f"Altitude={options['altitude']}\nTimeZone={options['timezone']:.1f}\nHLeg=True\n"
                      + "\n".join(fields) + "\nEnd of PVObject pvSite\n", encoding="utf-8")
    return {"warnings": []}


def write_met(normalized, mef, site, target, **options):
    target.write_text("PVObject_=pvMeteo\n  IsSourceUt=False\n  PVObject_SiteMet=pvSite\n"
                      "    HLeg=True\n    TimeZone=5.5\n  End of PVObject pvSite\nEnd of PVObject pvMeteo\n",
                      encoding="utf-8")
    return {"warnings": [], "diagnostics": ""}


class StationIntegrityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "Meteo" / "series.csv"
        self.source.parent.mkdir()
        (self.root / "Sites").mkdir()
        self.cli = MagicMock(workspace=self.root)
        self.cli.create_site_details.side_effect = write_site
        self.cli.convert_meteo_details.side_effect = write_met

    def prepare(self, spec, *, year=2023, dry_run=True):
        return prepare_weather(self.cli, csv_name=self.source.name, year=year, country_code="AU",
                               sit_name="Hill.SIT", met_name="Hill.MET", step_minutes=60, dry_run=dry_run,
                               time_basis="local_standard_interval_start", source_format=spec)

    def assert_blocked(self, text, issue, spec=None):
        self.source.write_text(text, encoding="utf-8")
        result = self.prepare(spec or station_format())
        self.assertEqual(result["status"], "blocked")
        self.assertIn(issue, " ".join(result["issues"]))
        self.cli._require.assert_not_called()
        self.assertEqual(list(self.root.rglob("*.*")), [self.source])

    def intake(self, header, *keys, kind="design", wind="2"):
        rows = [f"2023-01-01 {hour:02}:00,100,20,14,{wind},ABC" for hour in range(3)]
        self.source.write_text("\n".join([header, *rows]), encoding="utf-8")
        sources = [{"id": "year", "kind": kind, "path": "Meteo/series.csv"}]
        sources.extend({"id": f"key{index}", "kind": "weather", "text": key} for index, key in enumerate(keys))
        return resolve_design_facts(self.root, {"design_sources": {"sources": sources}})[1]

    def test_named_station_and_ordered_logger_route_with_original_column_names(self):
        named = "interval_start,GHI_Wm2,DHI_Wm2,Tamb_C,Wind_ms,station_id"
        key = f"Meteo/series.csv | {LOGGER}\n{LEGEND}"
        named_key = key
        for channel, column in zip(LOGGER.split(","), named.split(",")):
            named_key = named_key.replace(channel, column)
        for header, keys in ((named, ()), (named, (named_key,)), (LOGGER, (key,)),
                             ("Interval Start,ch19,CH 03,ch14,CH08,Station", (key, key.replace(",", ", ").upper()))):
            with self.subTest(header=header):
                report = self.intake(header, *keys)
                self.assertFalse(report["issues"], report["issues"])
                self.assertIn("weather.csv_name", report["resolved"])
                source = report["sources"][0]
                self.assertEqual(source["kind"], "weather")
                if keys:
                    self.assertEqual(source["channel_mapping"], dict(zip(
                        ("GHI", "DHI", "Tamb", "WindVel"), header.split(",")[1:-1])))
                    self.assertEqual(source["station_key"]["line"], 1)
        self.assertNotIn("weather.csv_name", self.intake(named + ",GHI", kind="weather")["resolved"])
        self.assertTrue(self.intake(named, named_key.replace("global", "diffuse"))["issues"])
        conflict = self.intake(named, "Weather CSV: other.csv")
        self.assertEqual(conflict["conflicts"][0]["field"], "weather.csv_name")

    def test_station_key_cannot_override_order_roles_units_or_finite_values(self):
        key = f"Meteo/series.csv | {LOGGER}\n{LEGEND}"
        swapped = LEGEND.replace("global", "temp").replace("diffuse", "global").replace("temp", "diffuse")
        self.assertTrue(self.intake(LOGGER.replace("CH19,CH03", "CH03,CH19"), key)["issues"])
        for keys in ((), (key.replace("CH03,", ""),),
                     (key.replace("CH03 =", "CH19 ="),), (key.replace("global", "diffuse"),),
                     (key.replace("W/m2", "kWh"),), (key, key.replace(LEGEND, swapped))):
            with self.subTest(keys=keys):
                report = self.intake(LOGGER, *keys, kind="design" if keys else "weather")
                self.assertTrue(report["issues"])
                self.assertNotIn("weather.csv_name", report["resolved"])
        self.assertTrue(self.intake(LOGGER, key, kind="weather", wind="NaN")["issues"])

    def test_station_id_is_disclosed_without_warning_about_a_lost_measurement(self):
        data = hourly_text(2023).replace("Wind_ms", "station_id").replace(",ok,3", ",ok,ABC")
        self.assert_blocked(data.replace("ABC", "XYZ", 1), "conflicting station ID")
        self.source.write_text(data, encoding="utf-8")
        result = self.prepare(station_format(), dry_run=False)
        self.assertEqual(result["station_source"]["unmapped_columns"], ["station_id"])
        _, report, warnings = load_weather_manifest(self.root, "Hill_weather.json", 2023, "Hill.SIT", "Hill.MET")
        self.assertEqual(report["station_source"]["unmapped_columns"], ["station_id"])
        self.assertNotIn("station_id", " ".join(result["warnings"] + warnings))

    def test_each_declared_measure_requires_a_numeric_observation(self):
        for index, role in enumerate(("GHI", "DHI", "Tamb"), 1):
            with self.subTest(role=role):
                values = FIRST_ROW.split(",")
                values[index] = "  "
                self.assert_blocked(f"{HEADER}\n{','.join(values)}\n", role + " is missing or nonnumeric")
        for role in ("dni", "poa"):
            for cell in ("  ", "NaN", '"2,5"'):
                with self.subTest(role=role, cell=cell):
                    self.assert_blocked(f"{HEADER},sensor\n{FIRST_ROW},{cell}\n", role.upper() + " is missing or nonnumeric",
                                        station_format(auxiliary=role))


    def test_exact_declared_shift_and_provenance_only_role(self):
        rows = ["yr,mo,dy,hr,min,total,diffuse,air,flag,sensor,Wind_ms"]
        first = datetime(2022, 12, 31, 23, 30)
        for index in range(8760):
            label = first + timedelta(hours=index)
            rows.append(f"{label:%Y,%m,%d,%H,%M},100,20,14,ok,65,")
        self.source.write_text("\n".join(rows), encoding="utf-8")
        spec = station_format(auxiliary="poa", timestamp_column=None, source_utc_offset_minutes=300,
                              calendar=dict(year="yr", month="mo", day="dy", hour="hr", minute="min"))
        result = self.prepare(spec)
        self.assertEqual(result["status"], "ready", result["issues"])
        self.assertEqual(result["station_source"]["not_imported_roles"], ["POA"])
        self.assertEqual(result["station_source"]["unmapped_columns"], ["Wind_ms"])
        warnings = " ".join(result["warnings"])
        self.assertIn("POA", warnings)
        self.assertNotIn("DNI", warnings)
        self.assertIn("Wind_ms", warnings)
        self.assertNotIn("POA", result["mapping"])

    def test_declared_hour_start_full_year_and_unmapped_wind(self):
        for delimiter, minutes in ((",", 330), (";", -210), (",", 306)):
            with self.subTest(delimiter=delimiter, minutes=minutes):
                raw = hourly_text(2023, delimiter).encode("utf-8-sig")
                self.source.write_bytes(raw)
                result = self.prepare(station_format(minutes, delimiter=delimiter))
                self.assertEqual(result["status"], "ready", result["issues"])
                self.assertEqual(result["inspection"]["rows"], 8760)
                self.assertEqual(float(result["inspection"]["metadata"]["#Time Zone"]), minutes / 60)
                station = result["station_source"]
                self.assertEqual(station["original"]["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(station["quality_counts"], {"valid": 8760})
                self.assertEqual(station["native_import_roles"], ["GHI", "DHI", "Tamb"])
                self.assertEqual(set(result["mapping"]), set(station["native_import_roles"]))
                self.assertEqual(station["unmapped_columns"], ["Wind_ms"])
                self.assertTrue(any("Wind_ms" in warning and "not imported" in warning for warning in result["warnings"]))
                self.assertEqual(self.source.read_bytes(), raw)
                self.cli.create_site_details.assert_not_called()

    def test_supplement_rows_and_manifest_identity(self):
        supplement = self.source.with_name("leap.csv")
        spec = station_format(auxiliary="dni", feb29_csv_name=supplement.name)
        extra = hourly_text(2024, leap_only=True, auxiliary=True).replace("Wind_ms", "gust")
        self.source.write_text(hourly_text(2024, auxiliary=True), encoding="utf-8")
        for ending in ("", ",3,4"):
            with self.subTest(ending=ending):
                supplement.write_text(extra.removesuffix(",3\n") + ending, encoding="utf-8")
                blocked = self.prepare(spec, year=2024)
                self.assertEqual(blocked["status"], "blocked")
                self.assertIn("leap.csv line 25: CSV row length", " ".join(blocked["issues"]))
        supplement.write_text(extra.replace("02-29", "02-28"), encoding="utf-8")
        self.assertIn("only intervals", " ".join(self.prepare(spec, year=2024)["issues"]))
        supplement.write_text(extra, encoding="utf-8")
        result = self.prepare(spec, year=2024, dry_run=False)
        self.assertEqual(result["status"], "needs_review", result.get("error"))
        self.assertTrue(result["source_preserved"])
        station = result["station_source"]
        self.assertEqual(station["original"]["feb29"]["sha256"], hashlib.sha256(supplement.read_bytes()).hexdigest())
        self.assertEqual(station["quality_counts"], {"valid": 8760, "supplement_valid": 24})
        canonical = Path(result["artifacts"]["station_canonical"]).read_bytes()
        self.assertEqual(result["source"]["sha256"], hashlib.sha256(canonical).hexdigest())
        self.assertNotIn(b"Wind_ms", canonical)
        inputs = (self.root, "Hill_weather.json", 2024, "Hill.SIT", "Hill.MET")
        _, report, warnings = load_weather_manifest(*inputs)
        self.assertEqual(report["station_source"]["unmapped_columns"], ["Wind_ms", "gust"])
        self.assertTrue(any("Wind_ms" in warning and "gust" in warning for warning in warnings))
        self.assertEqual(report["station_source"]["not_imported_roles"], ["DNI"])
        self.assertTrue(any("DNI" in warning and "not imported" in warning for warning in warnings))
        self.assertNotIn("POA", " ".join(warnings))
        supplement.write_text(extra + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed: station_feb29"):
            load_weather_manifest(*inputs)

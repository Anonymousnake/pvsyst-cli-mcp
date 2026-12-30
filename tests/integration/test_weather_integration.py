"""Annual weather round trips across native formatting and extraction."""

from dataclasses import replace
from hashlib import sha256
import unittest

from pvsyst_auto.domain import WeatherSeries, canonical_bytes
from pvsyst_auto.intake import Document, Station, inspect_documents
from pvsyst_auto.intake.weather import extract_weather
from pvsyst_auto.native import weather
from tests.support.weather_fixtures import annual


class CalendarIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = annual(2023, 330, 3600, wind=True)
        cls.leap = annual(2024, -210, 3600)

    def test_station_table_round_trip_preserves_local_starts_and_calm(self):
        data = weather.station_csv(self.common, utc_offset_minutes=330)
        lines = data.splitlines()
        self.assertEqual(lines[:6], [b"#Weather data hourly data", b"#Time step;Hour", b"#Year;2023",
                                     b"#Time Zone;5.5", b"Year;Month;Day;Hour;Minute;GHI;DHI;Tamb;WindVel",
                                     b";;;;;W/m2;W/m2;degC;m/s"])
        self.assertEqual(lines[6], b"2023;1;1;0;0;250.0;100.0;-2.0;0.0")
        self.assertEqual(lines[-1], b"2023;12;31;23;0;250.0;100.0;-2.0;1.25")
        parsed = extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600)
        self.assertEqual(parsed, replace(self.common, source_sha256=sha256(data).hexdigest()))
        site = Station("East", 24, 80, 125, 330, country="IN")
        sources = (Document("Station.json", "station", "A", canonical_bytes(site)),
                   Document("Weather.csv", "weather", "A", data))
        packet = inspect_documents("East", sources)
        self.assertEqual((packet.intake_state, packet.assurance_level), ("ready", "machine_structured"))
        self.assertEqual(packet.site(), site)
        self.assertEqual(packet.weather(), parsed)
        self.assertEqual(packet.coverage_summary()["machine_decoded"], len(packet.blocks))

    def test_station_offset_must_match_exactly_even_on_subhourly_grid(self):
        for offset in (0, 329, 390, 330.0, True):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "offset"):
                weather.station_csv(self.common, utc_offset_minutes=offset)
        source = annual(2024, 345, 1800)
        data = weather.station_csv(source, utc_offset_minutes=345)
        self.assertIn(b"#Time Zone;5.75\n", data)
        self.assertIn(b"2024;2;29;23;30;", data)
        with self.assertRaisesRegex(ValueError, "TimeZone"):
            weather.conversion_inputs(source, utc_offset_minutes=345)

    def test_fixed_offset_limits_and_one_interval_short(self):
        for year, offset, hours in ((2023, 840, 8760), (2024, -720, 8784)):
            source = annual(year, offset, 3600)
            with self.subTest(year=year):
                data = weather.station_csv(source, utc_offset_minutes=offset)
                roundtrip = extract_weather(data, utc_offset_minutes=offset, cadence_seconds=3600)
                self.assertEqual(roundtrip.timestamps_utc, source.timestamps_utc)
                self.assertEqual(len(roundtrip.timestamps_utc), hours)
                if offset == 840:
                    with self.assertRaisesRegex(ValueError, "TimeZone"):
                        weather.conversion_inputs(source, utc_offset_minutes=offset)
                short = WeatherSeries(source.source_sha256, source.timestamps_utc[:-1], 3600,
                                      source.ghi_w_m2[:-1], source.temperature_c[:-1])
                with self.assertRaisesRegex(ValueError, "missing_coverage"):
                    weather.normalize_weather(short, latitude_deg=0, calendar="gregorian")

    def test_subhourly_local_phase_and_final_interval(self):
        source = annual(2024, 330, 900)
        shifted = replace(source, timestamps_utc=tuple(start + 900 for start in source.timestamps_utc))
        with self.assertRaisesRegex(ValueError, "offset"):
            weather.station_csv(shifted, utc_offset_minutes=330)
        lines = weather.station_csv(source, utc_offset_minutes=330).splitlines()
        self.assertEqual(lines[6], b"2024;1;1;0;0;250.0;100.0;-2.0")
        self.assertEqual(lines[-1], b"2024;12;31;23;45;250.0;100.0;-2.0")


class OfflineConversionIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = annual(2023, 60, 3600, wind=True)

    def test_hourly_import_and_format_have_one_matching_wind_mapping(self):
        result = weather.conversion_inputs(self.source, utc_offset_minutes=60)
        rows = result.import_csv.splitlines()
        self.assertEqual(len(rows), 8761)
        self.assertEqual(rows[0], b"Date,GHI,DHI,Tamb,WindVel")
        self.assertEqual(rows[1], b"2023-01-01 00:00,250.0,100.0,-2.0,0.0")
        self.assertEqual(rows[-1], b"2023-12-31 23:00,250.0,100.0,-2.0,1.25")
        self.assertTrue(result.mef.startswith(b"\xef\xbb\xbfPVObject_=pvMeteoFormat\n"))
        self.assertIn(b"  VarASCIIList, list of=4 tVarASCII\n", result.mef)
        self.assertEqual(result.mef.count(b"VarIdent=WindVel"), 1)
        self.assertIn(b"VarType=WindVel\n      NoField=5\n      FieldMult=1.00000\n      UnitId=m_s", result.mef)
        self.assertTrue(result.mef.endswith(b"End of PVObject pvMeteoFormat\n"))
        self.assertEqual(result.monthly_csv.splitlines()[:3], [b"GlobH;Temp;DiffH",
                         b"kWh/m2/mth;degC;kWh/m2/mth", b"186.0;-2.0;74.4"])

    def test_subhourly_leap_boundaries_and_monthly_integrals_without_wind(self):
        source = annual(2024, -300, 900)
        normalized = weather.normalize_weather(source, latitude_deg=43, calendar="gregorian")
        result = weather.conversion_inputs(normalized, utc_offset_minutes=-300)
        rows = result.import_csv.splitlines()
        self.assertEqual(len(rows), 8784 * 4 + 1)
        self.assertEqual(rows[60 * 96], b"2024-02-29 23:45,250.0,100.0,-2.0")
        self.assertEqual(rows[60 * 96 + 1], b"2024-03-01 00:00,250.0,100.0,-2.0")
        self.assertEqual(rows[-1], b"2024-12-31 23:45,250.0,100.0,-2.0")
        months = result.monthly_csv.splitlines()
        self.assertEqual(len(months), 14)
        global_h, mean_temp, diffuse_h = map(float, months[3].split(b";"))
        self.assertEqual((global_h, mean_temp), (174, -2))
        self.assertAlmostEqual(diffuse_h, 69.6)
        self.assertIn(b"  MeasureStep=15\n", result.mef)
        self.assertIn(b"  UsesDST=False\n", result.mef)
        self.assertIn(b"  RefTimeS=LegalTime\n", result.mef)
        self.assertIn(b"  VarASCIIList, list of=3 tVarASCII\n", result.mef)
        for data in (result.mef, result.monthly_csv, result.import_csv):
            self.assertNotIn(b"WindVel", data)

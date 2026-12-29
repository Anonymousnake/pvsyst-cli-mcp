"""Annual alignment, CLI inputs and independent wind evidence without a simulator."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
import unittest
from unittest.mock import patch

from pvsyst_auto.domain import IntervalReadback, IntervalSeries, OutputContract, WeatherSeries
from pvsyst_auto.intake.weather import extract_weather
from pvsyst_auto.native import weather


def annual(year, offset, step, *, wind=False):
    first = int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) - offset * 60
    end = int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp()) - offset * 60
    starts = tuple(range(first, end, step))
    count = len(starts)
    speeds = (0.0, 1.25) * (count // 2) if wind else None
    return WeatherSeries("a" * 64, starts, step, (250,) * count, (-2,) * count, (100,) * count, speeds)


class CalendarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = annual(2023, 330, 3600, wind=True)
        cls.leap = annual(2024, -210, 3600)

    def test_complete_offset_year_preserves_every_mapped_column(self):
        with patch.object(weather, "_erbs", side_effect=AssertionError("measured DHI must not be recomputed")):
            for calendar in ("gregorian", "no_leap"):
                self.assertIs(weather.normalize_weather(self.common, latitude_deg=30, calendar=calendar),
                              self.common)
            result = weather.normalize_weather(self.leap, latitude_deg=-80, calendar="gregorian")
        self.assertEqual(len(result.timestamps_utc), 8784)
        self.assertIsNone(result.wind_m_s)

    def test_leap_day_is_neither_removed_nor_invented(self):
        with self.assertRaisesRegex(ValueError, "February 29"):
            weather.normalize_weather(self.leap, latitude_deg=0, calendar="no_leap")
        for year, length in ((2024, 8760), (2023, 8784)):
            first = int(datetime(year, 1, 1, tzinfo=UTC).timestamp())
            starts = tuple(range(first, first + length * 3600, 3600))
            invalid = WeatherSeries("a" * 64, starts, 3600, (1,) * length, (0,) * length)
            with self.subTest(year=year), self.assertRaisesRegex(ValueError, "missing_coverage"):
                weather.normalize_weather(invalid, latitude_deg=0, calendar="gregorian")

    def test_invalid_calendar_cadence_and_start_are_not_repaired(self):
        for first, step in ((0, 1200), (1, 3600), (86400, 3600), (10**20, 3600)):
            invalid = WeatherSeries("a" * 64, (first,), step, (0,), (20,))
            with self.subTest(first=first), self.assertRaises(ValueError):
                weather.normalize_weather(invalid, latitude_deg=0, calendar="gregorian")
        with self.assertRaisesRegex(ValueError, "calendar"):
            weather.normalize_weather(self.common, latitude_deg=0, calendar="solar")
        for latitude in (-91, 91, float("nan"), float("inf"), True, "0"):
            with self.subTest(latitude=latitude), self.assertRaisesRegex(ValueError, "latitude"):
                weather.normalize_weather(self.common, latitude_deg=latitude, calendar="no_leap")

    def test_daylight_decomposition_receives_local_order_and_step_only_for_missing_dhi(self):
        source = replace(self.common, dhi_w_m2=None)
        diffuse = (45.25,) * 8760
        with patch.object(weather, "_erbs", return_value=diffuse) as decompose:
            result = weather.normalize_weather(source, latitude_deg=-33.5, calendar="no_leap")
        decompose.assert_called_once_with(source.ghi_w_m2, -33.5, 60)
        self.assertEqual(result, replace(source, dhi_w_m2=diffuse))
        self.assertIsNone(source.dhi_w_m2)
        with patch.object(weather, "_erbs", return_value=(300,) * 8760):
            with self.assertRaisesRegex(ValueError, "DHI"):
                weather.normalize_weather(source, latitude_deg=0, calendar="gregorian")

    def test_missing_diffuse_uses_verified_kernel_or_blocks_without_it(self):
        ghi = (8,) + (0,) * 11 + (1200,) + (0,) * (8760 - 13)
        source = replace(self.common, ghi_w_m2=ghi, dhi_w_m2=None)
        try:
            from pvsyst_auto.native import kernel
        except ModuleNotFoundError:
            with self.assertRaisesRegex(ValueError, "native_kernel_required"):
                weather.normalize_weather(source, latitude_deg=0, calendar="no_leap")
        else:
            self.assertEqual(kernel.KERNEL_ABI, 1)
            normalized = weather.normalize_weather(source, latitude_deg=0, calendar="no_leap")
            self.assertEqual(normalized.dhi_w_m2[:13], (8,) + (0,) * 11 + (198,))
            self.assertEqual(normalized.wind_m_s, source.wind_m_s)
            self.assertEqual(normalized.timestamps_utc, source.timestamps_utc)

    def test_invalid_temperature_blocks_before_decomposition(self):
        source = replace(self.common, dhi_w_m2=None, temperature_c=(-274,) * 8760)
        with patch.object(weather, "_erbs", side_effect=AssertionError("invalid input reached kernel")):
            with self.assertRaisesRegex(ValueError, "absolute zero"):
                weather.normalize_weather(source, latitude_deg=45, calendar="gregorian")

    def test_native_validation_also_applies_to_direct_domain_inputs(self):
        for change in (dict(temperature_c=(-273.15,) * 8760), dict(dhi_w_m2=(250.01,) * 8760)):
            invalid = replace(self.common, **change)
            with self.assertRaises(ValueError):
                weather.station_csv(invalid, utc_offset_minutes=330)
            with self.assertRaises(ValueError):
                weather.normalize_weather(invalid, latitude_deg=0, calendar="gregorian")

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


class OfflineConversionTests(unittest.TestCase):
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

    def test_missing_dhi_and_unverified_wind_profile_cannot_be_converted(self):
        missing = replace(self.source, dhi_w_m2=None)
        with self.assertRaisesRegex(ValueError, "DHI"):
            weather.conversion_inputs(missing, utc_offset_minutes=60)
        subhourly = annual(2023, 0, 1800, wind=True)
        with self.assertRaisesRegex(ValueError, "hourly"):
            weather.conversion_inputs(subhourly, utc_offset_minutes=0)

    def test_never_relabel_station_or_import_bytes_as_physical_files(self):
        args = dict(site="Station", latitude_deg=42.5, longitude_deg=-71.25, utc_offset_minutes=60)
        with self.assertRaisesRegex(ValueError, "licensed_conversion_required.*create-site.*convert-meteo"):
            weather.build_met_sit(self.source, **args)
        for changes, message in ((dict(site="  "), "site"), (dict(site="bad\nname"), "site"),
                                 (dict(longitude_deg=-181), "longitude"), (dict(latitude_deg=True), "latitude"),
                                 (dict(utc_offset_minutes=0), "offset")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                weather.build_met_sit(self.source, **(args | changes))


class WindReadbackTests(unittest.TestCase):
    def setUp(self):
        starts = (0, 3600)
        self.source = WeatherSeries("a" * 64, starts, 3600, (0, 10), (18, 20), (0, 5), (0, 1.25))
        self.wind = IntervalSeries("WindVel", "m/s", starts, (0, 1.25))
        self.grid = IntervalSeries("E_Grid", "kWh", starts, (0, 3))
        self.contract = OutputContract("b" * 64, ("E_Grid", "WindVel"), "gregorian", 0, 3600, 2, True)
        self.readback = IntervalReadback("b" * 64, self.contract.sfi_variables, "gregorian",
                                         (self.grid, self.wind), ())

    def test_physical_digest_is_checked_separately_from_wind_values(self):
        self.contract.validate(self.readback)
        self.assertIsNone(weather.verify_wind(self.source, self.readback))
        with self.assertRaisesRegex(ValueError, "MET digest"):
            weather.verify_wind(self.source, replace(self.readback, source_sha256=self.source.source_sha256))
        with self.assertRaisesRegex(ValueError, "source binding"):
            self.contract.validate(replace(self.readback, source_sha256="c" * 64))

    def test_missing_or_ambiguous_sfi_and_missing_observation(self):
        for names in (("viE_Grid",), ("viE_Grid", "viWindvel"), ("viE_Grid", "viWindVel", "viwindvel"),
                      ("viE_Grid", "viWindVel", "WindVel"), ("viE_Grid", "viWindVel", "viWindVel [km/h]")):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "viWindVel"):
                weather.verify_wind(self.source, replace(self.readback, sfi_variables=names))
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            weather.verify_wind(self.source, replace(self.readback, series=(self.grid,)))
        with self.assertRaises(ValueError):
            replace(self.readback, series=(self.wind, self.wind))

    def test_leap_year_wind_cannot_bind_to_no_leap_readback(self):
        source = annual(2024, 60, 3600, wind=True)
        wind = IntervalSeries("WindVel", "m/s", source.timestamps_utc, source.wind_m_s)
        readback = IntervalReadback("b" * 64, ("viWindVel",), "no_leap", (wind,), ())
        with self.assertRaisesRegex(ValueError, "no_leap"):
            weather.verify_wind(source, readback)

    def test_changed_shifted_or_truncated_wind_fails(self):
        for wind in (replace(self.wind, timestamps_utc=(3600, 7200)),
                     replace(self.wind, timestamps_utc=(0,), samples=(0,)),
                     replace(self.wind, samples=(1.25, 0)), replace(self.wind, samples=(0, 1.2501)),
                     replace(self.wind, samples=(0, 1.25 * 3.6))):
            with self.subTest(wind=wind), self.assertRaises(ValueError):
                weather.verify_wind(self.source, replace(self.readback, series=(self.grid, wind)))
        for unit in ("km/h", "m/sec", "mph"):
            with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, "incompatible_units"):
                replace(self.wind, unit=unit)

    def test_subhourly_wind_cannot_pass_as_verified_hourly_import(self):
        source = replace(self.source, timestamps_utc=(0, 900), cadence_seconds=900)
        wind = replace(self.wind, timestamps_utc=source.timestamps_utc)
        readback = replace(self.readback, sfi_variables=("viWindVel",), series=(wind,))
        with self.assertRaisesRegex(ValueError, "hourly"):
            weather.verify_wind(source, readback)

    def test_no_mapping_forbids_both_selection_and_observation(self):
        absent = replace(self.source, wind_m_s=None)
        clean = replace(self.readback, sfi_variables=("viE_Grid",), series=(self.grid,))
        self.assertIsNone(weather.verify_wind(absent, clean))
        with self.assertRaisesRegex(ValueError, "MET digest"):
            weather.verify_wind(absent, replace(clean, source_sha256=absent.source_sha256))
        for unexpected in (self.readback, replace(clean, sfi_variables=self.readback.sfi_variables),
                           replace(clean, sfi_variables=("viE_Grid", "viWindVel [km/h]")),
                           replace(clean, series=self.readback.series)):
            with self.assertRaisesRegex(ValueError, "no source mapping"):
                weather.verify_wind(absent, unexpected)

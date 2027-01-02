"""Annual alignment, CLI inputs and independent wind evidence without a simulator."""

from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from pvsyst_auto.domain import IntervalReadback, IntervalSeries, OutputContract, WeatherSeries
from pvsyst_auto.native import weather
from tests.support.weather_fixtures import annual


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
            first = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())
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

class OfflineConversionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = annual(2023, 60, 3600, wind=True)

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
        # PVsyst exports 5 significant digits (e.g. 10.1775 -> 10.177).
        hi_src = replace(self.source, wind_m_s=(0.0, 10.1775))
        hi_obs = replace(self.wind, samples=(0.0, 10.177))
        self.assertIsNone(weather.verify_wind(hi_src, replace(self.readback, series=(self.grid, hi_obs))))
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

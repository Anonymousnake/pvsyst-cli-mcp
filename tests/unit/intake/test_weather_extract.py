"""Source-only weather and meter CSV checks on in-memory byte snapshots."""

from datetime import UTC, datetime
from decimal import Inexact, localcontext
from hashlib import sha256
import unittest

from pvsyst_auto.domain import LoadSeries, WeatherSeries
from pvsyst_auto.intake.weather import extract_load, extract_weather


class WeatherExtractionTests(unittest.TestCase):
    def test_local_offset_bom_and_exact_digest(self):
        data = ("timestamp,temperature_c,ghi_w_m2,dhi_w_m2,wind_m_s\r\n"
                "2025-01-01T00:00:00+05:30,-3.5,0,0,0\r\n"
                "2025-01-01T01:00:00+05:30,2,1.20e2,60,3.125\r\n").encode("utf-8-sig")
        result = extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600)
        first = int(datetime(2024, 12, 31, 18, 30, tzinfo=UTC).timestamp())
        self.assertEqual(result, WeatherSeries(sha256(data).hexdigest(), (first, first + 3600), 3600,
                                               (0, 120), (-3.5, 2), (0, 60), (0, 3.125)))
        changed = extract_weather(data[3:], utc_offset_minutes=330, cadence_seconds=3600)
        self.assertNotEqual(changed.source_sha256, result.source_sha256)

    def test_absent_dhi_and_wind_are_not_zero(self):
        result = extract_weather(b"timestamp,ghi_w_m2,temperature_c\n1970-01-01 00:00,0,0\n",
                                 utc_offset_minutes=-210, cadence_seconds=3600)
        self.assertEqual(result.timestamps_utc, (12600,))
        self.assertIsNone(result.wind_m_s)
        self.assertIsNone(result.dhi_w_m2)

    def test_station_metadata_and_mixed_interval_energy(self):
        data = (b"#Weather data sub-hourly data\n#Time step;15 min\n#Time Zone;5.75\n#Year;2024\n"
                b"Month;Day;Hour;Minute;GHI;DHI;Tamb\n;;;;MJ/m2;Wh/m2;deg.C\n"
                b"2;29;23;30;0.45;25;-12\n2;29;23;45;0.18;15;-5\n3;1;0;0;0;0;0\n")
        weather = extract_weather(data, utc_offset_minutes=345, cadence_seconds=900)
        first = int(datetime(2024, 2, 29, 17, 45, tzinfo=UTC).timestamp())
        self.assertEqual(weather.timestamps_utc, (first, first + 900, first + 1800))
        self.assertEqual(weather.ghi_w_m2, (500, 200, 0))
        self.assertEqual(weather.dhi_w_m2, (100, 60, 0))
        self.assertEqual(weather.temperature_c, (-12, -5, 0))

    def test_explicit_units_and_reordered_calendar(self):
        data = ("Year;Hour;Day;Month;WindVel [m/s];Tamb (°C);GHI [W/m²]\n"
                "2023;12;31;12;2.5;-2;400\n").encode()
        weather = extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600)
        self.assertEqual(weather.wind_m_s, (2.5,))
        self.assertEqual(weather.ghi_w_m2, (400,))
        self.assertEqual(weather.temperature_c, (-2,))

    def test_equivalent_mixed_units_are_compared_after_decimal_conversion(self):
        data = b"Date,GHI,DHI,Tamb\n,MJ/m2,W/m2,degC\n1970-01-01 00:00,0.036,10,2"
        result = extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600)
        self.assertEqual(result.ghi_w_m2, (10,))
        self.assertEqual(result.dhi_w_m2, result.ghi_w_m2)

    def test_local_year_spill_cannot_be_reinterpreted_as_another_offset(self):
        data = (b"timestamp,ghi_w_m2,temperature_c\n2023-12-31 23:00,0,8\n"
                b"2024-01-01 00:00,0,6\n")
        with self.assertRaisesRegex(ValueError, "single local year"):
            extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600)

    def test_year_and_phase_are_checked_in_local_time_not_utc(self):
        header = b"#Year,2024\ntimestamp_utc,ghi_w_m2,temperature_c\n"
        data = header + b"2023-12-31T18:15Z,0,8\n2023-12-31T19:15Z,0,9\n"
        result = extract_weather(data, utc_offset_minutes=345, cadence_seconds=3600)
        first = int(datetime(2023, 12, 31, 18, 15, tzinfo=UTC).timestamp())
        self.assertEqual(result.timestamps_utc, (first, first + 3600))
        with self.assertRaisesRegex(ValueError, "align"):
            extract_weather(data, utc_offset_minutes=360, cadence_seconds=3600)
        with self.assertRaisesRegex(ValueError, "#Year"):
            extract_weather(data, utc_offset_minutes=285, cadence_seconds=3600)

    def test_leap_day_duplicate_gap_and_reversal_are_not_sorted_or_filled(self):
        header = b"timestamp,ghi_w_m2,temperature_c\n2024-02-28T23:55,0,8\n"
        for stamp in ("02-28T23:55", "02-28T23:50", "02-29T00:05", "03-01T00:00"):
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, "unaligned timestamps"):
                extract_weather(header + f"2024-{stamp},0,7\n".encode(), utc_offset_minutes=-720,
                                cadence_seconds=300)
        result = extract_weather(header + b"2024-02-29T00:00,0,7\n", utc_offset_minutes=-720,
                                 cadence_seconds=300)
        self.assertEqual(result.temperature_c, (8, 7))

    def test_invalid_station_clock_declarations(self):
        table = b"Year;Month;Day;Hour;Minute;GHI;Tamb\n;;;;;W/m2;degC\n2023;1;1;0;0;0;1\n"
        for meta in (b"#Time Zone;1", b"#Time step;10 min", b"#Hour Shift;1", b"#Time Shift;15",
                     b"#Year;2024", b"#Year;2023\n#Year;2023", b"#Time reference;UTC",
                     b"#Weather data sub-hourly data", b"#Time Zone;NaN"):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                extract_weather(meta + b"\n" + table, utc_offset_minutes=0, cadence_seconds=3600)
        with self.assertRaisesRegex(ValueError, "Minute"):
            extract_weather(table.replace(b"Minute;", b""), utc_offset_minutes=0, cadence_seconds=900)

    def test_ambiguous_clock_and_invalid_declared_site_are_not_ignored(self):
        table = b"Year;Month;Day;Hour;Minute;GHI;Tamb\n;;;;;W/m2;degC\n2024;1;1;0;0;0;1\n"
        for meta in (b"#Time step;1 5 min", b"#Latitude;-91", b"#Longitude;181", b"#Altitude;nan"):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                extract_weather(meta + b"\n" + table, utc_offset_minutes=0, cadence_seconds=900)
        with self.assertRaisesRegex(ValueError, "Year"):
            extract_weather(table.replace(b"2024;", b"24;"), utc_offset_minutes=0, cadence_seconds=900)
        metadata = b"#Time step;15 min\n#Latitude;-90\n#Longitude;180\n#Altitude;-2\n"
        result = extract_weather(metadata + table, utc_offset_minutes=0, cadence_seconds=900)
        self.assertEqual(result.temperature_c, (1,))

    def test_wind_requires_explicit_speed_units_and_complete_values(self):
        for label in ("WindVel", "WindVel [km/h]", "WindVel [m/sec]", "wind_mph", "wind_gust_m_s",
                      "wind_direction_m_s", "WindVel [m/s],wind_m_s"):
            data = f"timestamp,ghi_w_m2,temperature_c,{label}\n2024-01-01 00:00,0,1,2\n"
            with self.subTest(label=label), self.assertRaises(ValueError):
                extract_weather(data.encode(), utc_offset_minutes=0, cadence_seconds=3600)

    def test_wind_cannot_hide_conflicting_labels_or_a_second_speed_column(self):
        for column in ("WindVel (km/h)", "wind_km_h", "WindVel_mph", "WindVel [m/s]", "WindVel_kph"):
            data = f"Date;GHI;Tamb;{column}\n;W/m2;degC;m/s\n2024-01-01 00:00;0;1;36\n"
            with self.subTest(column=column), self.assertRaises(ValueError):
                extract_weather(data.encode(), utc_offset_minutes=0, cadence_seconds=3600)
        for unit in ("km/h", "m/sec", "[m/s]", "M/S", "m/s (km/h)"):
            data = f"Date;GHI;Tamb;WindVel\n;W/m2;degC;{unit}\n2024-01-01 00:00;0;1;36\n"
            with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, "m/s"):
                extract_weather(data.encode(), utc_offset_minutes=0, cadence_seconds=3600)
        duplicate = (b"timestamp,ghi_w_m2,temperature_c,WindVel [m/s],wind_m_s\n"
                     b"2024-01-01T00:00,0,1,2,2\n")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            extract_weather(duplicate, utc_offset_minutes=0, cadence_seconds=3600)

    def test_mapped_wind_must_have_a_finite_nonnegative_value_on_every_row(self):
        for sample in ("", "-0.1", "nan", "inf", "1e309", "3_000", "1e-950", "-1e-950"):
            data = ("Date;GHI;Tamb;WindVel\n;W/m2;degC;m/s\n2023-01-01 00:00;0;-1;0\n"
                    f"2023-01-01 01:00;0;-1;{sample}\n")
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                extract_weather(data.encode(), utc_offset_minutes=0, cadence_seconds=3600)

    def test_reject_impossible_irradiance_and_temperature(self):
        header = b"timestamp,ghi_w_m2,dhi_w_m2,temperature_c\n2023-01-01T12:00,"
        for values in (b"10,11,20", b"-1,0,0", b"1,-1,0", b"0,0,-273.15", b"0,0,inf", b"0,,0"):
            with self.subTest(values=values), self.assertRaises(ValueError):
                extract_weather(header + values, utc_offset_minutes=0, cadence_seconds=3600)

    def test_bad_calendar_or_missing_units(self):
        for table in (b"Year,Month,Day,Hour,GHI,Tamb\n,,,,W/m2,degC\n2023,2,29,0,0,0",
                      b"Month,Day,Hour,ghi_w_m2,temperature_c\n1,1,0,0,0",
                      b"Date,GHI,DHI,Tamb\n2023-01-01 00:00,0,0,0",
                      b"Date,GHI,Tamb\n,W/m2,F\n2023-01-01 00:00,0,0",
                      b"Date,GHI,Tamb\n,W,degC\n2023-01-01 00:00,0,0",
                      b"timestamp,temperature_c\n2023-01-01T00:00,10"):
            with self.subTest(table=table), self.assertRaises(ValueError):
                extract_weather(table, utc_offset_minutes=0, cadence_seconds=3600)


class DemandExtractionTests(unittest.TestCase):
    def test_pvsyst_power_and_fixed_standard_time(self):
        data = b"P Load;Date\n[W];\n1000;1970-01-01 00:00\n0;1970-01-01 00:10\n"
        result = extract_load(data, utc_offset_minutes=60, cadence_seconds=600)
        self.assertEqual(result, LoadSeries(sha256(data).hexdigest(), (-3600, -3000), 600, (1, 0)))

    def test_demand_energy_and_power_are_not_interchangeable(self):
        for column, expected in (("load_kwh", 8), ("demand_kw", 2), ("load_wh", 0.008), ("load_w", 0.002)):
            data = f"timestamp,{column}\n2025-01-01T00:00,2\n2025-01-01T00:15,0\n".encode()
            with self.subTest(column=column):
                observed = extract_load(data, utc_offset_minutes=0, cadence_seconds=900)
                self.assertEqual(observed.load_kw, (expected, 0))

    def test_pvsyst_power_column_cannot_be_reinterpreted_as_interval_energy(self):
        for unit in ("kWh", "[Wh]"):
            data = f"Date;P Load\n;{unit}\n2024-01-01 00:00;1\n".encode()
            with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, "P Load"):
                extract_load(data, utc_offset_minutes=0, cadence_seconds=900)

    def test_conversion_does_not_inherit_caller_rounding_or_decimal_traps(self):
        with localcontext() as context:
            context.prec = 2
            context.traps[Inexact] = True
            data = b"timestamp,load_kwh\n2024-01-01 00:00,0.1234567"
            result = extract_load(data, utc_offset_minutes=0, cadence_seconds=900)
            self.assertEqual(result.load_kw, (0.4938268,))
            data = b"timestamp,ghi_mj_m2,temperature_c\n2024-01-01 00:00,0.1,10"
            weather = extract_weather(data, utc_offset_minutes=0, cadence_seconds=600)
            self.assertEqual(weather.ghi_w_m2, (1000 / 6,))
            self.assertEqual(context.prec, 2)
            self.assertFalse(context.flags[Inexact])

    def test_load_rejects_local_year_spill_and_unknown_offset(self):
        header = b"timestamp,load_kw\n"
        for rows in (b"2023-12-31T23:00,2\n2024-01-01T00:00,3", b"2024-01-01T00:00-00:00,1"):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                extract_load(header + rows, utc_offset_minutes=0, cadence_seconds=3600)

    def test_explicit_utc_does_not_shift_epoch(self):
        data = b"timestamp_utc,load_kw\n1970-01-01T00:15Z,1\n1970-01-01T00:45Z,2"
        result = extract_load(data, utc_offset_minutes=345, cadence_seconds=1800)
        self.assertEqual(result.timestamps_utc, (900, 2700))
        numeric = b"timestamp_utc,load_kw\n900,1\n2700,2"
        self.assertEqual(extract_load(numeric, utc_offset_minutes=345, cadence_seconds=1800).timestamps_utc,
                         result.timestamps_utc)

    def test_dst_offsets_duplicates_gaps_and_phase(self):
        header = b"timestamp,load_kw\n2025-03-09T00:00-05:00,1\n"
        for stamp in ("00:00-05:00", "00:30-05:00", "01:00-04:00", "01:00Z", "02:00-05:00",
                      "01:00:10", "01:00:00.01", "24:00", "01:00-04:60"):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                extract_load(header + f"2025-03-09T{stamp},1\n".encode(),
                             utc_offset_minutes=-300, cadence_seconds=3600)
        with self.assertRaisesRegex(ValueError, "align"):
            extract_load(b"timestamp,load_kw\n2025-01-01T00:05,1", utc_offset_minutes=0, cadence_seconds=900)

    def test_malformed_load_is_never_treated_as_zero(self):
        header = b"timestamp,load_kw\n"
        for data in (b"", b"\xff", b"\0", header, header + b"\n", header + b'"unterminated',
                     b"timestamp,load\n2023-01-01 00:00,1", b"timestamp,Date,load_kw\n",
                     b"timestamp,load_kw,load_kw\n", b"Date;P Load\n;MW\n1970-01-01 00:00;1"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                extract_load(data, utc_offset_minutes=0, cadence_seconds=3600)
        for sample in (b"", b"-1", b"NaN", b"1e400", b"1,1", b"unavailable"):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                extract_load(header + b"2025-01-01T00:00," + sample, utc_offset_minutes=0, cadence_seconds=3600)

    def test_declared_clock_types_and_ranges(self):
        data = b"timestamp,load_kw\n1970-01-01T00:00,0\n"
        for offset, step in ((True, 3600), (-721, 3600), (841, 3600), (0.5, 3600), (0, 300.0),
                             (0, 0), (0, 1200), (0, True)):
            with self.subTest(offset=offset, step=step), self.assertRaises(ValueError):
                extract_load(data, utc_offset_minutes=offset, cadence_seconds=step)

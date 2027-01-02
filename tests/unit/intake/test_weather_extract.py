"""Source-only weather and meter CSV checks on in-memory byte snapshots."""

from datetime import datetime, timedelta, timezone
from decimal import Inexact, localcontext
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

# Direct isolated unittest discovery otherwise finds a system wheel before this checkout.
if not __package__ and sys.flags.isolated and os.environ.get('PVSYST_TEST_INSTALLED') != '1':
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))

from pvsyst_auto.domain import LoadSeries, WeatherSeries
from pvsyst_auto.intake import acquire_online_weather, extract_epw_weather, online_weather
from pvsyst_auto.intake.bundle import Document, extract_documents
from pvsyst_auto.intake.weather import extract_load, extract_weather, extract_weather_legend


class WeatherExtractionTests(unittest.TestCase):
    def test_interval_ending_documents_use_the_station_clock_and_representative_years(self):
        epw = ["LOCATION,Hill,SS,US,N,1,33,-90,-3.5,20", *(["header"] * 6), "DATA PERIODS,1,1"]
        tmy = ["1,Hill,SS,-3.5,33,-90,20",
               "Time (HH:MM),Date (MM/DD/YYYY),Wspd (m/s),GHI (W/m^2),Dry-bulb (C),DHI (W/m^2)"]
        for i in range(8760):
            d = datetime(2021, 1, 1) + timedelta(hours=i)
            epw.append(f"{2000+d.month},{d.month},{d.day},{d.hour+1},60,?,15,,,,,,,20,,28,,,,,,0")
            tmy.append(f"{d.hour+1:02}:00,{d:%m/%d}/2024,999,20,15,9999")
        for name, lines in (("a.epw", epw), ("b.csv", tmy)):
            data = "\n".join(lines).encode()
            item, = extract_documents("Hill", (Document(name, "weather", "1", data),))
            self.assertFalse(item.gaps)
            series = item.series
            self.assertEqual(series.source_sha256, sha256(data).hexdigest())
            self.assertEqual(series.timestamps_utc[23], datetime(2021, 1, 2, 2, 30, tzinfo=timezone.utc).timestamp())
            if lines is epw:
                self.assertEqual((series.wind_m_s[0], series.dhi_w_m2[0]), (0, 20))
                with self.assertRaisesRegex(ValueError, "GHI"):
                    extract_epw_weather(data.replace(b",20,,28", b",9999,,28", 1), utc_offset_minutes=-210)
            else:
                self.assertIsNone(series.wind_m_s)
                self.assertIsNone(series.dhi_w_m2)

    def test_pvgis_external_horizon_and_half_hour_cache(self):
        site = dict(name="Hill", latitude=-33, longitude=90, elevation_m=20, utc_offset_minutes=330)
        spec = dict(provider="pvgis_tmy", horizon="pvgis")
        hours = (datetime(2021, 1, 1) + timedelta(hours=i) for i in range(8760))
        rows = [{"time(UTC)": d.strftime("%Y%m%d:%H00"), "G(h)": 2, "Gd(h)": 3,
                 "T2m": d.hour, "WS10m": 0} for d in hours]
        horizon = [{"A_hor": a, "H_hor": 30 if a == 60 else -1} for a in range(-180, 180, 5)]
        calls = []

        def opener(req, timeout):
            calls.append(req.full_url)
            outputs = dict(tmy_hourly=rows) if len(calls) == 1 else dict(horizon_profile=horizon)
            return BytesIO(json.dumps(dict(outputs=outputs)).encode())

        with TemporaryDirectory() as cache:
            args = dict(site=site, external_horizon_active=False, cache_dir=cache)
            with self.assertRaisesRegex(ValueError, "weather.horizon_provider is unknown; allowed: horizon, provider, year"):
                acquire_online_weather(dict(spec, horizon_provider="pvgis"), opener=opener, **args)
            with self.assertRaisesRegex(ValueError, "unknown fields: a, z.*allowed: horizon, provider, year"):
                acquire_online_weather(dict(spec, z=1, a=2), **args)
            result = acquire_online_weather(dict(spec, year=None), opener=opener, **args)
            data = result.csv_bytes.replace(b"#Latitude,-33.0", b"#Latitude,-33")
            data = data.replace(b"#Longitude,90.0", b"#Longitude,90").replace(b"#Altitude,20.0", b"#Altitude,20")
            (Path(cache) / result.filename).write_bytes(data.replace(b"#Time Zone,5.5", b"#Time Zone,5.50"))
            cached = acquire_online_weather(spec, opener=opener, **args)
        self.assertEqual((len(calls), result.cache_hit, cached.cache_hit), (2, False, True))
        self.assertIn("usehorizon=0", calls[0])
        self.assertTrue(result.warnings)
        self.assertEqual(result.horizon_profile, cached.horizon_profile)
        self.assertIn((120, 30), cached.horizon_profile.points_deg)
        self.assertIn((-180, 0), cached.horizon_profile.points_deg)
        horizon[0]["H_hor"] = -999
        with self.assertRaisesRegex(ValueError, "invalid PVGIS horizon height"):
            online_weather.acquire_pvgis_horizon(latitude=-33, longitude=90, opener=opener)
        self.assertLessEqual(len(cached.horizon_profile.points_deg), 36)
        series = extract_weather(cached.csv_bytes, utc_offset_minutes=330, cadence_seconds=3600)
        self.assertEqual((series.temperature_c[0], series.dhi_w_m2[0]), (18.5, 2))

    def test_retryable_weather_failures(self):
        url = online_weather.PVGIS_TMY_URL

        def redirect(req, timeout):
            online_weather._WeatherRedirect().redirect_request(
                req, None, 302, "Found", {}, "https://maintenance.example.org/notice")

        for opener, message in ((redirect, "redirected to external host.*maintenance"),
                                (Mock(side_effect=HTTPError(url, 503, "", {}, None)), "HTTP 503"),
                                (Mock(side_effect=TimeoutError()), "timed out")):
            with self.assertRaisesRegex(ValueError, message) as caught:
                online_weather._http_get_json(url, {}, opener=opener)
            self.assertIsInstance(caught.exception, ConnectionError)
        with self.assertRaisesRegex(ValueError, "HTTP 400") as caught:
            online_weather._http_get_json(url, {}, opener=Mock(side_effect=HTTPError(url, 400, "", {}, None)))
        self.assertNotIsInstance(caught.exception, ConnectionError)

    def test_archive_clock_and_missing_observation(self):
        args = dict(latitude=1, longitude=2, utc_offset_minutes=0)
        with self.assertRaisesRegex(ValueError, "GMT"):
            online_weather.fetch_open_meteo(**args, opener=lambda req, timeout: BytesIO(b'{"utc_offset_seconds":3600}'))
        fields = ("ALLSKY_SFC_SW_DWN", "ALLSKY_SFC_SW_DIFF", "T2M", "WS10M")
        payload = json.dumps({"properties": {"parameter": {k: {"2023010100": -999} for k in fields}}})
        with self.assertRaisesRegex(ValueError, "-999"):
            online_weather.fetch_nasa_power(**args, opener=lambda req, timeout: BytesIO(payload.encode()))
        # Low-angle sunrise DHI>GHI tolerance passes; large excess still rejected.
        from pvsyst_auto.intake.weather import clamp_dhi
        self.assertEqual(clamp_dhi(48.28, 50.71), 48.28)
        with self.assertRaisesRegex(ValueError, "twilight"):
            clamp_dhi(50.0, 80.0)
        # Half-hour timezone interpolation keeps astronomical night dark and conserves sunrise GHI.
        base = datetime(2023, 5, 5, 14, 0)
        samples = [(0.0, 0.0, 10.0, 3.095)] * 7 + [(11.0, 9.0, 12.0, 3.095), (80.0, 30.0, 14.0, 4.115)]
        interp = online_weather._interpolate_fractional_hours(samples, base, 30, -23.7618, 133.8749)
        self.assertEqual((interp[6][0], interp[6][1], interp[6][3]), (0.0, 0.0, 3.1))
        self.assertAlmostEqual(sum(r[0] for r in interp), sum(r[0] for r in samples[:-1]) + 0.5 * samples[-1][0], places=3)

    def test_sentence_legends_and_ambiguous_mapping_rows_are_rejected(self):
        text = (b"station_id,utc_offset_minutes,column,role,unit\n"
                b"Balsa-8,-240,clock,timestamp,\nBalsa-8,-240,post,station,\n"
                b"Balsa-8,-240,light,ghi,W/m2\nBalsa-8,-240,dry,temperature,degC\n"
                b"Balsa-8,-240,vane,wind,m/s\nBalsa-8,-240,sky,dhi,W/m2")
        legend = extract_weather_legend(text)
        data = b"post,dry,clock,light,sky,vane\nBalsa-8,8,2027-04-01 10:00,125,3,0"
        series = extract_weather(data, utc_offset_minutes=-240, cadence_seconds=3600, channel_legend=legend)
        self.assertEqual((series.wind_m_s, series.dhi_w_m2), ((0,), (3,)))
        for before, after in ((b"m/s", b"knots"), (b"dhi", b"ghi"), (b"sky", b"DRY"),
                              (b"-240", b"-210"), (b"Balsa-8", b"Balsa-7"), (b"timestamp,", b"timestamp,s")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                extract_weather_legend(text.replace(before, after, 1))
        for prose in (b"Station code: Balsa-8. UTC offset UTC-04:00.",
                      text + b"\nWindVel (m/s) is mapped. DHI (W/m2) is provided."):
            with self.assertRaises(ValueError):
                extract_weather_legend(prose)

    def test_channel_legends_cannot_erase_a_custom_heading_unit_or_station_requirement(self):
        for heading in ('X7 [kW]', 'X7_kW', 'X7 (Wh/m2)'):
            data = f'record_time,Tamb_C,{heading}\n2025-01-01 01:00,9,180'.encode()
            with self.subTest(heading=heading), self.assertRaisesRegex(ValueError, 'conflicts with CSV heading'):
                extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600,
                                channel_legend={heading: ('ghi', 'W/m2')})
        data = b'interval_start,Tamb_C,X7_Wm2\n2025-01-01 01:00,9,180'
        series = extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, channel_legend={'X7_Wm2': 'ghi'})
        self.assertEqual(series.ghi_w_m2, (180,))
        with self.assertRaisesRegex(ValueError, 'missing station_id'):
            extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, station_id='Ridge',
                            channel_legend={'X7_Wm2': 'ghi'})

    def test_station_interval_headings_preserve_wind_and_original_bytes(self):
        data = (b'station_id,Wind_ms,DHI_Wm2,interval_start,Tamb_C,GHI_Wm2\n'
                b'Roof,0,10,2024-05-01 06:00,9,60\nRoof,2.25,15,2024-05-01 07:00,11,120')
        result = extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, station_id='Roof')
        self.assertEqual(result.source_sha256, sha256(data).hexdigest())
        self.assertEqual((result.ghi_w_m2, result.dhi_w_m2, result.temperature_c, result.wind_m_s),
                         ((60, 120), (10, 15), (9, 11), (0, 2.25)))
        for invalid in (data.replace(b'Roof', b'', 1), data.replace(b'Roof', b'Other', 1)):
            with self.assertRaisesRegex(ValueError, 'station_id'):
                extract_weather(invalid, utc_offset_minutes=0, cadence_seconds=3600)

    def test_structured_legend_binds_reordered_channels_by_name_only(self):
        text = (b"station_id,utc_offset_minutes,column,role,unit\n"
                b"Ridge-9,-210,record_time,timestamp,\nRidge-9,-210,Q2,ghi,W/m2\n"
                b"Ridge-9,-210,Q4,dhi,W/m2\nRidge-9,-210,Q1,temperature,degC\n"
                b"Ridge-9,-210,Q3,wind,m/s\nRidge-9,-210,station_id,station,")
        data = b'Q1,Q3,station_id,Q4,record_time,Q2\n-2,3.5,Ridge-9,25,2024-03-01 10:00,200'
        legend = extract_weather_legend(text)
        self.assertEqual(legend.source_sha256, sha256(text).hexdigest())
        result = extract_weather(data, utc_offset_minutes=-210, cadence_seconds=3600, channel_legend=legend)
        self.assertEqual(result.source_sha256, sha256(data).hexdigest())
        self.assertEqual((result.temperature_c, result.wind_m_s, result.dhi_w_m2, result.ghi_w_m2),
                         ((-2,), (3.5,), (25,), (200,)))
        for invalid, offset, mapping in ((data, -210, None), (data, 0, legend),
                                         (data.replace(b'Q3,', b''), -210, legend),
                                         (data.replace(b'Ridge-9', b'Unknown'), -210, legend)):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                extract_weather(invalid, utc_offset_minutes=offset, cadence_seconds=3600, channel_legend=mapping)
        for invalid in (text.replace(b'Q3', b'q2'), text.replace(b'm/s', b'knots')):
            with self.assertRaises(ValueError):
                extract_weather_legend(invalid)

    def test_channel_mapping_cannot_override_or_duplicate_named_columns(self):
        data = b'record_time,S9,Tamb_C,S2\n2024-01-01 10:00,6,5,260'
        mapping = {'S2': ('ghi', 'W/m2'), 'S9': ('wind', 'm/s')}
        result = extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, channel_legend=mapping)
        self.assertEqual((result.wind_m_s, result.ghi_w_m2), ((6,), (260,)))
        for extra in ({'s9': ('ghi', 'W/m2')}, {'Tamb_C': ('wind', 'm/s')}, {'S7': ('dhi', 'W/m2')},
                      {'S9': ('wind', 'kW')}, {'S9': ('ghi', 'W/m2')}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, channel_legend=mapping | extra)

    def test_local_offset_bom_and_exact_digest(self):
        data = ("timestamp,temperature_c,ghi_w_m2,dhi_w_m2,wind_m_s\r\n"
                "2025-01-01T00:00:00+05:30,-3.5,0,0,0\r\n"
                "2025-01-01T01:00:00+05:30,2,1.20e2,60,3.125\r\n").encode("utf-8-sig")
        result = extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600)
        first = int(datetime(2024, 12, 31, 18, 30, tzinfo=timezone.utc).timestamp())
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

    def test_weather_dispatch_with_blank_lines_auxiliary_channels_and_station_rounding(self):
        site = Document("Station.json", "source", "A",
                        b'{"site":"S","latitude":35,"longitude":116,"elevation_m":100,"offset":0}')
        data = (b"\n#Weather data hourly data\n#Latitude,35.01\n#Longitude,115.999999\n#Altitude,125\n\n"
                b"Date,DNI,GHI,POA,Tamb,RH,WindVel\n\n,W/m2,w/m2,W/m2,DEGC,%,M/S\n"
                b"2024-01-01 00:00,0,1,0,9,54,0\n  \n2024-01-01 01:00,0,2,0,8,54,3\n")

        def decode(raw):
            return extract_documents("P", (site, Document("met.csv", "source", "A", raw)))[0]

        self.assertEqual(decode(data).series.ghi_w_m2, (1, 2))
        for bad in (data.replace(b"125", b"126").replace(b",", b"|"), data.replace(b"35.01", b"35.011")):
            gap, = decode(bad).gaps
            self.assertTrue(gap.blocks_launch)
            self.assertRegex(gap.detail, "met.csv.*CSV line.*station coordinate mismatch")

    def test_station_metadata_and_mixed_interval_energy(self):
        data = (b"#Weather data sub-hourly data\n#Time step;15 min\n#Time Zone;5.75\n#Year;2024\n"
                b"Month;Day;Hour;Minute;GHI;DHI;Tamb\n;;;;MJ/m2;Wh/m2;deg.C\n"
                b"2;29;23;30;0.45;25;-12\n2;29;23;45;0.18;15;-5\n3;1;0;0;0;0;0\n")
        weather = extract_weather(data, utc_offset_minutes=345, cadence_seconds=900)
        first = int(datetime(2024, 2, 29, 17, 45, tzinfo=timezone.utc).timestamp())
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
        first = int(datetime(2023, 12, 31, 18, 15, tzinfo=timezone.utc).timestamp())
        self.assertEqual(result.timestamps_utc, (first, first + 3600))
        with self.assertRaisesRegex(ValueError, "align"):
            extract_weather(data, utc_offset_minutes=360, cadence_seconds=3600)
        with self.assertRaisesRegex(ValueError, "#Year"):
            extract_weather(data, utc_offset_minutes=285, cadence_seconds=3600)

    def test_leap_day_duplicate_gap_and_reversal_are_not_sorted_or_filled(self):
        header = b"timestamp,ghi_w_m2,temperature_c\n2024-02-28T23:55,0,8\n\n"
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
        for unit in ("km/h", "m/sec", "[m/s]", "m/s (km/h)"):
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

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import unittest

from pvsyst_auto import domain
from pvsyst_auto.intake import sheets, station, weather
from pvsyst_auto.intake.tokens import Evidence, Token


@dataclass(frozen=True)
class Attachment:
    name: str
    data: bytes

    def source(self, scope):
        return domain.Source(self.name, "F", sha256(self.data).hexdigest(), sha256(scope.encode()).hexdigest())


class NarrativeTests(unittest.TestCase):
    def test_blank_field_cannot_borrow_a_following_heading_or_authority(self):
        for label in ("Reference:", "Capital cost:", "Signed by:", "Project reference="):
            with self.subTest(label=label):
                entries = tuple(sheets.labels(label + "\nFirm quotation\nRevision: L"))
                self.assertEqual(entries[0][1].value, "")
                self.assertEqual(entries[1][1].value, "Firm quotation")
                with self.assertRaisesRegex(ValueError, "missing_value|project_scope_mismatch"):
                    sheets.validate_scope(entries, "Dune")
        entries = tuple(sheets.labels("Channel legend:\nprobe=station ID; mark=interval start"))
        self.assertEqual([(name, token.value) for name, token in entries],
                         [("channel legend", "probe=station ID; mark=interval start")])
        self.assertIn("line:2:char:1", entries[0][1].locator)

    def test_axis_pairs_keep_both_ranges_but_not_a_following_hazard(self):
        for pair in ("X=18..65 m, Y=-14..37 m", "y = -4.5..65 m, x = 11..39 m", "X: -3 m; Y: 6 m"):
            with self.subTest(pair=pair):
                text = f"Usable roof bounds: {pair}, do not energize; Hazard: live feeder"
                entries = tuple(sheets.labels(text))
                self.assertEqual([(name, token.value) for name, token in entries], [
                    ("usable roof bounds", pair), ("", "do not energize"), ("hazard", "live feeder")])
                self.assertEqual(entries[1][1].locator, f"line:1:char:{text.index('do not') + 1}")
                self.assertTrue(all(sheets.material(name, token) for name, token in entries[1:]))
        self.assertEqual([name for name, token in sheets.labels("Project: Grove, Y: unconfirmed")], ["project", "y"])

    def test_issuer_date_and_compound_banner_preserve_punctuation_and_positions(self):
        line = "Issuer: Dike & Reed, Inc. | Issue date: April 17, 2025 | Signed by: Dr. A. Kim"
        text = line + "\nOwner direction | Project ref | Moss-N | Revision | B.4\nIssuer | Dike & Reed, Inc."
        entries = tuple(sheets.labels(text))
        self.assertEqual([(name, token.value) for name, token in entries], [
            ("issuer", "Dike & Reed, Inc."), ("issue date", "April 17, 2025"), ("signed by", "Dr. A. Kim"),
            ("", "Owner direction"), ("project", "Moss-N"), ("revision", "B.4"), ("issuer", "Dike & Reed, Inc.")])
        self.assertIn(f"line:1:char:{line.index('Issue date') + 1}", entries[1][1].locator)
        self.assertIn("line:2:column:3", entries[4][1].locator)
        self.assertIn("line:3:column:2", entries[-1][1].locator)
        for value in ("Jun. 9, 2025", "Friday, April 25, 2025", "9 Dec, 2026"):
            with self.subTest(value=value):
                entries = tuple(sheets.labels(f"Issued on {value}. Never close the feeder."))
                self.assertEqual([(name, token.value) for name, token in entries],
                                 [("issue date", value), ("", "Never close the feeder")])
                self.assertIn(f"Issued on {value}", entries[0][1].locator)

    def test_titles_are_not_site_declarations_and_joint_absence_is_explicit(self):
        for title in station.TITLES:
            with self.subTest(title=title):
                entry, = sheets.labels(title)
                self.assertEqual((entry[0], entry[1].value), ("", title))
        for prose in ("No wind or DHI data", "Wind speed and diffuse irradiance are not recorded"):
            with self.subTest(prose=prose):
                entries = tuple(sheets.labels(prose))
                self.assertEqual([(name, token.value) for name, token in entries],
                                 [("wind channel", "absent"), ("diffuse channel", "absent")])
                self.assertTrue(all(prose in token.locator for name, token in entries))
        for prose in ("Wind and DHI: measured", "Wind channel is present. DHI measurements are available."):
            with self.subTest(prose=prose):
                self.assertEqual([(name, token.value) for name, token in sheets.labels(prose)],
                                 [("wind channel", "present"), ("diffuse channel", "present")])

    def test_role_prefixed_banner_and_two_column_header_do_not_trade_places(self):
        text = ("Field survey | Project code | Wind-352 | Revision | V\n"
                "Issuer | Hill Surveyors\nProject,Price\nWind-352,60")
        prefix, body = sheets.table_parts(text)
        self.assertEqual([(name, token.value) for name, token in sheets.labels(prefix)], [
            ("", "Field survey"), ("project", "Wind-352"), ("revision", "V"), ("issuer", "Hill Surveyors")])
        self.assertEqual(body, "\n\nProject,Price\nWind-352,60")
        self.assertEqual(next(sheets.table(text, {}))["price"][0].value, "60")
        entries = sheets.labels("Project,Dock\nSite,Creek\nLatitude [deg],12\nElevation [m],40")
        self.assertEqual([(name, token.value) for name, token in entries],
                         [("project", "Dock"), ("site", "Creek"), ("latitude", "12 deg"), ("elevation", "40 m")])

    def test_identity_cannot_absorb_a_signed_restriction_or_mimic_a_caption(self):
        text = ("Project code: Wind-352; Station ID: Wind-A; Signed by: Bea, export prohibited.\n"
                "Latitude 34° N, longitude 24° W, and altitude 155 m.")
        entries = tuple(sheets.labels(text))
        self.assertEqual([(name, token.value) for name, token in entries], [
            ("project", "Wind-352"), ("station id", "Wind-A"), ("signed by", "Bea"), ("", "export prohibited"),
            ("latitude", "34° N"), ("longitude", "24° W"), ("altitude", "155 m")])
        self.assertTrue(sheets.material(*entries[3]))
        self.assertEqual([token.value for name, token in sheets.labels("Station ID is T. Country is NZ.")], ["T", "NZ"])

    def test_delimited_banner_keeps_signature_role_and_real_table_coordinates(self):
        text = ('Issuer | Coastal Utility | Project code | Dune-E | Revision | F\n'
                'Issue date: 2025-03-02 | Signed by: Dr. N. Diaz | Site: Clay Flats\n'
                'Project,Point,Reading [kW]\nDune-E,"Moor, west",0\n')
        prefix, body = sheets.table_parts(text)
        entries = tuple(sheets.labels(prefix))
        self.assertEqual([(name, token.value) for name, token in entries], [
            ("issuer", "Coastal Utility"), ("project", "Dune-E"), ("revision", "F"),
            ("issue date", "2025-03-02"), ("signed by", "Dr. N. Diaz"), ("site", "Clay Flats")])
        self.assertIn("line:1:column:4", entries[1][1].locator)
        self.assertIn("line:1:column:3=Project code", entries[1][1].locator)
        self.assertTrue(body.startswith("\n\nProject,"))
        row, = sheets.table(text, {})
        self.assertEqual(row["point"][0].value, "Moor, west")
        self.assertEqual(row["reading"][1], "kW")
        self.assertIn("line:4:column:3", row["reading"][0].locator)

    def test_title_and_project_reference_are_not_a_policy_or_signature(self):
        text = ("Issued utility decision | Project reference: Vale-2 | Revision: M\n"
                "Issuer: Basin Utility; Signatory: Ada; Signed by: Jo\n"
                "Keep both feeders and\nnever close the tie. Reference: retain the existing array.")
        entries = tuple(sheets.labels(text))
        self.assertEqual([name for name, token in entries],
                         ["", "project", "revision", "issuer", "signatory", "signed by", "", "reference"])
        self.assertEqual(entries[0][1].value, "Issued utility decision")
        self.assertIn("line:3:char:1", entries[-2][1].locator)
        self.assertIn("line:4:char:1", entries[-2][1].locator)
        self.assertEqual(entries[-2][1].value, "Keep both feeders and never close the tie")
        with self.assertRaisesRegex(ValueError, "project_scope_mismatch.*line:1"):
            sheets.validate_scope(entries, "Other")

    def test_unknowns_are_classified_only_after_fields_and_titles_are_claimed(self):
        text = ("Signed station instructions\nThank you for reviewing the enclosures.\n"
                "Project reference: Pike-8; Signed by: Rae; Site: Bluff\n"
                "Wind is not measured; Limit output; Interlock: bypassed; 12.5 kW; Do not energize.")
        book = Evidence(Attachment("brief.txt", text.encode()).source("Pike-8"), "Pike-8")
        sheets.reject_unknown(book, tuple(sheets.labels(text)), {"site", "wind channel"}, {"signed station instructions"})
        self.assertEqual(len(book.diagnostics), 4)
        self.assertTrue(all("line:4:char:" in message for message in book.diagnostics))
        self.assertEqual(len(set(book.diagnostics)), 4)
        for clause in ("Supply suspended", "No substitution", "Trip threshold in kW", "Unsafe access", "± tolerance"):
            with self.subTest(clause=clause):
                self.assertTrue(sheets.material("", Token(clause, "line:1")))
        for clause in ("A copy is enclosed", "Regards", "Please let me know if you need help"):
            self.assertFalse(sheets.material("", Token(clause, "line:1")))

    def test_labelled_sheet_and_wrapped_site_keep_source_locations(self):
        entries = tuple(sheets.labels('Field,Value,Unit\nProject reference,Stone-4,\nElevation,0.16,km\n'))
        self.assertEqual([(name, token.value) for name, token in entries], [("project", "Stone-4"), ("elevation", "0.16 km")])
        self.assertIn("line:3:column:3=km", entries[-1][1].locator)
        entries = tuple(sheets.labels("Site is\nAlder Sands. Coordinates: 6.2° S, 127.4° W."))
        self.assertEqual(entries[0][1].value, "Alder Sands")
        self.assertIn("line:2:char:1", entries[0][1].locator)
        self.assertEqual([name for name, token in entries[1:]], ["latitude", "longitude"])
        self.assertIn("6.2° S, 127.4° W", entries[2][1].locator)


class StationBindingTests(unittest.TestCase):
    scope = "Ridge-T"
    narrative = ("Issuer | Ocean Field Office | Project reference | Ridge-T | Revision | F\n"
                 "Signed by Dr. Bea Vega; Issue date 2025-02-07.\n"
                 "Site is Fern Cove, country is NZ. Station ID FJ-6 at latitude 42.7° S, "
                 "longitude 172.5° E, elevation 0.24 km.\n"
                 "Weather series reference is shoal.csv. Calendar year 2024, fixed UTC offset +12:00, "
                 "cadence 60 minutes, timestamps mark the start of each interval. No DST.\n")
    legend = ("Weather columns: moment = interval start YYYY-MM-DD HH:MM; source_key = station ID; "
              "sky = global horizontal irradiance [kWh/m²]; dry = ambient temperature (°C); "
              "speed = wind speed m/s. DHI is not measured.")

    @classmethod
    def setUpClass(cls):
        start = datetime(2024, 1, 1)
        end = datetime(2025, 1, 1)
        rows = ["#Latitude,-42.7", "#Altitude,240", "#Time Zone,12", "speed,dry,moment,source_key,sky"]
        for hour in range((end - start) // timedelta(hours=1)):
            stamp = start + timedelta(hours=hour)
            rows.append(f"{hour % 3},16,{stamp:%Y-%m-%d %H:%M},FJ-6,0.125")
        cls.data = "\n".join(rows).encode()

    def bind(self, description, data=None, legends=()):
        item = Attachment("shoal.csv", self.data if data is None else data)
        location = Attachment("field.txt", description.encode())
        return station.observations(item, location, self.scope, legends)

    def test_fixed_clock_requires_exclusion_not_a_guess_about_dst(self):
        source = self.narrative.replace("fixed UTC offset +12:00", "Fixed UTC offset: UTC-07:00")
        source = source.replace("No DST.", "DST: excluded.") + self.legend
        data = self.data.replace(b"#Time Zone,12", b"#Time Zone,-7")
        series = self.bind(source, data)
        self.assertEqual(datetime(1970, 1, 1) + timedelta(seconds=series.timestamps_utc[0]), datetime(2024, 1, 1, 7))
        for clause in ("DST: included", "DST: auto", "DST: seasonal", "DST: not excluded", "DST: unknown",
                       "Daylight saving time is observed", "DST: excluded; DST: enabled"):
            with self.subTest(clause=clause), self.assertRaisesRegex(ValueError, "time basis.*DST.*line:4"):
                self.bind(source.replace("DST: excluded", clause), data)
        with self.assertRaisesRegex(ValueError, "fixed UTC offset"):
            self.bind(source.replace("Fixed UTC offset: UTC-07:00, ", ""), data)

    def test_present_means_an_actual_compatible_column_even_when_all_values_are_zero(self):
        header = b"Wind_ms,DHI_Wm2,Tamb_C,timestamp,station_id,GHI_kWhm2"
        rows = [b"0,0," + line.split(b",", 1)[1] for line in self.data.splitlines()[4:]]
        data = b"\n".join([header, *rows])
        source = self.narrative + "Wind: measured. DHI: available."
        series = self.bind(source, data)
        self.assertEqual(series.wind_m_s, (0.0,) * len(rows))
        self.assertEqual(series.dhi_w_m2, (0.0,) * len(rows))
        without_wind = b"\n".join(line.split(b",", 1)[1] for line in data.splitlines())
        with self.assertRaisesRegex(ValueError, "wind declared present but missing.*line:5"):
            self.bind(self.narrative + "Wind speed and DHI are present.", without_wind)
        for before, after, error in ((b"Wind_ms", b"Wind [mph]", "m/s"), (b"DHI_Wm2", b"DHI [kW]", "incompatible"),
                                     (b"Wind_ms", b"Wind", "explicit units"), (b"0,0,", b",0,", "line 2.*finite")):
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, error):
                self.bind(source, data.replace(before, after, 1))

    def test_optional_channel_declarations_reconcile_with_inline_or_separate_legends(self):
        source = self.narrative + "Wind speed: measured. Wind: present. " + self.legend
        self.assertEqual(self.bind(source).wind_m_s[0], 0.0)
        with self.assertRaisesRegex(ValueError, "conflicting wind channel.*line:5.*line:6"):
            self.bind(source + "\nWind: absent.")
        with self.assertRaisesRegex(ValueError, "dhi declared present but missing from channel legend"):
            self.bind(source.replace("DHI is not measured", "DHI is available"))
        instructions = "Station ID FJ-6; UTC offset UTC+12; DST: excluded.\n" + self.legend
        legend = Attachment("key.txt", instructions.encode())
        with self.assertRaisesRegex(ValueError, "dhi declared present but missing from weather"):
            self.bind(self.narrative + "DHI: present", legends=(legend,))
        with self.assertRaisesRegex(ValueError, "dhi declared present but missing from channel legend"):
            weather.extract_weather_legend(instructions.replace("DHI is not measured", "DHI: measured").encode())

    def test_cited_station_and_full_leap_year_by_column_name(self):
        description = self.narrative + self.legend
        book = Evidence(Attachment("field.txt", description.encode()).source(self.scope), self.scope)
        location = station.metadata(book, tuple(sheets.labels(description)))
        self.assertEqual(location, station.Station("Fern Cove", -42.7, 172.5, 240.0, "NZ", 720))
        self.assertEqual(book.diagnostics, [])
        self.assertEqual([(fact.field, fact.raw) for fact in book.facts], [("site", "Fern Cove"), ("weather_file", "shoal.csv")])
        self.assertIn("line:4:char:1=Weather series reference is shoal.csv", book.facts[-1].locator)
        series = self.bind(description)
        self.assertEqual(series.source_sha256, sha256(self.data).hexdigest())
        self.assertEqual(len(series.timestamps_utc), 366 * 24)
        self.assertEqual(datetime(1970, 1, 1) + timedelta(seconds=series.timestamps_utc[0]), datetime(2023, 12, 31, 12))
        self.assertEqual(series.ghi_w_m2[0], 125.0)
        self.assertEqual(series.wind_m_s[:3], (0.0, 1.0, 2.0))
        self.assertIsNone(series.dhi_w_m2)

    def test_external_column_instructions_and_signed_identity_must_agree(self):
        instructions = "Station code FJ-6. UTC offset 720 minutes.\n" + self.legend
        attachment = Attachment("captions.txt", instructions.encode())
        self.assertEqual(self.bind(self.narrative, legends=(attachment,)).temperature_c[-1], 16.0)
        for before, after, diagnostic in (("FJ-6", "FJ-7", "station_id"), ("720", "690", "UTC offset"),
                                          ("m/s", "mph", "m/s"), ("DHI", "Wind", "mapped and absent")):
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, diagnostic):
                self.bind(self.narrative, legends=(Attachment("captions.txt", instructions.replace(before, after).encode()),))

    def test_signed_mutations_do_not_fall_back_to_row_inference(self):
        source = self.narrative + self.legend
        mutations = (("Ridge-T", "Ridge-U", "project_scope_mismatch"), ("42.7° S", "42.7° N", "metadata mismatch"),
                     ("shoal.csv", "reef.csv", "weather file differs"), ("FJ-6", "FJ-8", "station_id"),
                     ("2024", "2023", "weather year"), ("+12:00", "+11:30", "fixed UTC offset"),
                     ("60 minutes", "30 minutes", "missing interval"), ("start of", "end of", "interval convention"),
                     ("No DST", "Use daylight saving time", "unknown_material_clause"),
                     ("DHI is not measured", "Wind is not measured", "mapped and absent"))
        for before, after, diagnostic in mutations:
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, diagnostic):
                self.bind(source.replace(before, after, 1))

    def test_real_row_and_header_mutations_are_located_not_repaired(self):
        source = self.narrative + self.legend
        for before, after, diagnostic in ((b"speed,dry", b"speed,other", "line 4.*header"),
                                          (b"FJ-6", b"", "line 5.*blank"), (b"FJ-6", b"FJ-8", "line 5.*station_id"),
                                          (b"01:00", b"00:00", "line 6.*duplicate"),
                                          (b"01:00", b"02:00", "line 6.*missing interval"),
                                          (b"0,16,", b"-1,16,", "line 5.*nonnegative"),
                                          (b"0,16,", b"0,NaN,", "line 5.*finite")):
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, diagnostic):
                self.bind(source, self.data.replace(before, after, 1))
        with self.assertRaisesRegex(ValueError, "missing_coverage"):
            self.bind(source, self.data.rsplit(b"\n", 1)[0])

    def test_optional_absence_is_distinct_from_an_observed_zero(self):
        source = self.narrative + "No wind measurements. Diffuse irradiance is not supplied."
        data = self.data.replace(b"speed,dry,moment,source_key,sky", b"Wind_ms,Tamb_C,timestamp,station_id,GHI_kWhm2")
        with self.assertRaisesRegex(ValueError, "wind observed but declared absent.*line:5"):
            self.bind(source, data)
        without_wind = b"\n".join(line if line.startswith(b"#") else line.split(b",", 1)[1] for line in data.splitlines())
        series = self.bind(source, without_wind)
        self.assertIsNone(series.wind_m_s)
        self.assertIsNone(series.dhi_w_m2)

    def test_column_prose_and_units_cannot_overwrite_a_heading(self):
        text = ("Station ID Arc-3. UTC offset UTC.\nColumn local is interval start. Column mast is station ID.\n"
                "Column heat is ambient temperature [degC]. Column beam is GHI W/m².")
        legend = weather.extract_weather_legend(text.encode())
        data = b"local,mast,heat,beam\n2026-05-01 11:00,Arc-3,10,360"
        series = weather.extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, channel_legend=legend)
        self.assertEqual(series.ghi_w_m2, (360.0,))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            weather.extract_weather(data.replace(b"beam", b"beam [Wh/m2]"), utc_offset_minutes=0, cadence_seconds=3600,
                                    channel_legend={"local": "timestamp", "mast": "station ID", "heat": "Tamb_C",
                                                    "beam [Wh/m2]": ("ghi", "W/m2")})

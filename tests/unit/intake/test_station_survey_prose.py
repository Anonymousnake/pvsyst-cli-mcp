"""Independent correspondence, local weather calendars and plane-specific mandates."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
import unittest

from pvsyst_auto.intake import sheets, station, survey
from pvsyst_auto.intake.packet import Document
from pvsyst_auto.intake.tokens import Evidence, Token


PROJECT = "AlderDock"
LOCATION = """Station metadata
Project: AlderDock; Site: Glass Pier; Country: Uruguay; Station ID: Bay-19
Latitude: -34.42; Longitude: -56.21; Altitude: 34 m
Fixed standard time UTC-03:00 without daylight saving.
The weather series covers calendar year 2026 with 8,760 hourly interval starts.
WindVel (m/s) is mapped and DHI not provided."""
TAGS = "#Latitude;-34.42\n#Longitude;-56.21\n#Country;Uruguay\n#Site;Glass Pier\n#Time Zone;-3\n"
HEADER = "station_id;timestamp;Tamb_C;GHI_Wm2;WindVel (m/s)\n"
PIER = """Station metadata
Project: AlderDock; Site: Reed Wharf; Country: France; Station ID: RW-6
Latitude: 49.25; Longitude: -0.31; Altitude: 8 m
"""
PREAMBLE = "#Latitude;49.25\n#Longitude;-0.31\n#Site;Reed Wharf\n#Country;France\n#Time Zone;1\n"
GROUND = """Project: AlderDock
Fixed-tilt ground layout. Use the unlimited-row shading model.
Plane Pampa has eleven rows, two-up, 31-across with pitch 4.5 m, tilt 13 degrees and azimuth -12°.
Table elevation is 0.5 m. Modules are 1.1 m wide by 2 m long.
DC wiring loss is 1.3% and mismatch 1%. Width 40 m, depth 52 m."""
ROOF = """Roof survey
Project: AlderDock
C&I rooftop layout with two active roof faces.
Module dimensions: 1050 x 1840 mm. Two-up by twelve-across.
Pitch is 5 m and mounting height 25 cm. Wiring loss 1%, mismatch 0.6%.
Plane Quay is 18 m wide by 12 m deep. Roof section: Alpha
Tilt is 8 deg and azimuth -75 deg.
Plane Shed is 19 m wide by 13 m deep. Roof section: Beta
Tilt is 11 deg and azimuth 80 deg."""
PERMIT = """Roof section survey
Project: AlderDock. Signed by: Juno Fields
Section Quay is authorized for sensitivity study only.
Recommendation, construction and quotation remain prohibited pending a structural survey."""


def document(text, name="notes.txt"):
    return Document(name, "text", "D", text.encode())


def evidence(text, name="measurements.txt"):
    return Evidence(document(text, name).source(PROJECT), PROJECT)


def read_survey(text):
    book = evidence(text)
    survey.survey(book, tuple(sheets.labels(text)))
    return book


def mandate(text, layout=ROOF):
    book = evidence(text, "instruction.txt")
    for field, value in (("candidate", "Dawn"), ("candidate", "Dusk"), ("authorization", text)):
        book.add(Token(value, "line:3"), field, value, "approved", "project", PROJECT, "project")
    return read_survey(layout).facts + book.facts


class StationCorrespondenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        first = datetime(2026, 1, 1)
        rows = (f"Bay-19;{first + timedelta(hours=hour):%Y-%m-%d %H:%M};14;0;{hour % 4}\n"
                for hour in range(365 * 24))
        cls.weather = document(TAGS + HEADER + "".join(rows), "readings.csv")

    def test_paired_headers_bind_each_coordinate_independently_and_preserve_observations(self):
        book = evidence(LOCATION)
        record = station.metadata(book, tuple(sheets.labels(LOCATION)), weather_data=self.weather.data)
        self.assertFalse(book.diagnostics)
        self.assertEqual(record, station.Station("Glass Pier", -34.42, -56.21, 34, "Uruguay", -180))
        self.assertEqual(station.site(document(LOCATION), PROJECT, weather_data=self.weather.data), record)
        series = station.observations(self.weather, document(LOCATION), PROJECT, ())
        self.assertEqual((len(series.timestamps_utc), series.cadence_seconds), (8760, 3600))
        self.assertEqual(series.wind_m_s[:3], (0, 1, 2))
        self.assertIsNone(series.dhi_w_m2)
        self.assertEqual(series.source_sha256, self.weather.source(PROJECT).sha256)
        for tags in ("", "#Latitude;-34.42\n", "#Longitude;-56.21\n"):
            with self.subTest(tags=tags), self.assertRaisesRegex(ValueError, "missing_unit"):
                station.site(document(LOCATION), PROJECT, weather_data=(tags + HEADER).encode())

    def test_coordinate_forms_and_explicit_conventions_need_no_other_source(self):
        for coordinates in ("Latitude 34.42 degrees south, longitude 56.21 degrees west",
                            "Latitude 34.42 deg S; longitude 56.21 deg W", "Coordinates: 34.42°S, 56.21°W",
                            "Latitude: -34.42 decimal degrees; Longitude: -56.21 decimal degrees",
                            "Coordinates (lat, lon) deg: (-34.42, -56.21)",
                            "Lat/lon in degrees. Latitude -34.42, longitude -56.21",
                            "Latitude and longitude are in decimal degrees. Coordinates: -34.42, -56.21"):
            with self.subTest(coordinates=coordinates):
                text = LOCATION.replace("Latitude: -34.42; Longitude: -56.21", coordinates)
                record = station.site(document(text), PROJECT)
                self.assertEqual((record.latitude, record.longitude), (-34.42, -56.21))
        northern = LOCATION.replace("-34.42", "34.42 degrees north").replace("-56.21", "56.21°E")
        record = station.site(document(northern), PROJECT)
        self.assertEqual((record.latitude, record.longitude), (34.42, 56.21))

    def test_explicit_incompatibility_and_conflicting_station_claims_cannot_be_corroborated(self):
        for suffix in (" rad", " m", " ft", " km", " kW", "°W"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "incompatible_units|hemisphere"):
                station.site(document(LOCATION.replace("-34.42", "-34.42" + suffix)), PROJECT,
                             weather_data=self.weather.data)
        for before, after in (("-34.42", "-33.2"), ("-56.21", "56.21"), ("Uruguay", "Argentina"),
                              ("Glass Pier", "Slate Pier"), ("Zone;-3", "Zone;-2"), ("-34.42", "NaN")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                station.site(document(LOCATION), PROJECT, weather_data=(TAGS.replace(before, after) + HEADER).encode())

    def test_clock_and_declared_coverage_must_agree(self):
        for description, seconds in (("60-minute interval starts", 3600), ("15-minute interval starts", 900),
                                     ("30 minute readings. Timestamps mark the start of each interval", 1800)):
            text = LOCATION.replace("8,760 hourly interval starts", description).replace("UTC-03:00", "UTC+01:00")
            text = text.replace("Latitude:", "Lat/lon in degrees. Latitude:")
            record = station.site(document(text), PROJECT)
            self.assertEqual(record.offset, 60)
            entries = station.station_entries(tuple(sheets.labels(text)))
            self.assertEqual(station._clock(entries, None), ("Bay-19", 2026, seconds))
        for before, after in (("8,760", "8,784"), ("without daylight saving", "with daylight saving"),
                              ("interval starts", "interval ends"), ("hourly", "45-minute")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                station.observations(self.weather, document(LOCATION.replace(before, after)), PROJECT, ())

    def test_compound_clock_phrases_preserve_the_calendar_and_fixed_offset(self):
        base = LOCATION.split("Fixed standard time")[0]
        for clock in ("Calendar year 2026 is recorded in fixed standard time UTC-03:00 without daylight saving.",
                      "Calendar year 2026. UTC-03:00, local standard time, hourly interval starts."):
            with self.subTest(clock=clock):
                text = base + clock + "\nHourly interval starts."
                self.assertEqual(station.site(document(text), PROJECT, weather_data=self.weather.data).offset, -180)

    def test_weather_sentence_subjects_preserve_site_clock_and_explicit_no_dst(self):
        descriptions = (
            ("Weather observations use fixed UTC+01:00 without daylight saving for calendar year 2026, "
             "with 8,760 hourly interval starts; WindVel (m/s) is mapped.", True),
            ("The site observations cover calendar year 2026 in 8,760 hourly interval starts at fixed UTC+01:00 "
             "with no DST; wind speed is omitted.", False),
            ("The series covers calendar year 2026 with 8,760 hourly interval starts. "
             "Data are recorded at UTC+01:00 without DST. Wind is omitted.", False))
        rows = self.weather.data.decode().removeprefix(TAGS + HEADER).replace("Bay-19", "RW-6")
        for sentence, mapped in descriptions:
            with self.subTest(sentence=sentence):
                text = PIER + sentence
                entries = tuple(sheets.labels(text))
                header = HEADER + rows
                if not mapped:
                    header = "\n".join(line.rsplit(";", 1)[0] for line in header.splitlines())
                readings = document(PREAMBLE + header, "hourly.csv")
                book = evidence(text)
                location = station.metadata(book, entries, weather_data=readings.data)
                self.assertFalse(book.diagnostics)
                self.assertEqual(location, station.Station("Reed Wharf", 49.25, -0.31, 8, "France", 60))
                normalized = station.station_entries(entries)
                self.assertEqual(station._clock(normalized, None), ("RW-6", 2026, 3600))
                basis, = [token for name, token in normalized if name == "time basis"]
                self.assertEqual(basis.value, "no daylight saving")
                self.assertIn("line:4", basis.locator)
                self.assertRegex(basis.locator, r"(?:without|no) (?:daylight saving|DST)")
                result = station.observations(readings, document(text), PROJECT, (), entries=entries)
                self.assertEqual(len(result.timestamps_utc), 8760)
                self.assertEqual(result.wind_m_s is not None, mapped)
                no_latitude = replace(readings, data=readings.data.split(b"\n", 1)[1])
                with self.assertRaisesRegex(ValueError, "missing_unit.*line:3"):
                    station.observations(no_latitude, document(text), PROJECT, ())

    def test_grammatical_lead_does_not_discard_clock_contradictions_or_safety_terms(self):
        sentence = ("Weather observations use fixed UTC+01:00 without daylight saving for calendar year 2026, "
                    "with 8,760 hourly interval starts.")
        for before, after in (("+01:00", "+01:74"), ("+01:00", "+15:00"), ("without", "with"),
                              ("8,760", "8,700"), ("hourly", "60-metre"), ("interval starts", "interval ends"),
                              ("use fixed", "use an unapproved safety interlock at fixed"),
                              ("interval starts", "interval starts unless the emergency relay trips")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                station.site(document(PIER + sentence.replace(before, after)), PROJECT,
                             weather_data=(PREAMBLE + HEADER).encode())

    def test_positive_negative_and_unit_claims_are_checked_against_actual_columns(self):
        first = TAGS + HEADER + "Bay-19;2026-01-01 00:00;14;0;0\n"
        for claim, series, error in (
                ("Wind speed omitted", first, "wind observed but declared absent"),
                ("DHI (W/m²) is mapped", first, "dhi declared present but missing"),
                ("WindVel (m/s) is mapped", first.replace("WindVel (m/s)", "DHI_Wm2"), "wind declared present"),
                ("DHI not provided", first.replace("WindVel (m/s)", "DHI_Wm2"), "dhi observed but declared absent"),
                ("DHI (Wh/m²) is mapped", first.replace("WindVel (m/s)", "DHI_Wm2"), "conflicts with CSV units"),
                ("WindVel (mph) is mapped", first, "m/s"),
                ("WindVel (m/s) is mapped. Wind omitted", first, "conflicting wind channel")):
            with self.subTest(claim=claim), self.assertRaisesRegex(ValueError, error):
                text = LOCATION.rsplit("\n", 1)[0] + "\n" + claim
                station.observations(document(series, "samples.csv"), document(text), PROJECT, ())

    def test_site_design_temperatures_are_not_ambient_observations(self):
        text = LOCATION + "\nCell temperature range -12 to 66 °C."
        book = evidence(text)
        station.metadata(book, tuple(sheets.labels(text)), weather_data=self.weather.data)
        self.assertFalse(book.diagnostics)
        self.assertEqual({fact.field: fact.normalized for fact in book.facts if fact.scope == "module"},
                         {"cell_min_temperature": -12, "cell_max_temperature": 66})


class SurveyCorrespondenceTests(unittest.TestCase):
    def test_compact_ground_layout_is_context_not_an_implicit_pitch_change(self):
        layout = "Fixed-tilt ground layout of ten rows, two-up, 54-across, 5.40 m pitch, unlimited-row model"
        text = (layout + ".\nPlane: Rivet. Tilt 15 deg and azimuth -6 deg. Width 62 m and depth 58 m.\n"
                "Module dimensions: 1.1 x 2 m. Elevation 0.7 m, wiring loss 1% and mismatch 0.8%.")
        book = read_survey(text)
        self.assertFalse(book.diagnostics)
        quantity, geometry = book.facts
        self.assertEqual((quantity.field, quantity.normalized), ("local_quantity", 1080))
        field = json.loads(geometry.normalized)
        self.assertEqual((field["rows"], field["columns"], field["pitch_m"]), (2, 54, 5.4))
        self.assertIn(layout, geometry.locator)
        changed, = survey.overrides(mandate(layout + ". Dawn changes tilt to 19 degrees.", text))
        self.assertEqual(json.loads(changed.normalized), {**field, "tilt_deg": 19})
        for extra in ("Safety interlock must trip", "Unknown operating limit: 36 kN"):
            with self.subTest(extra=extra):
                blocked = read_survey(text + "\n" + extra)
                self.assertIn("unknown_material_clause", blocked.diagnostics[0])
                self.assertIn("line:4", blocked.diagnostics[0])

    def test_variable_face_note_locks_only_the_retained_section_in_survey_or_mandate(self):
        note = "Two active roof faces; only section 1 varies between options while section 2 remains fixed"
        base = ROOF.replace("Alpha", "1").replace("Beta", "2")
        layout = base.replace("C&I rooftop layout with two active roof faces.", "C&I rooftop layout. " + note + ".")
        book = read_survey(layout)
        self.assertFalse(book.diagnostics)
        geometry = [fact for fact in book.facts if fact.field == "geometry"]
        self.assertEqual({fact.applicability for fact in geometry}, {"Quay", "Shed"})
        self.assertTrue(all("section 2 remains fixed" in fact.locator for fact in geometry))
        for source, context in ((layout, ""), (base, note + ". ")):
            with self.subTest(context=context):
                change = context + "Dawn raises tilt on section 1 to 14 degrees."
                changed, = survey.overrides(mandate(change, source))
                self.assertEqual((changed.applicability, json.loads(changed.normalized)["tilt_deg"]), ("Quay", 14))
                with self.assertRaisesRegex(ValueError, "locked geometry"):
                    list(survey.overrides(mandate(context + "Dawn raises tilt on section 2 to 14 degrees.", source)))
        with self.assertRaisesRegex(ValueError, "distinct surveyed sections"):
            read_survey(layout.replace("section 2 remains", "section 1 remains"))
        forbidden = read_survey(layout.replace("remains fixed", "remains fixed unless an interlock trips"))
        self.assertIn("unknown_material_clause", " ".join(forbidden.diagnostics))

    def test_ground_table_height_is_not_the_number_of_rows_in_the_field(self):
        for high in ("two-up", "2-up"):
            book = read_survey(GROUND.replace("two-up", high))
            self.assertFalse(book.diagnostics)
            quantity, geometry = book.facts
            self.assertEqual((quantity.field, quantity.normalized, quantity.scope), ("local_quantity", 682, "plane"))
            field = json.loads(geometry.normalized)
            self.assertEqual((field["rows"], field["columns"], field["family"]), (2, 31, "fixed_ground"))
            self.assertEqual((field["elevation_m"], field["tilt_deg"], field["pitch_m"]), (0.5, 13, 4.5))
            self.assertEqual((field["module_width_m"], field["module_length_m"]), (1.1, 2))
            self.assertIn("unlimited-row shading model", geometry.locator)
            self.assertIn("line:3", geometry.locator)

    def test_two_faces_keep_distinct_orientation_and_section_identity(self):
        book = read_survey(ROOF)
        self.assertFalse(book.diagnostics)
        planes = {fact.applicability: json.loads(fact.normalized) for fact in book.facts if fact.field == "geometry"}
        self.assertEqual(set(planes), {"Quay", "Shed"})
        self.assertEqual((planes["Quay"]["azimuth_deg"], planes["Shed"]["tilt_deg"]), (-75, 11))
        self.assertEqual((planes["Shed"]["module_width_m"], planes["Quay"]["columns"]), (1.05, 12))
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == "roof_section"], ["Alpha", "Beta"])
        with self.assertRaisesRegex(ValueError, "active plane count"):
            read_survey(ROOF.replace("two active", "three active"))

    def test_signed_permission_cites_separate_holds_without_inventing_a_roof_clearance(self):
        for grant, subject in (("Section Quay is authorized for sensitivity study only", "Quay"),
                               ("Sensitivity analysis is permitted on section Quay only", "Quay"),
                               ("Study-only permission is granted for section Quay", "Quay"),
                               ("For section Quay, simulation is permitted for sensitivity analysis only", "Quay"),
                               ("The whole study is approved for analysis only", PROJECT)):
            book = read_survey(PERMIT.replace("Section Quay is authorized for sensitivity study only", grant))
            self.assertFalse(book.diagnostics)
            permission, = book.facts
            self.assertEqual((permission.field, permission.condition, permission.applicability),
                             ("study_only_authority", "study_only", subject))
            for detail in ("Juno Fields", "line:3", "line:4", "structural survey"):
                self.assertIn(detail, permission.locator)
            for action in ("recommendation", "construction", "quotation"):
                self.assertIn(action, permission.normalized.lower())

    def test_standalone_section_record_binds_permission_without_repeating_geometry(self):
        heading = "Roof section survey\nProject: AlderDock; Signed by: Ari Bell\nPlane: Loft; Roof section: Eave-6\n"
        holds = "Recommendation, construction and quotation remain prohibited pending a structural survey."
        for grant, subject in (("Sensitivity analysis is permitted on section Eave-6 only.", "Loft"),
                               ("The entire study is approved for analysis only.", PROJECT)):
            with self.subTest(grant=grant):
                book = read_survey(heading + grant + "\n" + holds)
                self.assertFalse(book.diagnostics)
                facts = {fact.field: fact for fact in book.facts}
                self.assertEqual(set(facts), {"roof_section", "study_only_authority"})
                self.assertEqual((facts["roof_section"].applicability, facts["roof_section"].normalized), ("Loft", "Eave-6"))
                permit = facts["study_only_authority"]
                self.assertEqual((permit.applicability, permit.condition), (subject, "study_only"))
                self.assertIn(holds.rstrip("."), permit.normalized)
                self.assertIn("line:5", permit.locator)
                self.assertIn("Ari Bell", permit.locator)
        whole = read_survey(heading.split("Plane:")[0] + "Study-only permission is granted for the whole study.\n" + holds)
        self.assertFalse(whole.diagnostics)
        self.assertEqual([(fact.field, fact.applicability) for fact in whole.facts], [("study_only_authority", PROJECT)])

    def test_draft_denial_or_unknown_interlock_never_yields_clean_permission(self):
        for text in (PERMIT.replace("Signed by: Juno Fields", "Unsigned"), PERMIT.replace("Juno Fields", "Draft"),
                     PERMIT.replace("authorized", "not authorized"), PERMIT.replace("authorized", "denied"),
                     PERMIT.replace("authorized", "awaiting approval")):
            with self.subTest(text=text):
                try:
                    book = read_survey(text)
                except ValueError:
                    continue
                self.assertFalse(any(fact.field == "study_only_authority" for fact in book.facts))
                self.assertTrue(book.diagnostics)
        book = read_survey(PERMIT + "\nAn isolation interlock must trip before access.")
        self.assertIn("unknown_material_clause", book.diagnostics[0])
        self.assertIn("line:5", book.diagnostics[0])

    def test_labels_are_not_a_grant_and_separate_prohibitions_cannot_be_overridden(self):
        for statement in ("Permission: simulation prohibited", "Permission: pending", "Study permit: draft",
                          "Study only authority: no", "Study permit: granted. Simulation is not permitted"):
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                read_survey("Signed by: Val Stone\nPlane: Atrium\n" + statement)
        book = read_survey("Roof section survey\nSigned by: Val Stone\nRoof section: Atrium\n"
                           "Sensitivity study is permitted. Do not recommend, build or quote until a structural survey.")
        self.assertFalse(book.diagnostics)
        self.assertEqual([(fact.field, fact.applicability) for fact in book.facts], [("study_only_authority", "Atrium")])

    def test_cold_and_hot_design_limits_are_cited_and_ordered(self):
        text = "Site survey\nCold design condition -17 °C and hot design condition 68 °C."
        book = read_survey(text)
        self.assertFalse(book.diagnostics)
        self.assertEqual([(fact.field, fact.normalized, fact.unit, fact.applicability) for fact in book.facts],
                         [("cell_min_temperature", -17, "degC", PROJECT), ("cell_max_temperature", 68, "degC", PROJECT)])
        self.assertTrue(all("line:2" in fact.locator for fact in book.facts))
        for value in ("65 to -17 °C", "-17 to 68 °F", "-17 to 68", "-17 to -17 °C"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                read_survey("Site survey\nCell temperature range " + value)

    def test_short_thermal_terms_require_explicit_celsius_and_correct_order(self):
        for description in ("Cold condition -15 °C. Hot condition 65 °C.",
                            "Minimum temperature -15 degC, maximum temperature 65 degC.",
                            "Min cell temperature: -15 °C; Max cell temperature: 65 °C",
                            "The cold condition is -15 °C and the hot condition is 65 °C."):
            with self.subTest(description=description):
                book = read_survey("Site survey\n" + description)
                self.assertFalse(book.diagnostics)
                self.assertEqual([(fact.field, fact.normalized, fact.unit) for fact in book.facts],
                                 [("cell_min_temperature", -15, "degC"), ("cell_max_temperature", 65, "degC")])
                self.assertTrue(all("line:2" in fact.locator for fact in book.facts))
        for invalid in ("Cold condition -15", "Hot condition 150 °F", "Minimum temperature 250 K",
                        "Minimum temperature 65 °C and maximum temperature -15 °C"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                read_survey("Site survey\n" + invalid)

    def test_multi_sentence_section_changes_preserve_other_planes_and_signed_bounds(self):
        text = ("Option Dawn raises tilt on section Alpha by 3 degrees. Set pitch to 5.6 m, azimuth to -70°, "
                "wiring loss to 1.5% and mismatch to 0.9%. Keep section Beta unchanged.")
        facts = mandate(text)
        changed, = survey.overrides(facts)
        self.assertEqual((changed.model_column, changed.applicability), ("candidate=Dawn", "Quay"))
        base = next(fact for fact in facts if fact.field == "geometry" and fact.applicability == "Quay")
        self.assertEqual(json.loads(changed.normalized), {**json.loads(base.normalized), "tilt_deg": 11,
                         "pitch_m": 5.6, "azimuth_deg": -70, "wiring_loss": .015, "mismatch": .009})
        self.assertIn(base.fact_id, changed.locator)
        self.assertIn(facts[-1].fact_id, changed.locator)
        for lock in ("Retain pitch", "Keep section Alpha unchanged", "Section Alpha is locked",
                     "Wiring loss is locked", "Preserve azimuth"):
            with self.subTest(lock=lock), self.assertRaisesRegex(ValueError, "locked geometry"):
                list(survey.overrides(mandate(text + " " + lock)))
        wrong_source = replace(facts[-1], revision="B")
        with self.assertRaises(ValueError):
            list(survey.overrides([*facts[:-1], wrong_source]))

    def test_single_ground_plane_can_be_implicit_but_two_roof_poses_cannot(self):
        text = "Dawn changes pitch to 5 m. Dusk retains pitch. Dusk changes tilt to 19 degrees."
        changed = {fact.model_column: json.loads(fact.normalized) for fact in survey.overrides(mandate(text, GROUND))}
        self.assertEqual((changed["candidate=Dawn"]["pitch_m"], changed["candidate=Dusk"]["pitch_m"]), (5, 4.5))
        self.assertEqual((changed["candidate=Dawn"]["tilt_deg"], changed["candidate=Dusk"]["tilt_deg"]), (13, 19))
        with self.assertRaisesRegex(ValueError, "one surveyed plane"):
            list(survey.overrides(mandate(text)))

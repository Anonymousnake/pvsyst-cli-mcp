"""Invented source documents for clause, string register and station evidence."""

from dataclasses import replace
from datetime import datetime, timedelta
from random import Random
import unittest

from pvsyst_auto.intake import circuits, sheets, station
from pvsyst_auto.intake.packet import Document, inspect_documents
from pvsyst_auto.intake.tokens import Evidence, Token


SCOPE = "Polder-62"
CHANNELS = ("clock=interval start YYYY-MM-DD HH:MM; mast=station ID; light=horizontal global W/m2; "
            "heat=ambient degC; breeze=wind m/s")
METADATA = """Station metadata | Project: Polder-62; Site: Salt Meadow. Station_ID: WX-3
Latitude_deg: 49.25; Longitude_deg: -1.625 | Country: France; Altitude_m: 18
Fixed UTC offset: UTC+1. Calendar year: 2028; Calendar: leap year
Time_step_min=60 | Timestamp convention: interval_start"""
HEADERS = "home_run,plane_id,module_model,modules_per_string,inverter_id,tracker,input,tilt_deg,azimuth_deg"
STRING = "F1,Lake,Raft 4.2,18,Z1,1,A,27,-41"


def document(text, seed=318):
    random = Random(seed)
    name = f"note-{random.randrange(10**8):08d}.{random.choice(('txt', 'csv', 'dat'))}"
    return Document(name, "text", "unversioned", text.encode())


def register(text, kind=None):
    book = Evidence(document(text).source(SCOPE), SCOPE)
    groups = circuits.register(book, text, kind or circuits.role(text))
    return book, groups


def weather(hours):
    start = datetime(2028, 1, 1)
    rows = (f"{start + timedelta(hours=index):%Y-%m-%d %H:%M};WX-3;0;9;2.2\n" for index in range(hours))
    return document("interval_start;station_id;GHI_Wm2;Tamb_C;Wind_ms\n" + "".join(rows), 72)


class SheetTests(unittest.TestCase):
    def test_clock_first_clauses_and_material_terms_after_a_list(self):
        text = ("07:45 local; UTC offset: +01:00 | Station ID: Fen-5. Issued utility permit; Permit ID: IX-4; "
                "Export_limit_kw=26.5. Options: Wisp; Fir | Caution, do not construct. Approved_capacity_mw: 0.04")
        entries = tuple(sheets.labels(text))
        self.assertEqual([(name, token.value) for name, token in entries], [
            ("", "07:45 local"), ("utc offset", "+01:00"), ("station id", "Fen-5"), ("", "Issued utility permit"),
            ("permit id", "IX-4"), ("export limit", "26.5 kW"), ("options", "Wisp; Fir"),
            ("", "Caution, do not construct"), ("approved capacity", "0.04 MW")])
        self.assertEqual(entries[-2][1].locator, f"line:1:char:{text.index('Caution') + 1}")

    def test_money_periods_and_conflicting_values(self):
        text = "import_rate_chf_per_kwh: 0.15; export_rate_gbp_mwh=95 | annual_opex_cad_per_year: 500"
        self.assertEqual([(name, token.value) for name, token in sheets.labels(text)], [
            ("import rate", "0.15 CHF/kWh"), ("export rate", "95 GBP/MWh"), ("annual opex", "500 CAD/year")])
        for bad in ("import_rate_chf_per_kwh: 0.15 CHF/MWh", "annual_opex_cad_yr: 500 EUR/year",
                    "annual_opex_cad_yr: 500 CAD", "export_limit_kw: 16 MW", "latitude_deg: 30 m"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "incompatible_units"):
                tuple(sheets.labels(bad))

    def test_located_clauses_without_splitting_times_equipment_or_decimal_values(self):
        line = "  At 09:45.  Module model: R.L. Bloom 4.1; Pitch_m = 3.05 | Start: 14:50. Limit: 32 W."
        entries = tuple(sheets.labels("\n" + line))
        self.assertEqual([(name, token.value) for name, token in entries], [
            ("", "At 09:45"), ("module model", "R.L. Bloom 4.1"), ("pitch", "3.05 m"),
            ("start", "14:50"), ("limit", "32 W")])
        for (_, token), clause in zip(entries, ("At", "Module", "Pitch", "Start", "Limit"), strict=True):
            self.assertEqual(token.locator.split(" | ")[0], f"line:2:char:{line.index(clause) + 1}")
        self.assertIn("Pitch_m = 3.05", entries[2][1].locator)

    def test_lists_coordinates_legends_and_prose(self):
        text = ("Options: Aspen;Flax|Reed; Plane origin: 1.2 m; -5 m. Retain old cables.\n"
                f"Channel legend: {CHANNELS}; Year: 2028\nOrigin: (20 m; 9 m) | Notes: check, sign and issue.")
        self.assertEqual([(name, token.value) for name, token in sheets.labels(text)], [
            ("options", "Aspen;Flax|Reed"), ("plane origin", "1.2 m; -5 m"), ("", "Retain old cables"),
            ("channel legend", CHANNELS), ("year", "2028"), ("origin", "(20 m; 9 m)"),
            ("notes", "check, sign and issue")])
        self.assertEqual(sheets.table_parts(text), (text, ""))
        entries = sheets.labels("Signed by: Dr. Elm. Option: A. Do not construct.")
        self.assertEqual([(name, token.value) for name, token in entries],
                         [("signed by", "Dr. Elm"), ("option", "A"), ("", "Do not construct")])

    def test_heading_suffixes_and_incompatible_units(self):
        for raw, expected in (("tilt_deg", ("tilt", "deg")), ("pitch_m", ("pitch", "m")),
                              ("area_mm2", ("area", "mm2")), ("capex_eur", ("capex", "EUR")),
                              ("annual_opex_eur_yr", ("annual opex", "EUR/year")),
                              ("import_rate_nzd_kwh", ("import rate", "NZD/kWh")),
                              ("export_limit_kw", ("export limit", "kW")), ("mismatch_pct", ("mismatch", "%")),
                              ("candidate_id", ("candidate id", "")), ("tilt", ("tilt", ""))):
            with self.subTest(raw=raw):
                self.assertEqual(sheets.heading(Token(raw, "header")), expected)
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            tuple(sheets.labels("Tilt_deg=51 m"))
        equivalent = dict(sheets.labels("Tilt_deg=51°; Area_mm2=7 mm²; UTC_offset_min=60 minutes"))
        self.assertEqual([token.value for token in equivalent.values()], ["51 deg", "7 mm2", "60 min"])
        with self.assertRaisesRegex(ValueError, "missing_unit"):
            sheets.degrees(dict(sheets.labels("Tilt=18"))["tilt"])

    def test_table_not_prose_and_original_rows(self):
        text = 'Field|Value|Unit\nmodule model|"Iris | 4.7"|\ntilt_deg|18|deg\n'
        entries = dict(sheets.labels(text))
        self.assertEqual(entries["module model"].value, "Iris | 4.7")
        self.assertEqual(entries["tilt"].value, "18 deg")
        self.assertIn("line:3:column:2", entries["tilt"].locator)
        prefix = "For comparison, do not build.\nReview notes, verify first.\nProject: Polder-62; Revision: A"
        head, body = sheets.table_parts(prefix + "\n" + HEADERS + "\n" + STRING)
        self.assertEqual(head, prefix)
        self.assertTrue(body.startswith("\n\n\n" + HEADERS))


class RegisterTests(unittest.TestCase):
    def test_header_only_register_is_classified_and_refused(self):
        for alias, terminal, title in (("home_run", "input", ""), ("string_id", "port", "Installed string register\n"),
                                       ("circuit_id", "terminal", "Proposed wiring schedule\n")):
            header = HEADERS.replace("home_run", alias).replace("input", terminal)
            source = document(title + header + "\n\n")
            with self.subTest(alias=alias):
                inspected = inspect_documents(SCOPE, (source,))
                self.assertIn("empty circuit register", " ".join(inspected.batch.diagnostics))
                with self.assertRaisesRegex(ValueError, "empty circuit register"):
                    register(title + header)

    def test_shuffled_columns_aliases_conductors_and_geometry_provenance(self):
        random = Random(3451)
        for run, port, axis, delimiter in (("home_run", "input", "option", "|"), ("string_id", "port", "candidate", ";"),
                                           ("circuit_id", "terminal", "candidate_id", "\t")):
            columns = dict(zip(HEADERS.split(","), STRING.split(","), strict=True))
            columns[run] = columns.pop("home_run")
            columns[port] = columns.pop("input")
            columns.update({axis: "Elm", "role": "proposed", "cable_length_m": "61", "area_mm2": "6", "metal": "Cu",
                            "row_pitch_cm": "482", "elevation [mm]": "712"})
            names = random.sample(list(columns), len(columns))
            text = delimiter.join(names) + "\n" + delimiter.join(columns[name] for name in names)
            with self.subTest(run=run, delimiter=delimiter):
                book, groups = register(text)
                self.assertEqual(book.diagnostics, [])
                (candidate, topology, (member,)), = groups
                self.assertEqual((candidate, member.endpoint), ("candidate=Elm", ("F1", "Z1", "1", "A")))
                self.assertEqual(topology.strings, (member.assignment,))
                self.assertEqual({name: value for name, value, token in member.geometry},
                                 {"tilt_deg": 27.0, "azimuth_deg": -41.0, "pitch_m": 4.82, "elevation_m": .712})
                self.assertEqual(member, replace(member, geometry=()))
                for name, value, token in member.geometry:
                    self.assertIs(type(value), float)
                    self.assertIn("line:2:column:", token.locator)
                    self.assertIn("line:1:column:", token.locator)
                self.assertFalse(any(fact.field == "installed_wiring" for fact in book.facts))

    def test_disconnected_member_is_checked_without_energizing_it(self):
        text = (f"As-built string schedule\n{HEADERS},state\n{STRING},connected\n"
                "F2,Lake,Raft 4.2,18,Z1,1,B,27,-41,locked_open")
        book, groups = register(text)
        self.assertEqual(book.diagnostics, [])
        (axis, topology, members), = groups
        self.assertEqual((axis, len(members), len(topology.strings)), ("project", 2, 1))
        self.assertEqual(members[1].state, "locked_open")
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == "total_quantity"], [18])
        with self.assertRaisesRegex(ValueError, "conflicting tilt_deg.*line:3:.*line:4:"):
            register(text.replace("B,27", "B,13"))
        with self.assertRaisesRegex(ValueError, "duplicate endpoint"):
            register(text.replace("B,27", "A,27"))

    def test_geometry_axes_and_bearing(self):
        header = HEADERS.replace("azimuth_deg", "bearing_clockwise_from_north_deg")
        text = (f"Proposed wiring register\n{header},candidate\n{STRING.replace('-41', '139')},Ice\n"
                "F1,Lake,Raft 4.2,18,Z1,1,A,17,0,Sun\nF2,Sea,Raft 4.2,18,Z1,1,B,35,205,Sun")
        book, groups = register(text)
        self.assertEqual(book.diagnostics, [])
        self.assertEqual([member.geometry[1][1] for axis, topology, members in groups for member in members],
                         [-41, 180, 25])
        with self.assertRaisesRegex(ValueError, "conflicting tilt_deg"):
            register(text.replace("F2,Sea", "F2,Lake"))

    def test_reject_missing_contradictory_or_unknown_evidence(self):
        text = f"Installed circuit register\n{HEADERS}\n{STRING}"
        for bad, diagnostic in ((text.replace("tilt_deg", "tilt"), "missing_unit"),
                                (text.replace("tilt_deg", "tilt_m"), "incompatible_units"),
                                (text.replace("tilt_deg", "pitch_m").replace(",27,", ",0,"), "invalid pitch"),
                                (text.replace("tilt_deg", "elevation_m").replace(",27,", ",-1,"), "invalid elevation"),
                                (text.replace(",27,", ",91,"), "tilt out of range"),
                                (text.replace("-41", "181"), "azimuth out of range"),
                                (text.replace(",27,", ",,"), "missing circuit value"),
                                (text.replace("tilt_deg", "fuse_rating"), "unknown circuit column"),
                                (text.replace("tilt_deg", "area_mm2"), "incomplete conductor"),
                                (text.replace("input", "candidate"), "incomplete circuit"),
                                (text.replace("input", "input,candidate").replace(",A,", ",A,Elm,"), "cannot scope"),
                                (text.replace("input", "input,role").replace(",A,", ",A,design,"), "contradictory"),
                                (text.replace("input", "input,state").replace(",A,", ",A,unconfirmed,"), "identify"),
                                (text.split("\n", 1)[1], "identify")):
            with self.subTest(diagnostic=diagnostic):
                book, groups = register(bad)
                self.assertEqual(groups, ())
                self.assertIn(diagnostic, " ".join(book.diagnostics))
        with self.assertRaisesRegex(ValueError, "contradictory register title"):
            register(text, "proposal")
        with self.assertRaisesRegex(ValueError, "duplicate table column"):
            register(text.replace("input", "input,port"))


class StationTests(unittest.TestCase):
    def test_weather_file_labels_join_original_documents_without_path_like_locators(self):
        readings = weather(8784)
        for label in ("Weather file", "weather_file"):
            line = f"Calendar: leap year | {label}: {readings.name}"
            text = METADATA.replace("Calendar: leap year", "").rstrip() + "\n" + line
            with self.subTest(label=label):
                location = document(text)
                packet = inspect_documents(SCOPE, (location, readings))
                self.assertEqual(packet.batch.diagnostics, ())
                fact, = [fact for fact in packet.batch.facts if fact.field == "weather_file"]
                self.assertEqual((fact.raw, fact.normalized, fact.source_id), (readings.name, readings.name, location.name))
                self.assertIn(f"line:5:char:{line.index(label) + 1}", fact.locator)
                self.assertIn(label, fact.locator)
                self.assertNotIn(" file:", fact.locator.casefold())
                self.assertEqual(packet.weather().source_sha256, readings.source(SCOPE).sha256)

    def test_weather_references_do_not_strip_unsafe_prefixes_to_match_the_basename(self):
        readings = weather(1)
        for label in ("Weather file", "weather_file"):
            for prefix in ("../", "~\\", "/", "D:\\", "\\\\server\\", "file:", "https://invalid.example/"):
                location = document(METADATA + f"\n{label}: {prefix}{readings.name}")
                with self.subTest(label=label, prefix=prefix), self.assertRaisesRegex(ValueError, "unsafe weather file"):
                    station.observations(readings, location, SCOPE, ())

    def test_incomplete_location_preamble_is_a_validation_error(self):
        site = station.site(document(METADATA), SCOPE)
        for data in (b"", b"#Site;Salt Meadow\n", b"#Latitude;49.25\n\nclock;station\n", b"#Site\nclock;station\n",
                     b"#Site;Salt Meadow\nclock\n", b"#Site;\nclock;station\n", b'#Country;"France\nclock;station\n'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                station._check_location(data, site)

    def test_separate_legend_requires_consistent_identity_offset_and_mapping(self):
        raw = f"Weather legend\nStation_ID: WX-3; UTC offset: +01:00\nChannel legend: {CHANNELS}"
        for source in (raw, raw.replace("Channel legend: ", ""),
                       f"Weather instructions\nStation ID WX-3; UTC offset +60 minutes.\n{CHANNELS}"):
            sheet = document(source)
            binding = station.legend(sheet, SCOPE)
            self.assertEqual(binding.source_sha256, sheet.source(SCOPE).sha256)
            self.assertEqual((binding.station_id, binding.utc_offset_minutes), ("WX-3", 60))
        for bad in (raw.replace("WX-3", "WX-5"), raw.replace("+01:00", "UTC-1"),
                    raw + "\nStation ID WX-3; UTC offset +60 minutes.", raw + "\n" + CHANNELS):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "conflicts|unknown|ambiguous"):
                station.observations(weather(1), document(METADATA), SCOPE, (document(bad),))

    def test_offsets_and_equivalent_measurements(self):
        for offset, minutes in (("UTC+1", 60), ("+01:00", 60), ("+60 min", 60), ("UTC-03:30", -210),
                                ("UTC+05:45", 345), ("UTC", 0), ("-12:00", -720), ("UTC+14", 840)):
            with self.subTest(offset=offset):
                sheet = document(METADATA.replace("UTC+1", offset) + f"; utc_offset_minutes={minutes}; elevation=1800 cm")
                self.assertEqual(station.site(sheet, SCOPE), station.Station("Salt Meadow", 49.25, -1.625, 18, "France", minutes))
        for offset in ("-00:00", "UTC-00:00", "+14:01", "UTC-13", "+02:60", "60", "UTC+1 DST", "90.1 min"):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                station.site(document(METADATA.replace("UTC+1", offset)), SCOPE)

    def test_leap_calendar_file_binding_and_prefiltered_station_clauses(self):
        readings = weather(8784)
        text = METADATA + f"; Weather_file: readings/{readings.name.upper()}\nPlane: West | Elevation_m: 2"
        location = document(text)
        entries = tuple(sheets.labels(text.split("\nPlane:")[0]))
        with self.assertRaises(ValueError):
            station.site(location, SCOPE)
        self.assertEqual(station.site(location, SCOPE, entries=entries).offset, 60)
        series = station.observations(readings, location, SCOPE, (), entries=entries)
        self.assertEqual((series.cadence_seconds, len(series.timestamps_utc)), (3600, 8784))
        self.assertEqual(series.source_sha256, readings.source(SCOPE).sha256)
        self.assertEqual(series.wind_m_s[0], 2.2)
        with self.assertRaisesRegex(ValueError, "weather file"):
            station.observations(replace(readings, name=document("another", 77).name), location, SCOPE, (), entries=entries)

    def test_explicit_legend_and_metadata_must_match_original_series(self):
        readings = weather(1)
        custom = replace(readings, data=("clock;mast;light;heat;breeze\n" + "2028-01-01 00:00;WX-3;0;9;2.2").encode())
        location = document(METADATA + f"\nChannel legend: {CHANNELS}")
        with self.assertRaisesRegex(ValueError, "missing_coverage"):
            station.observations(custom, location, SCOPE, ())
        with self.assertRaisesRegex(ValueError, "header does not match"):
            station.observations(readings, location, SCOPE, ())
        with self.assertRaisesRegex(ValueError, "weather metadata mismatch"):
            station.observations(replace(readings, data=b"#Latitude;47\n" + readings.data), document(METADATA), SCOPE, ())

    def test_station_conflicts_and_incomplete_clock_are_not_inferred(self):
        readings = weather(1)
        for text, diagnostic in ((METADATA + "; lat_deg: 49.265", "conflicting"),
                                 (METADATA + "; UTC offset: +02:00", "conflicting"),
                                 (METADATA + "; sample quality: provisional", "unknown_material_clause"),
                                 (METADATA + "; weather file: ../unbound.csv", "unsafe weather"),
                                 (METADATA.replace("leap year", "365 days"), "calendar"),
                                 (METADATA.replace("2028", "2027").replace("leap year", "365 days"), "weather year"),
                                 (METADATA.replace("Station_ID: WX-3", ""), "missing"),
                                 (METADATA.replace("WX-3", "WX-4"), "station_id changes"),
                                 (METADATA.replace("Time_step_min=60", ""), "missing"),
                                 (METADATA.replace("interval_start", "interval end"), "convention"),
                                 (METADATA.replace("Latitude_deg", "Latitude"), "missing_unit"),
                                 (METADATA, "missing_coverage")):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(ValueError, diagnostic):
                station.observations(readings, document(text), SCOPE, ())

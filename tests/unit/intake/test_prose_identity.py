"""Independently composed correspondence and geographic measurements."""

import unittest

from pvsyst_auto.intake import authority, sheets
from pvsyst_auto.intake.tokens import Token


def fields(text):
    return [(name, token.value) for name, token in sheets.labels(text)]


class CorrespondenceTests(unittest.TestCase):
    def test_sentences_and_soft_wraps_keep_punctuation_and_exact_positions(self):
        first = "The crew met at the quay, with the drafter and the carpenter, and walked the old path"
        second = "  along the bank, at low tide, with the boatyard team.  We enclose a sketch (east, west and centre)."
        third = "  The crew — together with the caretaker — agreed on the spelling, and left at noon."
        text = "\n".join((first, second, "", third))
        entries = tuple(sheets.labels(text))
        self.assertEqual(fields(text), [
            ("", first + " " + second.strip().split(".")[0]),
            ("", "We enclose a sketch (east, west and centre)"), ("", third.strip()[:-1])])
        self.assertIn("line:1:char:1", entries[0][1].locator)
        self.assertIn("line:2:char:3", entries[0][1].locator)
        self.assertEqual(entries[1][1].locator, f"line:2:char:{second.index('We') + 1}")
        self.assertEqual(entries[2][1].locator, "line:4:char:3")
        self.assertFalse(any(sheets.material(*entry) for entry in entries))

    def test_operating_sentence_stays_whole_until_a_real_field_or_safety_clause(self):
        sentence = ("Compare the original frame (at the gate, with old clips), a spare frame and a deeper one, "
                    "with both leads at the same terminal")
        text = sentence + ", and Document ID: FA-9, Interlock: wind input bypassed."
        self.assertEqual(fields(text), [("", sentence), ("document id", "FA-9"), ("interlock", "wind input bypassed")])
        for separator in (", ", " and ", " with ", " at ", " — "):
            with self.subTest(separator=separator):
                entries = tuple(sheets.labels(sentence + separator + "Hazard: exposed bus"))
                self.assertEqual(entries[0][1].value, sentence)
                self.assertEqual(entries[1][0], "hazard")
                self.assertTrue(sheets.material(*entries[1]))

    def test_metadata_words_in_discussion_are_not_fields(self):
        for prose in ("Year end comes after the count", "Year-round access is helpful", "Calendar year end",
                      "Observation year is uncertain", "Year 2019 estimates", "Wind load is discussed elsewhere",
                      "Wind tunnel reports are attached", "DHI sensors are described in the appendix",
                      "Elevation view of the roof", "Altitude of the drawing", "Latitude of the map",
                      "Longitude for the map", "Site access is via the lane", "Site Access", "Date of birth",
                      "Status of the earlier letter", "Source material was filed yesterday"):
            with self.subTest(prose=prose):
                self.assertEqual(fields(prose), [("", prose)])

    def test_station_statements_and_years_remain_typed(self):
        text = ("Calendar year is 2032, latitude 35.25 degrees south, longitude 107.3 decimal degrees east, "
                "and altitude 0.37 km. Wind data are available. DHI measurements are not supplied.")
        self.assertEqual(fields(text), [("calendar year", "2032"), ("latitude", "35.25 degrees south"),
                                        ("longitude", "107.3 decimal degrees east"), ("altitude", "0.37 km"),
                                        ("wind channel", "present"), ("diffuse channel", "absent")])
        self.assertEqual(fields("Wind is mapped to column gust [m/s]. DHI mapped to haze [W/m2]."), [
            ("channel legend", "gust=Wind [m/s]"), ("channel legend", "haze=DHI [W/m2]")])
        self.assertEqual(fields("Coordinates: 35 degrees south, 107 degrees east"), [
            ("latitude", "35 degrees south"), ("longitude", "107 degrees east")])
        self.assertEqual(fields("Site Black Reef, Wind and DHI are present, no DST."), [
            ("site", "Black Reef"), ("wind channel", "present"), ("diffuse channel", "present"),
            ("time basis", "no daylight saving")])

    def test_residual_material_is_not_a_word_or_number_count(self):
        benign = ("Two colleagues met with the current survey team in 2028",
                  "The wind load report and the elevation view are enclosed for reference",
                  "A copy of the earlier correspondence for project LK-407 is on file",
                  "The attached letter dates from May 3, 2029", "See page 14 and figure 8 for background")
        for prose in benign:
            with self.subTest(prose=prose):
                self.assertFalse(sheets.material("", Token(prose, "line:1:char:1")))
        for text in ("Trip circuit is open", "The auxiliary relay trips", "System derating applies",
                     "Operation remains under suspension", "The emergency interlock failed",
                     "Work is forbidden", "Never connect the reserve feed", "No substitutions",
                     "Transient ceiling of 8.5", "The spare has a rating of 90 A", "41 kPa", "Setpoint is unconfirmed",
                     "Maintenance access is prohibited", "The panel is unsafe", "The project requires isolation"):
            with self.subTest(text=text):
                self.assertTrue(sheets.material("", Token(text, "line:1:char:1")))
        for name in ("hazard", "interlock", "unfamiliar property"):
            self.assertTrue(sheets.material(name, Token("clear", "line:3:char:2")))

    def test_signer_cannot_swallow_a_trip_or_an_unknown_rating(self):
        for warning in ("an interlock trips at dusk", "entry is prohibited", "maximum pressure 14 bar",
                        "suspension remains in force", "the auxiliary rating is 8 kVA"):
            with self.subTest(warning=warning):
                line = "  Signed by Mira Chen, " + warning
                signer, residual = sheets.labels("\n" + line)
                self.assertEqual((signer[0], signer[1].value), ("signed by", "Mira Chen"))
                self.assertEqual(residual[1].locator, f"line:2:char:{line.index(warning) + 1}")
                self.assertTrue(sheets.material(*residual))


class IdentityTests(unittest.TestCase):
    def test_site_and_project_spans_are_independent_of_brackets_and_heading(self):
        for code in ("(CM4012)", "[CM4012]"):
            for prefix in ("", "Owner Study Mandate — ", "Roof Survey | ", "Site ", "Site name: "):
                with self.subTest(code=code, prefix=prefix):
                    line = f"   {prefix}Cedar Mesa {code}, rev 1"
                    entries = tuple(sheets.labels("\n" + line))
                    self.assertEqual([(name, token.value) for name, token in entries[-3:]],
                                     [("site", "Cedar Mesa"), ("project", "CM4012"), ("rev", "1")])
                    for name, token in entries[-3:-1]:
                        self.assertTrue(token.locator.startswith(f"line:2:char:{line.index(token.value) + 1} | "))
                        self.assertIn("Cedar Mesa " + code, token.locator)
                    self.assertEqual(sheets.project_mentions("\n" + line), (entries[-2][1],))

    def test_bare_code_requires_a_document_title_and_distinctive_code_shape(self):
        for separator in (" — ", "–", " · ", " • ", " | "):
            with self.subTest(separator=separator):
                line = f"Utility Connection Permit{separator}CM4012 | Rev. 1"
                self.assertEqual(fields(line), [("", "Utility Connection Permit"), ("project", "CM4012"), ("revision", "1")])
                mention, = sheets.project_mentions(line)
                self.assertTrue(mention.locator.startswith(f"line:1:char:{line.index('CM4012') + 1} | "))
        self.assertEqual(fields("Owner Study Mandate · CM4012 · Cedar Mesa"), [
            ("", "Owner Study Mandate"), ("project", "CM4012"), ("site", "Cedar Mesa")])
        text = "Cedar Mesa (CM4012)\nOwner Mandate — CM4012\nSurvey Report | NR-77"
        self.assertEqual([token.value for token in sheets.project_mentions(text)], ["CM4012", "CM4012", "NR-77"])
        for item in ("DRAFT", "revised", "2029-01-09", "2029/01/09", "2029", "kW", "MW", "m2", "W/m2", "N/A"):
            with self.subTest(item=item):
                self.assertEqual(sheets.project_mentions("Field Report — " + item), ())
        for text in ("The work continues — CR-7", "Option Blue (CR-7)", "Module Frame [PV-24]",
                     "Compare Cedar Mesa (CM4012)", "Power Density (W)", "Document ID (A-36)",
                     "Terminal Voltage (V)", "Fuse Current [A]", "Owner Mandate (DRAFT)", "Field Report [2029]"):
            with self.subTest(text=text):
                self.assertEqual(sheets.project_mentions(text), ())

    def test_slashes_in_measurements_dates_and_abbreviations_are_not_boundaries(self):
        for value in ("W/m2", "EUR/kWh", "m/s", "0.5%/yr", "2026/01/15", "N/A", "4/10 mm²"):
            with self.subTest(value=value):
                self.assertEqual(fields("Reading: " + value), [("reading", value)])
                self.assertEqual(fields(f"The note lists {value} for reference."), [("", f"The note lists {value} for reference")])
                self.assertFalse(any(mark[0] == "/" for mark in sheets.SEPARATORS.finditer(value)))
        path = "The entry points to archive/Project CF-9"
        self.assertEqual(fields(path), [("", path)])
        for slash in (" / ", "/"):
            line = slash.join(("Field Report", "Project EX-9", "Rev. H", "Site Red Bluff"))
            self.assertEqual(fields(line), [("", "Field Report"), ("project", "EX-9"), ("revision", "H"), ("site", "Red Bluff")])

    def test_banner_separators_are_interchangeable(self):
        for separator in (" — ", " – ", " · ", " • ", " | ", " / ", ", ", "—", "/"):
            with self.subTest(separator=separator):
                text = separator.join(("Field report", "Project JET-59", "Site Pine Haven", "Rev. D.2",
                                       "Document ID TS-40", "Issuer Valley Works", "Signed by A. Gupta"))
                self.assertEqual(fields(text), [("", "Field report"), ("project", "JET-59"), ("site", "Pine Haven"),
                                                ("revision", "D.2"), ("document id", "TS-40"),
                                                ("issuer", "Valley Works"), ("signed by", "A. Gupta")])
                self.assertIn(f"line:1:char:{text.index('Rev.') + 1}", dict(sheets.labels(text))["revision"].locator)

    def test_title_codes_are_cited_without_turning_issue_into_an_instruction(self):
        for title in ("Owner brief (JET-59)", "Owner brief [JET-59]", "[JET-59] Owner brief",
                      "Owner brief for project JET-59", "Owner brief project JET-59"):
            with self.subTest(title=title):
                text = title + " — Rev. M · Issued 2031-09-30 by Orchard & Vale"
                self.assertEqual(fields(text), [("", "Owner brief"), ("project", "JET-59"), ("revision", "M"),
                                                ("issue date", "2031-09-30"), ("issuer", "Orchard & Vale")])
                mention, = sheets.project_mentions(text)
                self.assertEqual(mention.value, "JET-59")
                self.assertTrue(mention.locator.startswith(f"line:1:char:{title.index('JET-59') + 1} | "))
                self.assertIn(title, mention.locator)

    def test_compact_title_and_dated_signature_are_separate_metadata(self):
        text = "Survey report — Project NW_66 rev. R signed by Dr. E. Hart on 2030-03-08."
        self.assertEqual(fields(text), [("", "Survey report"), ("project", "NW_66"), ("revision", "R"),
                                        ("signed by", "Dr. E. Hart"), ("signed on", "2030-03-08")])
        date = dict(sheets.labels(text))["signed on"]
        self.assertIn(f"line:1:char:{text.index('2030') + 1}", date.locator)
        self.assertIn("signed by Dr. E. Hart on 2030-03-08", date.locator)

    def test_issued_and_signed_dates_are_distinct_even_when_both_are_present(self):
        for issue in ("Issued on 2030-03-05", "Issued by Ridge Board on 2030-03-05", "Issuer Ridge Board on 2030-03-05"):
            with self.subTest(issue=issue):
                entries = tuple(sheets.labels(issue + "\nSigned by Dr. E. Hart on 2030-03-08"))
                self.assertEqual(sheets.one(entries, authority.ISSUE_DATES).value, "2030-03-05")
                self.assertEqual(sheets.one(entries, authority.SIGN_DATES).value, "2030-03-08")
                self.assertIn("signed on", sheets.PROVENANCE)
                self.assertNotIn("authorization", dict(entries))
        duplicates = tuple(sheets.labels("Signed by Jae Park on 2030-03-08\nSigned on: 2030-03-09"))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            sheets.one(duplicates, authority.SIGN_DATES)

    def test_project_heading_continues_into_comma_banner(self):
        text = ("Field review for project LA-47, rev. G, site Pine Pond, "
                "issued 2029-11-08 by Wood & Sons Ltd. and signed by Lina Cruz.")
        self.assertEqual(fields(text), [("", "Field review"), ("project", "LA-47"), ("revision", "G"),
                                        ("site", "Pine Pond"), ("issue date", "2029-11-08"),
                                        ("issuer", "Wood & Sons Ltd."), ("signed by", "Lina Cruz")])
        sentence = "We requested a review for project LA-47"
        self.assertEqual(fields(sentence), [("", sentence)])
        self.assertEqual([token.value for token in sheets.project_mentions(sentence)], ["LA-47"])

    def test_mentions_retain_repetition_disagreement_and_source_order(self):
        prose = "The ledger for project XR-12 mentions work at project XR-13 in passing."
        text = "Project code | XR-12 | Revision | C\n\n" + prose + "\nProject reference: XR-14"
        mentions = sheets.project_mentions(text)
        self.assertIsInstance(mentions, tuple)
        self.assertEqual([token.value for token in mentions], ["XR-12", "XR-12", "XR-13", "XR-14"])
        self.assertIn("line:1:column:2", mentions[0].locator)
        for token in mentions[1:3]:
            self.assertIn(f"line:3:char:{prose.index(token.value) + 1}", token.locator)
        with self.assertRaisesRegex(ValueError, "project_scope_mismatch.*line:4"):
            sheets.validate_scope(tuple(sheets.labels(text)), "XR-12")

    def test_non_project_identifiers_are_not_scope_evidence(self):
        text = ("Station ID: WX-804 | Document ID: SE-91 | Rev. F\n"
                "The project team filed a drawing (INV-34) with the project manager. "
                "Compare green [ALT-7] and blue (ALT-8). The project site is nearby. "
                "Project approval is sought. Check the projection at year end.")
        self.assertEqual(sheets.project_mentions(text), ())


class GeographicAngleTests(unittest.TestCase):
    def test_geographic_units_in_headings_and_cells_are_reconciled_before_conversion(self):
        for text in ("Latitude (decimal degrees): 44.5210\nLongitude (decimal degrees): -11.3456",
                     "Latitude [decimal degrees]: 44.5210 N\nLongitude [deg W]: 11.3456",
                     "Latitude [deg]: 44.5210 N\nLongitude (deg): 11.3456 west",
                     "Latitude (deg N): 44.5210\nLongitude [deg W]: 11.3456° W",
                     "Field,Value,Unit\nLatitude,44.5210 N,deg\nLongitude,11.3456,deg W",
                     "Latitude [deg] | 44.5210 N | Longitude [deg] | 11.3456 W"):
            with self.subTest(text=text):
                entries = dict(sheets.labels(text))
                self.assertEqual(sheets.coordinate_degrees(entries["latitude"]), 44.521)
                self.assertEqual(sheets.coordinate_degrees(entries["longitude"]), -11.3456)
                self.assertIn("Latitude", entries["latitude"].locator)
        for line, error in (("Latitude [m]: 44.5", "incompatible_units"), ("Latitude: 44.5", "missing_unit"),
                            ("Latitude [deg N]: 44.5 S", "incompatible_units"), ("Latitude [deg]: 44.5 m", "incompatible_units")):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, error):
                sheets.coordinate_degrees(dict(sheets.labels(line))["latitude"])
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            tuple(sheets.labels("Tilt [deg]: 44.5 N"))

    def test_degrees_and_hemispheres_are_not_orientation_units(self):
        for suffix, sign in (("°N", 1), (" degrees north", 1), ("degree South", -1), (" S", -1),
                             (" deg E", 1), (" decimal degrees east", 1), ("°W", -1), (" west", -1)):
            with self.subTest(suffix=suffix):
                token = Token("23.125" + suffix, "line:1")
                self.assertEqual(sheets.coordinate_degrees(token), sign * 23.125)
                with self.assertRaisesRegex(ValueError, "incompatible_units"):
                    sheets.degrees(token)
        for suffix in ("deg", "degree", "degrees", "decimal degrees", "°"):
            self.assertEqual(sheets.coordinate_degrees(Token("-119.8 " + suffix, "line:1")), -119.8)
        self.assertEqual(sheets.coordinate_degrees(Token("W 119.8°", "line:1")), -119.8)

    def test_corroboration_applies_to_missing_units_only(self):
        bare = Token("-47.03", "line:1")
        with self.assertRaisesRegex(ValueError, "missing_unit"):
            sheets.coordinate_degrees(bare)
        self.assertEqual(sheets.coordinate_degrees(bare, allow_unitless=True), -47.03)
        with self.assertRaisesRegex(ValueError, "missing_unit"):
            sheets.degrees(bare)
        for suffix in ("m", "km", "rad", "ft", "kW", "degC", "m north", "° N S"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "incompatible_units"):
                sheets.coordinate_degrees(Token("49 " + suffix, "line:1"), allow_unitless=True)
        for invalid in ("NaN", "Inf", "1e999", "-1 north", "+1 west", "90.01 S", "181", "181 deg E"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sheets.coordinate_degrees(Token(invalid, "line:1"), allow_unitless=True)

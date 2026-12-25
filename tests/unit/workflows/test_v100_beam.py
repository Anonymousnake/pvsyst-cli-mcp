"""Finite east-west faces, signed low-edge surveys and direct-beam evidence."""
from __future__ import annotations

import json
import math
import unittest
from fractions import Fraction
from types import SimpleNamespace

from pvsyst_auto.workflows._beam_constraints import beam_check
from pvsyst_auto.workflows._beam_geometry import Face, Station, project, uniform_strip
from pvsyst_auto.workflows._constraint_text import SourceText
from pvsyst_auto.workflows._design_facts_extract import _Source


class BeamGeometryTests(unittest.TestCase):
    face = Face(6, 3, 4, "north")
    start = Station(1, 0, 10)

    def test_signed_projection_clips_both_axes_and_rejects_backward_ray(self):
        receiver = Station(2, 5, 9)
        result = project(self.face, receiver, self.start, (1, 1, 1))
        self.assertEqual(result["status"], "blocked")
        self.assertAlmostEqual(result["ray_scale"], 23 / 7)
        self.assertAlmostEqual(result["east_shift_m"], -23 / 7)
        self.assertAlmostEqual(result["upslope_shift_m"], -20 / 7)
        self.assertAlmostEqual(result["screened_area_m2"], 19 * 15 / 49)
        self.assertAlmostEqual(result["screened_fraction"], 19 * 15 / (49 * 30))
        reverse = project(self.face, self.start, receiver, (1, 1, 1))
        self.assertLess(reverse["ray_scale"], 0)
        self.assertEqual(reverse["screened_area_m2"], 0)
        self.assertEqual(reverse["status"], "compliant")

    def test_east_sign_is_not_a_distance_or_an_infinite_row(self):
        station = Station(2, Fraction(7, 2), 10, 3)
        west = project(self.face, station, self.start, (-2, 1, 1))
        east = project(self.face, station, self.start, (2, 1, 1))
        self.assertEqual(west["east_shift_m"], 1)
        self.assertEqual(west["screened_area_m2"], 12.5)
        self.assertEqual(east["east_shift_m"], -7)
        self.assertEqual(east["screened_area_m2"], 0)
        self.assertFalse(east["edge_contact"])
        scaled = project(self.face, station, self.start, (-12, 6, 6))
        self.assertEqual(scaled["screened_area_m2"], west["screened_area_m2"])

    def test_contact_along_either_axis_and_just_inside(self):
        for pitch, east in ((7, 0), (Fraction(7, 2), 3), (7, Fraction(3, 2))):
            with self.subTest(pitch=pitch, east=east):
                at_edge = project(self.face, Station(2, pitch, 10), self.start, (east, 1, 1))
                self.assertTrue(at_edge["edge_contact"])
                self.assertEqual(at_edge["status"], "compliant")
                inside = Station(2, pitch - Fraction(1, 10**12), 10)
                shaded = project(self.face, inside, self.start, (east, 1, 1))
                self.assertGreater(shaded["screened_area_m2"], 0)
                self.assertEqual(shaded["status"], "blocked")

    def test_straight_grade_signed_step_and_no_double_counting(self):
        sight = (0, 1, 1)
        falling = uniform_strip(self.face, self.start, Station(6, 35, 5), sight)
        rising = uniform_strip(self.face, self.start, Station(6, 35, 15), sight)
        self.assertEqual(falling["receiver_row"], 2)
        self.assertEqual(falling["other_row"], 1)
        self.assertAlmostEqual(falling["screened_area_m2"], 30 / 7)
        self.assertEqual(falling["screened_rows_per_strip"], 5)
        self.assertAlmostEqual(falling["screened_area_per_strip_m2"], 150 / 7)
        self.assertEqual(rising["status"], "compliant")
        full = uniform_strip(self.face, self.start, Station(6, 35, -25), sight)
        self.assertEqual(full["screened_area_per_strip_m2"], 150)

    def test_mirror_to_south_changes_which_neighbor_screens(self):
        mirrored = Face(6, 3, 4, "south")
        result = uniform_strip(mirrored, self.start, Station(5, 20, 14), (1, -1, 1))
        self.assertEqual((result["receiver_row"], result["other_row"]), (1, 2))
        self.assertAlmostEqual(result["screened_area_m2"], 19 * 15 / 49)
        self.assertEqual(uniform_strip(mirrored, self.start, Station(5, 20, 14), (1, 1, 2))["status"],
                         "compliant")

    def test_degenerate_incidence_is_not_a_pass(self):
        for sight in ((0, 0, 0), (0, 1, -2), (0, -3, 4), (0, -3, 1)):
            with self.subTest(sight=sight), self.assertRaises(ValueError):
                project(self.face, Station(2, 5, 9), self.start, sight)
        with self.assertRaises(ValueError):
            project(self.face, Station(2, 0, 10), self.start, (0, 1, 1))


_BASIS = """Larch Farm | Plant schedule PLN-9 | Execution issue 7
Holding AR-9. All fields as a single delivery under delivery rider DR-8.
Mesa and Vale are two ground fields under review.
Three identical strips in every field. Each strip contains 5 rows running true east-west,
numbered from north to south. Row axes are level, without stagger.
Pitch is 600 cm horizontally due south between successive low edges.
Front faces face true north at 45 degrees from horizontal.
SET-6 lists the stations of the low front edge in every field, common to all 3 strips.
Elevation increases upward. The low edges follow a straight grade. Every row uses the AC-12 assembly.
Production arrangement, delivery rider, setting record and assembly card are binding.
Crews cannot substitute fields. A single plant acceptance certificate is needed.
Only the owner may reissue the arrangement with the setting record.
To amend the delivery terms, both signatories must replace the rider.
"""

_CARD = """Larch Farm | Holding AR-9
Assembly card AC-12 | Released set Z5 | Common to Vale and Mesa
Outer width 1 m; outer length 1900 mm.
Each row contains four columns. Each column has 2 modules in portrait on a single inclined plane.
Long sides run up the slope from low north edge to high south edge.
Gap between modules is 20 cm along the slope. Between columns the gap is 50 mm.
All columns are coplanar with nothing projecting past the front plane.
"""

_RIGHT = """Larch Farm | Holding AR-9
DR-8 | Direct beam rights | Signed 2025-03-21
Direct-beam access to the entire front face of each row is required.
The test is between rows within the same strip of every field.
Use an opaque rectangle bounded by outer frame edges including all joints. Any positive area shaded is a failure.
Edge contact alone is allowed. Use two witness directions. Rights are not pooled across strips.
Use signed ratios from the front face toward the source in true axes, as direction ratios.
These two sights cover the complete schedule.

North,Up,Direction,East
+1,1,Side,4
1,1,Front,−1
"""

_SURVEY = """Row,Field,Low_edge_elevation_m,Strips,Southing_m,Book,Plant,Holding,Date_signed
5,Mesa,46.4,C1-C3,24,SET-6,Larch Farm,AR-9,2025-04-07
1,Mesa,50,C1-C3,0,SET-6,Larch Farm,AR-9,2025-04-07
3,Mesa,48.2,C1-C3,12,SET-6,Larch Farm,AR-9,2025-04-07
1,Vale,50,V1-V3,0,SET-6,Larch Farm,AR-9,2025-04-07
5,Vale,53.6,V1-V3,24,SET-6,Larch Farm,AR-9,2025-04-07
"""


def _text(label, content):
    source = _Source({"id": label, "kind": "design", "revision": "4", "locator": "annex"},
                     "a" * 64, "csv" if label == "survey" else "txt")
    return SourceText(source, SimpleNamespace(text=content))


def _check(basis=_BASIS, right=_RIGHT, survey=_SURVEY, card=_CARD):
    return beam_check([_text("survey", survey), _text("basis", basis), _text("right", right), _text("card", card)])


class BeamReadingTests(unittest.TestCase):
    def test_scoped_result_station_evidence_and_original_signs(self):
        check = _check()
        self.assertEqual(check["status"], "blocked", check["message"])
        self.assertEqual(check["field"], "row_beam_clearance")
        calc = check["calculations"]
        self.assertEqual(calc["row_length_m"], 4.15)
        self.assertEqual(calc["slope_m"], 4)
        self.assertEqual(calc["directions"]["Front"], [-1, 1, 1])
        mesa = calc["fields"]["Mesa"]
        self.assertEqual(mesa["grade_per_m_south"], -0.15)
        self.assertEqual(mesa["elevation_step_m"], -0.9)
        self.assertEqual(mesa["directions"]["Side"]["status"], "compliant")
        self.assertEqual(mesa["directions"]["Front"]["screened_rows_in_field"], 12)
        self.assertEqual(calc["fields"]["Vale"]["status"], "compliant")
        evidence = {(item["source_id"], item["line"]): item for item in check["evidence"]}
        self.assertEqual(evidence["right", 12]["quote"], "1,1,Front,−1")
        self.assertEqual(evidence["survey", 4]["quote"], _SURVEY.splitlines()[3])
        self.assertEqual(evidence["basis", 3]["revision"], "4")
        self.assertEqual(evidence["basis", 3]["locator"], "annex")
        self.assertEqual(evidence["basis", 3]["sha256"], "a" * 64)
        json.dumps(check, allow_nan=False)

    def test_end_relief_or_flat_stations_can_clear_the_schedule(self):
        shorter = _check(card=_CARD.replace("four columns", "two columns"))
        self.assertEqual(shorter["status"], "compliant", shorter["message"])
        flat = _check(survey=_SURVEY.replace("46.4", "50").replace("48.2", "50"))
        self.assertEqual(flat["status"], "compliant", flat["message"])
        self.assertEqual(flat["calculations"]["distinct_screened_rows"], 0)
        self.assertNotIn("Stop", flat["action"])

    def test_module_height_and_signed_witness_ratios_recompute_coverage(self):
        shallow = _check(card=_CARD.replace("1900 mm", "1400 mm"))
        self.assertEqual(shallow["status"], "compliant", shallow["message"])
        self.assertAlmostEqual(shallow["calculations"]["rise_m"], 3 / math.sqrt(2))
        taller = _check(card=_CARD.replace("1900 mm", "2400 mm"))
        self.assertEqual(taller["status"], "blocked", taller["message"])
        calc = taller["calculations"]
        self.assertAlmostEqual(calc["rise_m"], 5 / math.sqrt(2))
        self.assertEqual(calc["distinct_screened_rows"], 24)
        expected = 12 * (0.7 * (5 - 5.1 / math.sqrt(2)) + 1.6 * (5 - 6.9 / math.sqrt(2)))
        self.assertAlmostEqual(calc["direction_totals"]["Front"]["screened_area_m2"], expected)
        higher = _check(right=_RIGHT.replace("1,1,Front", "1,2,Front"))
        self.assertEqual(higher["status"], "compliant", higher["message"])
        grazing = _check(right=_RIGHT.replace("1,1,Front", "-1,1,Front"))
        self.assertEqual(grazing["status"], "unverified")
        self.assertIn("Front", grazing["message"])
        self.assertNotIn("fields", grazing["calculations"])

    def test_only_unqualified_rights_and_uniform_rows_support_a_verdict(self):
        cases = [
            ("right", _RIGHT, "bounded by outer frame edges", "within the cells only"),
            ("right", _RIGHT, "including all joints", "not including all joints"),
            ("right", _RIGHT, "is a failure", "is not a failure"),
            ("right", _RIGHT, "complete schedule", "first part of the schedule"),
            ("right", _RIGHT, "as direction ratios", "not direction ratios"),
            ("right", _RIGHT, "Signed 2025-03-21", "Signed\nOther release | Signed 2025-03-21"),
            ("basis", _BASIS, "are level", "are level except over a gully"),
            ("basis", _BASIS, "a straight grade", "a straight grade with a bench step"),
            ("card", _CARD, "50 mm.", "50 mm in the north-south direction."),
            ("card", _CARD, "nothing projecting past", "a lip projecting past"),
        ]
        for key, original, old, new in cases:
            with self.subTest(change=new):
                self.assertIn(old, original)
                check = _check(**{key: original.replace(old, new)})
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertNotIn("distinct_screened_rows", check["calculations"])

    def test_contradictory_addenda_are_cited_and_block_a_clear_verdict(self):
        flat = _SURVEY.replace("46.4", "50").replace("48.2", "50")
        self.assertEqual(_check(survey=flat)["status"], "compliant")
        for key, original, extra in (
            ("right", _RIGHT, "The ratios point away from the source."),
            ("right", _RIGHT, "Additional sights are pending."),
            ("card", _CARD, "The columns are not coplanar."),
            ("card", _CARD, "A lip projects above the front plane."),
            ("basis", _BASIS, "Pitch is 640 cm."),
            ("basis", _BASIS, "One field has a variable grade."),
        ):
            with self.subTest(addendum=extra):
                check = _check(survey=flat, **{key: original + "\n" + extra})
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertIn(extra, [item["quote"] for item in check["evidence"]])

    def test_unsupported_or_inconsistent_records_fail_closed(self):
        cases = [
            {"survey": _SURVEY.replace("C1-C3,24", "C1-C3,23")},
            {"survey": _SURVEY.replace("48.2", "48.3")},
            {"survey": _SURVEY.replace("C1-C3", "C1-C4")},
            {"survey": _SURVEY.rsplit("5,Vale", 1)[0]},
            {"right": _RIGHT.replace("Front", "Side")},
            {"right": _RIGHT.replace("+1,1", "+1,-1")},
            {"right": _RIGHT.replace("two witness", "three witness")},
            {"right": _RIGHT.replace("is allowed", "is forbidden")},
            {"basis": _BASIS.replace("without stagger", "staggered")},
            {"basis": _BASIS.replace("straight grade", "variable grade")},
            {"card": _CARD + "Outer width 1100 mm."},
        ]
        for index, change in enumerate(cases):
            with self.subTest(index=index):
                check = _check(**change)
                self.assertEqual(check["status"], "unverified")
                self.assertTrue(check["calculations"]["unverified"])
                self.assertNotIn("fields", check["calculations"])

    def test_unrelated_geometry_does_not_trigger_a_beam_right(self):
        content = "Winter irradiance estimate. Direct beam measured at noon."
        self.assertIsNone(beam_check([_text("memo", content), _text("card", _CARD)]))

    def test_authority_and_stop_are_bound_to_the_cited_release(self):
        check = _check()
        self.assertEqual(check["status"], "blocked", check["message"])
        release = check["calculations"]["authority"]
        self.assertEqual(release["rider"], "DR-8")
        self.assertEqual(release["station_book"], "SET-6")
        self.assertEqual(release["executed_on"], "2025-03-21")
        self.assertEqual(release["station_signed_dates"], ["2025-04-07"])
        self.assertTrue(release["owner_reissue_with_setting_record"])
        self.assertTrue(release["both_signatories_replace_rider"])
        self.assertIn("Stop plant acceptance", check["action"])
        self.assertIn("both signatories", check["action"])
        self.assertIn("owner reissue", check["action"])
        cited = {item["quote"] for item in check["evidence"]}
        self.assertIn(_RIGHT.splitlines()[1], cited)
        self.assertIn(_BASIS.splitlines()[-1], cited)
        self.assertIn(_CARD.splitlines()[1], cited)

    def test_two_sights_share_rows_but_do_not_pool_areas(self):
        check = _check(right=_RIGHT.replace("Side,4", "Side,1"))
        calc = check["calculations"]
        self.assertEqual(check["status"], "blocked", check["message"])
        self.assertEqual(calc["production_rows"], 30)
        self.assertEqual(calc["distinct_screened_rows"], 12)
        mesa = calc["fields"]["Mesa"]
        self.assertEqual(mesa["screened_row_range"], [2, 5])
        self.assertEqual(mesa["distinct_screened_rows_per_strip"], 4)
        self.assertEqual(mesa["distinct_screened_rows"], 12)
        expected = 0.7 * (4 - 5.1 / math.sqrt(2))
        for label, shift in (("Side", -3.45), ("Front", 3.45)):
            detail = mesa["directions"][label]
            self.assertAlmostEqual(detail["east_shift_m"], shift)
            self.assertAlmostEqual(detail["screened_area_m2"], expected)
            self.assertAlmostEqual(detail["screened_area_per_strip_m2"], expected * 4)
            self.assertEqual(calc["direction_totals"][label]["screened_rows"], 12)
            self.assertAlmostEqual(calc["direction_totals"][label]["screened_area_m2"], expected * 12)

    def test_reversed_grade_and_reversed_front_change_the_affected_scope(self):
        reversed_survey = _SURVEY.replace("46.4", "53.6").replace("48.2", "51.8").replace("Vale,53.6", "Vale,46.4")
        grade = _check(survey=reversed_survey)
        self.assertEqual(grade["status"], "blocked", grade["message"])
        self.assertEqual(grade["calculations"]["fields"]["Mesa"]["status"], "compliant")
        self.assertEqual(grade["calculations"]["fields"]["Vale"]["screened_row_range"], [2, 5])
        mirror = _check(basis=_BASIS.replace("true north at", "true south at"),
                        card=_CARD.replace("low north", "low south").replace("high south", "high north"),
                        right=_RIGHT.replace("+1,1,Side", "-1,1,Side").replace("1,1,Front", "-1,1,Front"))
        self.assertEqual(mirror["status"], "blocked", mirror["message"])
        self.assertEqual(mirror["calculations"]["fields"]["Vale"]["screened_row_range"], [1, 4])
        self.assertEqual(mirror["calculations"]["fields"]["Mesa"]["status"], "compliant")

    def test_multiple_fields_are_distinct_even_with_matching_row_numbers(self):
        check = _check(survey=_SURVEY.replace("53.6", "46.4"), right=_RIGHT.replace("Side,4", "Side,1"))
        self.assertEqual(check["status"], "blocked", check["message"])
        calc = check["calculations"]
        self.assertEqual(calc["distinct_screened_rows"], 24)
        for direction in calc["direction_totals"].values():
            self.assertEqual(direction["screened_rows"], 24)
            self.assertAlmostEqual(direction["screened_area_m2"], 24 * 0.7 * (4 - 5.1 / math.sqrt(2)))

    def test_reverse_numbering_and_signed_southing(self):
        basis = _BASIS.replace("north to south", "south to north").replace("due south", "due north")
        reversed_stations = _SURVEY.replace(",24,", ",-24,").replace(",12,", ",-12,")
        check = _check(basis=basis, survey=reversed_stations)
        self.assertEqual(check["status"], "blocked", check["message"])
        calc = check["calculations"]
        self.assertEqual(calc["south_step_m"], -6)
        self.assertEqual(calc["fields"]["Vale"]["screened_row_range"], [1, 4])
        self.assertEqual(calc["fields"]["Vale"]["grade_per_m_south"], -0.15)
        self.assertEqual(_check(basis=basis)["status"], "unverified")

    def test_a_stray_clause_cannot_fill_in_for_the_controlling_document(self):
        lines = _BASIS.splitlines()
        inputs = [_text("basis", "\n".join(lines[:-1])), _text("card", _CARD), _text("right", _RIGHT),
                  _text("memo", lines[-1]), _text("survey", _SURVEY)]
        check = beam_check(inputs)
        self.assertEqual(check["status"], "unverified")
        self.assertNotIn("memo", {item["source_id"] for item in check["evidence"]})
        self.assertIn("both signatories", check["message"])
        duplicate = beam_check([*inputs[1:], _text("current", _BASIS), _text("other", _BASIS)])
        self.assertEqual(duplicate["status"], "unverified")
        self.assertIn("controlling plant schedule", duplicate["message"])

    def test_missing_documents_or_wrong_cross_references_are_not_authority(self):
        cases = [
            {"basis": ""}, {"right": ""}, {"card": ""}, {"survey": ""},
            {"basis": _BASIS.replace("AC-12", "AC-19")},
            {"basis": _BASIS.replace("both signatories", "the crew")},
            {"basis": _BASIS.replace("setting record and assembly card", "setting record")},
            {"basis": _BASIS + "Field substitutions are delegated to crews."},
            {"basis": _BASIS.replace("all 3 strips", "all 4 strips")},
            {"basis": _BASIS.replace("Vale", "Pine")},
            {"card": _CARD.replace("AR-9", "AR-7")},
            {"card": _CARD.replace("Vale", "Meadow")},
            {"card": _CARD.replace("Released", "Superseded")},
            {"right": _RIGHT.replace("DR-8", "DR-9")},
            {"right": _RIGHT.replace("DR-8", "DR-8.1")},
            {"right": _RIGHT.replace("Signed", "Unsigned")},
            {"right": _RIGHT.replace("2025-03-21", "2025-13-21")},
            {"right": _RIGHT.replace("not pooled", "pooled")},
            {"right": _RIGHT.replace("Larch Farm", "Willow Orchards")},
            {"survey": _SURVEY.replace("SET-6", "SET-8", 1)},
            {"survey": _SURVEY.replace("Date_signed", "Expected_date")},
            {"survey": _SURVEY.replace("C1-C3", "unspecified")},
            {"survey": _SURVEY.replace("2025-04-07", "2025-02-30", 1)},
            {"survey": _SURVEY.replace("AR-9", "AR-1", 1)},
            {"survey": _SURVEY.replace("Larch Farm", "South Farm", 1)},
        ]
        for index, change in enumerate(cases):
            with self.subTest(index=index):
                check = _check(**change)
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertNotIn("direction_totals", check["calculations"])
                self.assertIn("Hold acceptance", check["action"])

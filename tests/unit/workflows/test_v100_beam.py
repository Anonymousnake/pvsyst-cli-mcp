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

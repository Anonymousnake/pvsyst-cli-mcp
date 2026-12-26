"""Synthetic source checks, independent of any project files."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.workflows._source_constraints import assess_constraints
from pvsyst_auto.workflows.design_facts import _collect


OWNER = """The approved layout uses one module per position. All positions are fixed.
The plant has a single inverter. Facilities controls cut changes before cutting.
Each MPPT must serve a single account. A purchase order cannot amend these limits.
Strings may cross bays within the same account.
"""
LAYOUT = """bay,positions_per_run,account,physical_runs
top,10,Archive,4
bottom,15,Archive,2
yard,11,Dispatch,3
"""
ORDER = """Cable reservation
The reels are uncut.
Account    Strings    Modules per string
Archive       7            10
Dispatch      3            11

The reservation covers up to 10 pairs in any mix of integer string lengths from 9 to 13 modules.
A replacement schedule needs a Facilities signature on the cut ticket, with no change to the quoted sum.
"""
LIMITS = """All modules have the same electrical ratings.
At a cell temperature of 25 deg C the module delivers 400 Wp.
Voc 50 V, Vmp 40 V, Imp 10 A and Isc 11 A.
Voltage coefficients: -0.4% per deg C for Voc and -0.5% per deg C for Vmp.
The module has a 900 V system rating.
Permitted array nameplate 45 kWp in total and 10 kWp on any one MPPT.
There are five independent MPPTs. Each has two sockets in parallel.
Each socket accepts one series string or a blank.
Strings on a common MPPT must have equal numbers of modules in series.
Independent MPPTs may have different string lengths.
Absolute open-circuit ceiling at the inverter: 680 V.
Tracking range: 150 to 650 V. Rated-duty band: 340 to 560 V.
Continuous input per socket / per MPPT: 12 A / 23 A.
Short-circuit withstand per socket / per MPPT: 14 A / 28 A.
Cell endpoints are 0 deg C and 50 deg C.
Open circuit includes a positive production allowance of 2 percent applied to the temperature-adjusted Voc.
The low Vmp case includes a drop of 2 percent of the hot string Vmp; the high Vmp case takes no drop.
There is no production allowance on Vmp.
Design currents are 1.1 times Imp for continuous duty and 1.25 times Isc for withstand.
"""


def _assess(*, source_groups=None, **texts):
    report = {"sources": [], "issues": [], "warnings": [], "questions": []}
    blocks = []
    with tempfile.TemporaryDirectory() as directory:
        entries = []
        for key, text in texts.items():
            entry = {"id": key, "kind": "design", "revision": "rev2"}
            if source_groups and key in source_groups:
                entry["group"] = source_groups[key]
            if key.endswith("_csv"):
                entry["path"] = f"{key}.csv"
                (Path(directory) / entry["path"]).write_bytes(text.encode())
            else:
                entry["text"] = text
            entries.append(entry)
        _collect(Path(directory), {"sources": entries}, report, document_blocks=blocks)
        if report["issues"]:
            raise AssertionError(report["issues"])
        checks = assess_constraints(blocks)
        json.dumps(checks, allow_nan=False)
        return checks


class AccountConstraintsTest(unittest.TestCase):
    def check_order(self, **overrides):
        inputs = dict(supply=ORDER, lots_csv=LAYOUT, limits=LIMITS, mandate=OWNER)
        inputs.update(overrides)
        check, = _assess(**inputs)
        self.assertEqual(check["field"], "account_mppt_allocation")
        for item in check["evidence"]:
            original = inputs[item["source_id"]]
            self.assertEqual(item["revision"], "rev2")
            self.assertEqual(item["sha256"], hashlib.sha256(original.encode()).hexdigest())
            self.assertEqual(item["quote"], original.splitlines()[item["line"] - 1])
        return check

    def test_full_socket_count_still_fails_owner_isolation(self):
        check = self.check_order()
        self.assertEqual(check["status"], "blocked")
        calc = check["calculations"]
        self.assertEqual(calc["modules_by_account"], {"Archive": 70, "Dispatch": 33})
        self.assertEqual(calc["available_mppts"], 5)
        self.assertEqual(calc["required_mppts"], 6)
        self.assertEqual(calc["mppts_by_account"], {"Archive": 4, "Dispatch": 2})
        self.assertEqual(calc["electrical"]["modules_per_string"], [10, 12])
        self.assertAlmostEqual(calc["electrical"]["cold_voc_v"], 56.1)
        self.assertAlmostEqual(calc["electrical"]["hot_vmp_v"], 34.3)
        self.assertIn("Facilities", check["action"])
        self.assertIn("replace", check["action"].lower())
        self.assertEqual({item["source_id"] for item in check["evidence"]},
                         {"mandate", "supply", "limits", "lots_csv"})
        quote = " ".join(item["quote"] for item in check["evidence"])
        self.assertIn("cannot amend", quote)
        self.assertIn("Dispatch      3", quote)
        proposal = calc["replacement"]
        self.assertEqual(proposal["required_mppts"], 5)
        self.assertEqual(proposal["total_strings"], 9)
        self.assertEqual(len({row["mppt"] for row in proposal["loading"]}), 5)
        for account, modules in calc["modules_by_account"].items():
            rows = [row for row in proposal["loading"] if row["account"] == account]
            self.assertEqual(sum(row["strings"] * row["modules_per_string"] for row in rows), modules)
            for row in rows:
                self.assertIn(row["strings"], (1, 2))
                self.assertIn(row["modules_per_string"], (10, 11, 12))

    def test_equal_length_applies_within_each_account_not_to_whole_plant(self):
        good = ORDER.replace("7            10", "4            12\nArchive       2            11")
        check = self.check_order(supply=good)
        self.assertEqual(check["status"], "compliant")
        self.assertNotIn("replacement", check["calculations"])
        mixed = ORDER.replace("7            10", "5            12\nArchive       1            10")
        check = self.check_order(supply=mixed)
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["calculations"]["required_mppts"], 6)


    def test_missing_evidence_never_passes_or_hides_known_shortfall(self):
        for missing in ("0 deg C and 50 deg C", "1.1 times Imp", "900 V system rating"):
            check = self.check_order(limits=LIMITS.replace(missing, "not stated"))
            self.assertEqual(check["status"], "blocked")
            self.assertNotIn("replacement", check["calculations"])
        partial = self.check_order(limits=LIMITS.replace("five independent", "six independent")
                                   .replace("900 V system rating", "unknown"))
        self.assertEqual(partial["status"], "unverified")
        bad_layout = self.check_order(lots_csv=LAYOUT.replace("top,10", "top,"))
        self.assertEqual(bad_layout["status"], "blocked")
        self.assertNotIn("replacement", bad_layout["calculations"])

    def test_preserve_conflicts_and_never_infer_permission_from_aggregate(self):
        conflict = self.check_order(other="There are six independent MPPTs.")
        self.assertNotEqual(conflict["status"], "compliant")
        self.assertIn("other", {item["source_id"] for item in conflict["evidence"]})
        self.assertNotIn("replacement", conflict["calculations"])
        self.assertEqual(_assess(ordinary="An account was billed for 3 MPPT inputs."), [])
        self.assertEqual(_assess(), [])
SECTION = """Field issue PX-4
The rows stand on a common level datum. The section is common to both fields.
Horizontal depth: 1500 mm. Vertical rise: 0.90 m.
Facing is the row normal from high side to low side.
Repeat is the horizontal low-edge to low-edge spacing normal to the rows.
Repeat allowance: 5 cm short or 80 mm long.

Field     Facing vector (east, north)    Repeat setting
Orchard             (0, 3)                  305 cm
Pier                (4, 3)                  3050 mm
"""
LIGHT = """Light-access covenant AC-5, direction register D-3
For each registered direction the sight line from the low edge toward the source
must pass at least 10 cm vertically above the high edge of the adjacent row.
Every permitted installed interval in each field must comply.
East, north and up are exact direction ratios toward the source.
Both directions are in force.
"""
RAYS = """up,east,position,north,register
1,2,Slant,1,D-3
2,0,Axial,3,D-3
"""
RELEASE = """The live instruction is field issue PX-4. The repeat spacing is a delegated release item.
The executed light-access covenant AC-5 is binding. Field instructions cannot vary the covenant.
The signed variation schedule Q-2 is the complete commercial authority for changing the repeat
setting without another board sitting. Both packages have sufficient room and stock for the full range.
The mandate is the lowest total extra spend across the station as a whole.
"""
PRICES = """Q-2 / executed rate page
Currency EUR, excluding VAT. Base nominal repeat: 3.05 m.
Available repeat settings are 305 cm through 4.05 m inclusive in steps of 250 mm.
There is one setting per field.
Item A   Pier       EUR 100 per 25 cm above base, whole field
Item B   Orchard    EUR 70 per 0.25 m above base, whole field
Item C   Second setup, EUR 250 lump sum
The extension rates are additive and apply to each step on each field.
Item C is charged once if the two settings differ.
For one common setting the tooling is included in the base sum.
"""

class SpacingConstraintsTest(unittest.TestCase):
    def inspect(self, **overrides):
        inputs = dict(rays_csv=RAYS, sheet=SECTION, owner=RELEASE, prices=PRICES, light=LIGHT)
        inputs.update(overrides)
        check, = _assess(**inputs)
        self.assertEqual(check["field"], "row_spacing_clearance")
        for item in check["evidence"]:
            source = inputs[item["source_id"]]
            self.assertEqual(item["sha256"], hashlib.sha256(source.encode()).hexdigest())
            self.assertEqual(item["quote"], source.splitlines()[item["line"] - 1])
            self.assertEqual(item["revision"], "rev2")
        return check

    def test_different_governing_rays_and_economic_not_physical_uniformity(self):
        check = self.inspect()
        self.assertEqual(check["status"], "blocked")
        self.assertIn("Withdraw", check["action"])
        self.assertIn("Pier", check["message"])
        self.assertEqual({row["source_id"] for row in check["evidence"]},
                         {"rays_csv", "sheet", "owner", "prices", "light"})
        quotes = " ".join(row["quote"] for row in check["evidence"])
        for term in ("cannot vary", "charged once", "lowest total", "live instruction", "5 cm short"):
            self.assertIn(term, quotes)
        calc = check["calculations"]
        self.assertEqual(calc["short_tolerance_m"], 0.05)
        self.assertEqual(calc["required_clearance_m"], 0.1)
        first, second = calc["fields"]["Orchard"], calc["fields"]["Pier"]
        self.assertEqual(first["current"]["governing_position"], "Axial")
        self.assertEqual(first["current"]["margin_mm"], 0)
        self.assertEqual(second["current"]["governing_position"], "Slant")
        self.assertAlmostEqual(second["current"]["shortfall_mm"], 700 / 2.2)
        self.assertAlmostEqual(second["minimum_nominal_m"], 3.75)
        self.assertEqual(second["minimum_setting_m"], 3.8)
        self.assertEqual(first["minimum_setting_m"], 3.05)
        self.assertEqual(len(calc["alternatives"]), 10)
        self.assertEqual(calc["least_cost"]["settings_m"], {"Pier": 3.8, "Orchard": 3.8})
        self.assertEqual(calc["least_cost"]["total_cost"], 510)
        self.assertEqual(calc["least_cost"]["setup_cost"], 0)
        self.assertEqual(calc["currency"], "EUR")
        self.assertEqual(calc["tax_basis"], "excluding VAT")
        self.assertEqual(calc["extension_rates"]["Pier"], {"increment_m": 0.25, "cost": 100})
        self.assertEqual(calc["savings_vs_field_minima"], 40)
        self.assertTrue(calc["authority"]["authorized"])
        self.assertIn("EUR", check["action"])


    def test_nominal_passes_but_installed_interval_fails_before_rounding(self):
        sheet = SECTION.replace("3050 mm", "3730 mm")
        current = self.inspect(sheet=sheet)["calculations"]["fields"]["Pier"]["current"]
        self.assertGreater(current["nominal_margin_mm"], 0)
        self.assertLess(current["margin_mm"], 0)
        self.assertEqual(current["shortest_m"], 3.68)
        edge = SECTION.replace("3050 mm", "3750 mm")
        self.assertEqual(self.inspect(sheet=edge)["calculations"]["clearance_status"], "compliant")
        under = edge.replace("3750 mm", "3749.999999999 mm")
        self.assertEqual(self.inspect(sheet=under)["calculations"]["clearance_status"], "blocked")

    def test_missing_or_conflicting_optical_basis_never_approves(self):
        for changes in (dict(sheet=SECTION.replace("5 cm short", "unknown short")),
                        dict(sheet=SECTION.replace("(4, 3)", "(0, 0)")),
                        dict(rays_csv=RAYS.replace("1,2,Slant", ",2,Slant")),
                        dict(rays_csv=RAYS.split("2,0,Axial")[0]),
                        dict(rays_csv=RAYS.replace("D-3", "D-8")),
                        dict(light=LIGHT.replace("10 cm", "10 feet")),
                        dict(extra="Repeat allowance: 12 cm short.")):
            with self.subTest(changes=changes):
                check = self.inspect(**changes)
                self.assertNotEqual(check["status"], "compliant")
                self.assertNotIn("least_cost", check["calculations"])
                self.assertTrue(check["calculations"]["unverified"])

    def test_breach_survives_missing_rates_or_authority(self):
        for changes in (dict(owner=""), dict(prices=""), dict(prices=PRICES.replace("Q-2", "V-7")),
                        dict(prices=PRICES.replace("EUR 100", "USD 100")),
                        dict(prices=PRICES.replace("charged once", "charged per row")),
                        dict(owner=RELEASE.replace("cannot vary", "may vary")),
                        dict(owner=RELEASE.replace("without another", "subject to another"))):
            with self.subTest(changes=changes):
                check = self.inspect(**changes)
                self.assertEqual(check["status"], "blocked")
                self.assertEqual(check["calculations"]["clearance_status"], "blocked")
                self.assertNotIn("least_cost", check["calculations"])
                self.assertTrue(check["calculations"]["unverified"])

    def test_released_optimum_and_no_solution_within_authority(self):
        optimal = SECTION.replace("3050 mm", "3800 mm").replace("305 cm", "380 cm")
        self.assertEqual(self.inspect(sheet=optimal)["status"], "compliant")
        none = self.inspect(prices=PRICES.replace("4.05 m", "3.55 m"))
        self.assertEqual(none["status"], "blocked")
        self.assertEqual(none["calculations"]["alternatives"], [])
        self.assertNotIn("least_cost", none["calculations"])
        self.assertEqual(_assess(notes="Ground field clearance: 0.5 m. Repeat setting: 7 m.", rays_csv=RAYS), [])

    def test_signed_scale_invariance_and_nonforward_rays(self):
        scaled = SECTION.replace("(4, 3)", "(-8, 6)").replace("5 cm short or 80 mm long", "±50 mm")
        rays = RAYS.replace("1,2,Slant,1", "6,-12,Slant,6")
        check = self.inspect(sheet=scaled, rays_csv=rays)
        calc = check["calculations"]
        self.assertAlmostEqual(calc["fields"]["Pier"]["current"]["shortfall_mm"], 700 / 2.2)
        self.assertEqual(calc["least_cost"]["total_cost"], 510)
        unsupported = self.inspect(sheet=scaled)["calculations"]
        self.assertEqual(unsupported["clearance_status"], "unverified")
        self.assertEqual(unsupported["fields"]["Pier"]["current"]["status"], "unverified")
        self.assertNotIn("least_cost", unsupported)
        self.assertTrue(unsupported["authority"]["authorized"])




    def test_scope_and_withdrawal_cannot_be_ignored_by_the_price_solver(self):
        for changes in (dict(sheet=SECTION.replace("PX-4", "PX-4, superseded")),
                        dict(owner=RELEASE + "Execution geometry in field issue PX-4 for only one package."),
                        dict(light=LIGHT.replace("covenant AC-5", "covenant AC-5 (withdrawn)")),
                        dict(light=LIGHT.replace("direction register D-3", "direction register D-9")),
                        dict(sheet=SECTION.replace("Field issue PX-4", "Unreferenced layout"))):
            with self.subTest(changes=changes):
                check = self.inspect(**changes)
                self.assertNotEqual(check["status"], "compliant")
                self.assertNotIn("least_cost", check["calculations"])
                self.assertTrue(check["calculations"]["unverified"])

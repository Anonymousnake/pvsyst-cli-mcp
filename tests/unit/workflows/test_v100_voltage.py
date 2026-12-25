"""Synthetic tests for direct-connected, temperature-limited DC circuits."""
from __future__ import annotations

import hashlib
import json
import unittest
from fractions import Fraction
from itertools import permutations
from types import SimpleNamespace

from pvsyst_auto.workflows._constraint_text import SourceText
from pvsyst_auto.workflows._design_facts_extract import _Source
from pvsyst_auto.workflows._voltage_constraints import voltage_check
from pvsyst_auto.workflows._voltage_window import adjusted_voltage, quantity, voltage_window


MODULES = """Module release Q-42
Site ID: Hall-8
Approved for all bays. One electrical specification covers the single lot.
Reference cell temperature: 20 °C
Reference irradiance: 950 W/m²
Voc: 40 V
Vmp: 30 V
Maximum DC system voltage: 720 V
Coefficients and currents apply at the reference irradiance.
Voc temperature coefficient: −0.5 %/K
Vmp temperature coefficient: -0.25 %/°C
Both coefficients are linear and relative to their reference voltages,
valid from -10 °C to 65 °C cell temperature.
Imp at 60 °C cell temperature: 8 A
Design maximum operating current: 9 A
Design maximum short-circuit current: 10 A
The hot operating point uses hot Imp. Ratings include module tails.
No other corrections apply.
"""
DRIVES = """Workshop | Hall-8 | Converter manual B-103
The equipment provides four independent MPPTs per cabinet.
DC ratings apply to all builds, per MPPT at converter terminals.
Absolute maximum DC voltage: 540 V DC
DC cable working voltage: 675 V
Maximum operating current per MPPT: 11 A
Maximum short-circuit current per MPPT: 12 A
Tracking range: 75-490 V
Pickup voltage: 95 V

AC line voltage | Sustained-duty MPPT range | Build code
480 VAC | 300 to 350 V | Delta
460 VAC | 322–349 V DC | Echo
"""
HANDOVER = """Installation order W-305
Signed by the electrical supervisor.
Site ID: Hall-8
Handover bays: West and East. Two bays share one handover. Each bay has three occupied rows.
Converters, matched builds and cable pairs retain their registered positions.
Install the single lot per release Q-42.
Use 1 series string per row. Specify an integer length from 9 to 15 modules per row.
Rows may vary in length. Each string takes an individual pair and dedicated tracker.
Wiring is direct with no parallel strings.
Use the cold open-circuit condition at minus 5 °C cell temperature.
Use the hot operating condition at plus 60 °C cell temperature.
Both states use reference irradiance. The cold condition must obey all DC withstand limits.
Hot duty is specified at hot Imp. Cabinet terminals must remain within the
sustained-duty MPPT range including part-load. Limits are inclusive.
Those states define the complete electrical basis.
R-88 is the signed asset register. Each circuit range covers pairs of the same specification.
Hot loop resistance denotes round-trip resistance with joints from tails to cabinet terminals.
Changes to assets or duty basis require a signed revision.
"""
REGISTER = """Entry,Cabinet,Build_code,AC_line_V,Circuits,Hot_loop_mOhm,Bay,Register,Site_ID,Signed_date
001,WestBus,Echo,460,W1-W3,250,West,R-88,Hall-8,2025-02-03
002,EastBus,Echo,460,E1-E3,375,East,R-88,Hall-8,2025-02-03
"""


def _texts(**sources):
    result = []
    for name, raw in sources.items():
        entry = {"id": name, "revision": "B", "kind": "design", "locator": "sheet 3"}
        source = _Source(entry, hashlib.sha256(raw.encode()).hexdigest(), "csv" if name == "ledger" else "txt")
        result.append(SourceText(source, SimpleNamespace(text=raw)))
    return result


class WindowTests(unittest.TestCase):
    def test_temperature_and_unit_conversions(self):
        slope = quantity("−0.4 percent per K", "per_K")
        self.assertEqual(slope, Fraction(-1, 250))
        self.assertEqual(slope, quantity("-0.40%/deg C", "per_K"))
        self.assertEqual(adjusted_voltage(50, slope, -15, 15), 56)
        self.assertEqual(quantity("1,250 mΩ", "ohm"), Fraction(5, 4))
        self.assertEqual(quantity("1.25 Ohm", "ohm"), Fraction(5, 4))
        self.assertEqual(quantity("minus 12.5 deg C", "C"), Fraction(-25, 2))
        self.assertEqual(quantity("1,100 V DC", "V"), 1100)

    def test_reject_wrong_missing_and_ambiguous_units(self):
        for unit, values in {
            "V": ["9", "9 V AC", "450 kV", "1,20 V", "100 V ±5%"],
            "A": ["10 Ah", "12 mA", "2 a"],
            "C": ["-7", "42 K", "plus -8 °C", "91 °F"],
            "per_K": ["0.03", "-0.2 mV/K", "0.4%", "-0.11 %/F"],
            "ohm": ["50 MOhm", "10 MΩ", "3.5 m", "5 mOhm/m"],
        }.items():
            for raw in values:
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    quantity(raw, unit)

    def test_exact_endpoints_even_below_float_resolution(self):
        for delta in (0, Fraction(1, 10**20), -Fraction(1, 10**20)):
            result = voltage_window(physical=(2, 22), cold_voc=50, hot_vmp=30, withstand={"bus": 500},
                                    band=(299, 299), hot_current=4, loop_ohm=Fraction(1, 4) + delta)
            self.assertEqual(result["modules_per_string"], [] if delta else [10, 10])

    def test_closed_form_matches_direct_integer_search(self):
        for first, last in ((3, 12), (7, 7), (10, 17)):
            for lower, upper in ((200, 245), (100, 420), (350, 370), (90, 91)):
                for loop in (0, Fraction(4, 5), Fraction(7, 6)):
                    with self.subTest(physical=(first, last), band=(lower, upper), loop=loop):
                        possible = [length for length in range(first, last + 1) if length * 39 <= 429
                                    and lower <= length * 29 - 6 * loop <= upper]
                        result = voltage_window(physical=(first, last), cold_voc=39, hot_vmp=29,
                                                withstand={"wire": 429, "module": 600}, band=(lower, upper),
                                                hot_current=6, loop_ohm=loop)
                        expected = [possible[0], possible[-1]] if possible else []
                        self.assertEqual(result["modules_per_string"], expected)
                        self.assertEqual(result["governing_limits"], ["wire"])


class RegisterTests(unittest.TestCase):
    def check(self, **changes):
        sources = dict(lot=MODULES, drives=DRIVES, terms=HANDOVER, ledger=REGISTER)
        sources.update(changes)
        check = voltage_check(_texts(**sources))
        self.assertEqual(check["field"], "string_voltage_window")
        json.dumps(check, allow_nan=False)
        for item in check["evidence"]:
            raw = sources[item["source_id"]]
            self.assertEqual(item["quote"], raw.splitlines()[item["line"] - 1])
            self.assertEqual(item["sha256"], hashlib.sha256(raw.encode()).hexdigest())
            self.assertEqual((item["revision"], item["locator"]), ("B", "sheet 3"))
        return check

    def test_distinct_loops_and_fitted_build_only(self):
        check = self.check()
        self.assertEqual(check["status"], "blocked")
        calc = check["calculations"]
        self.assertEqual(calc["circuit_count"], 6)
        self.assertEqual((calc["cold_voc_v"], calc["hot_vmp_v"]), (45, 27))
        west, east = calc["groups"]
        self.assertEqual(west["modules_per_string"], [12, 12])
        self.assertEqual(west["hot_drop_v"], 2)
        self.assertEqual(west["boundaries"][0]["hot_lower_margin_v"], 0)
        self.assertEqual(east["hot_drop_v"], 3)
        self.assertEqual(east["hot_band_v"], [322, 349])
        self.assertEqual(east["governing_limits"], ["converter"])
        self.assertEqual(east["cold_max_modules"], 12)
        self.assertEqual(east["hot_min_modules"], 13)
        self.assertEqual(east["modules_per_string"], [])
        self.assertEqual(east["hot_shortfall_v"], 1)
        self.assertEqual(east["cold_excess_v"], 45)
        self.assertEqual([point["hot_terminal_v"] for point in east["boundaries"]], [321, 348])
        self.assertEqual({item["source_id"] for item in check["evidence"]}, {"lot", "drives", "terms", "ledger"})
        self.assertIn("EastBus", check["message"])
        self.assertIn("1 V below", check["message"])
        self.assertIn("45 V over", check["message"])
        self.assertIn("signed", check["action"])

    def test_joined_scope_temperature_and_loss_conventions(self):
        check = self.check()
        calc = check["calculations"]
        self.assertEqual(calc["documents"], {
            "premises": "Hall-8", "works_order": "W-305", "supply_release": "Q-42",
            "converter_book": "B-103", "register": "R-88", "register_signed_date": "2025-02-03",
        })
        self.assertEqual(calc["handover"], {"scope": ["West", "East"], "hold": True, "blocked_bays": ["East"]})
        self.assertTrue(calc["inclusive"])
        basis = calc["temperature_basis"]
        self.assertEqual((basis["cold_delta_c"], basis["hot_delta_c"]), (-25, 40))
        self.assertEqual((basis["cold_voc_factor"], basis["hot_vmp_factor"]), (1.125, 0.9))
        west, east = calc["groups"]
        self.assertEqual(west["cold_drop_v"], 0)
        self.assertEqual(east["cold_drop_v"], 0)
        self.assertEqual(west["hot_loop_loss_w_per_string"], 16)
        self.assertEqual(east["hot_loop_loss_w_per_string"], 24)
        self.assertEqual(east["loop_ohm_at_cold_safe_max"], [0, 0.25])
        self.assertEqual(calc["zones"]["West"]["hot_loop_loss_w"], 48)
        self.assertEqual(calc["zones"]["East"]["hot_loop_loss_w"], 72)
        self.assertEqual(calc["zones"]["West"]["module_count_range"], [36, 36])
        self.assertEqual(calc["zones"]["East"]["module_count_range"], [])
        self.assertIn("West", check["message"])
        self.assertIn("joint handover (West, East)", check["action"])
        self.assertTrue(check["action"].endswith("?"))
        coordinates = [(item["source_id"], item["line"]) for item in check["evidence"]]
        self.assertEqual(len(coordinates), len(set(coordinates)))
        for role in ("ledger", "terms", "lot", "drives"):
            self.assertIn((role, 1), coordinates)

    def test_multiple_ranges_in_one_bay_use_their_own_pair_losses(self):
        ledger = REGISTER.replace("W1-W3", "W1-W2") + "003,WestBus,Echo,460,W3,500,West,R-88,Hall-8,2025-02-03\n"
        check = self.check(ledger=ledger, drives=DRIVES.replace("322–349", "294–349"))
        self.assertEqual(check["status"], "compliant", check["message"])
        calc = check["calculations"]
        self.assertFalse(calc["handover"]["hold"])
        self.assertEqual(calc["zones"]["West"]["module_count_range"], [34, 36])
        self.assertEqual(calc["zones"]["East"]["module_count_range"], [33, 36])
        self.assertEqual(calc["zones"]["West"]["hot_loop_loss_w"], 64)
        self.assertEqual([group["modules_per_string"] for group in calc["groups"]], [[11, 12], [11, 12], [12, 12]])

    def test_source_order_column_order_and_register_sequence_do_not_select_a_build(self):
        baseline = self.check()
        texts = _texts(lot=MODULES, drives=DRIVES, terms=HANDOVER, ledger=REGISTER)
        for ordered in permutations(texts):
            self.assertEqual(voltage_check(list(ordered)), baseline)
        header, west, east = REGISTER.splitlines()
        ledger = "\n".join(",".join(row.split(",")[::-1]) for row in (header, east, west))
        title, first, last = DRIVES.splitlines()[-3:]
        schedule = "\n".join(" | ".join(row.split(" | ")[::-1]) for row in (title, last, first))
        drives = DRIVES[:DRIVES.index(title)] + schedule
        reordered = self.check(ledger=ledger, drives=drives)
        for key in ("status", "message", "action", "calculations"):
            self.assertEqual(reordered[key], baseline[key])
        quotes = {item["line"]: item["quote"] for item in reordered["evidence"] if item["source_id"] == "ledger"}
        self.assertIn("EastBus", quotes[2])
        self.assertIn("WestBus", quotes[3])

    def test_changed_resistance_follows_the_circuit_not_the_bay_or_row_position(self):
        ledger = REGISTER.replace(",250,", ",500,").replace(",375,", ",200,")
        check = self.check(ledger=ledger)
        self.assertEqual(check["calculations"]["handover"]["blocked_bays"], ["West"])
        west, east = check["calculations"]["groups"]
        self.assertEqual((west["circuits"], west["hot_drop_v"], west["hot_shortfall_v"]), ("W1-W3", 4, 2))
        self.assertEqual((east["circuits"], east["hot_drop_v"], east["modules_per_string"]), ("E1-E3", 1.6, [12, 12]))

    def test_only_controlling_evidence_can_join_across_sources(self):
        texts = _texts(lot=MODULES, terms=HANDOVER, drives=DRIVES, ledger=REGISTER,
                       note="Cold open-circuit state is not defined for the backup equipment.")
        texts[0].source.entry["group"] = "main"
        texts[3].source.entry["group"] = "main"
        texts[4].source.entry["group"] = "backup"
        check = voltage_check(texts)
        self.assertEqual(check["status"], "blocked")
        self.assertNotIn("note", {item["source_id"] for item in check["evidence"]})
        texts[3].source.entry["group"] = "backup"
        mixed = voltage_check(texts)
        self.assertEqual(mixed["status"], "unverified")
        self.assertEqual(mixed["calculations"]["source_groups"], ["backup", "main"])
        self.assertNotIn("zones", mixed["calculations"])

    def test_no_float_tolerance_at_cold_or_both_hot_edges(self):
        ledger = REGISTER.replace(",375,", ",250,")
        check = self.check(ledger=ledger, drives=DRIVES.replace("322–349", "322–322"))
        self.assertEqual(check["status"], "compliant")
        self.assertEqual(check["calculations"]["groups"][0]["boundaries"][0]["hot_upper_margin_v"], 0)
        check = self.check(ledger=ledger.replace(",250,", ",250.000000000001,"))
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["calculations"]["groups"][0]["hot_shortfall_v"], 8e-15)
        witness = check["calculations"]["groups"][0]["boundaries"][0]
        self.assertEqual(witness["hot_terminal_v_exact"], "321.999999999999992")
        self.assertIn("321.999999999999992 V", check["message"])
        check = self.check(ledger=ledger, drives=DRIVES.replace("540 V", "539.999999999999 V"))
        self.assertEqual(check["calculations"]["groups"][0]["cold_max_modules"], 11)
        self.assertIn("539.999999999999 V", check["message"])
        check = self.check(ledger=ledger, drives=DRIVES.replace("322–349", "310–321.999999999999"))
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["calculations"]["groups"][0]["hot_max_modules"], 11)

    def test_temperature_endpoints_and_current_limits_include_equality(self):
        release = MODULES.replace("-10 °C to 65 °C", "minus 5 through plus 60 deg C")
        drives = DRIVES.replace("11 A", "9 A").replace("12 A", "10 A")
        ledger = REGISTER.replace(",375,", ",250,")
        check = self.check(lot=release, drives=drives, ledger=ledger)
        self.assertEqual(check["status"], "compliant", check["message"])
        reference = release.replace("20 °C", "-5 °C")
        check = self.check(lot=reference, drives=drives, ledger=ledger)
        calc = check["calculations"]
        self.assertEqual(calc["temperature_basis"]["cold_voc_factor"], 1)
        self.assertEqual(calc["cold_voc_v"], 40)
        self.assertEqual(calc["hot_vmp_v"], 25.125)
        self.assertEqual(calc["groups"][0]["modules_per_string"], [13, 13])
        self.assertEqual(check["status"], "compliant")

    def test_missing_or_mismatched_references_do_not_join(self):
        for changes in (
            dict(lot=""), dict(terms=""), dict(ledger=""), dict(drives=""),
            dict(lot=MODULES.replace("Q-42", "Q-43")), dict(drives=DRIVES.replace("Hall-8", "Hall-9")),
            dict(ledger=REGISTER.replace("Hall-8", "Hall-9")), dict(terms=HANDOVER.replace("West", "North")),
            dict(terms=HANDOVER.replace("R-88", "R-80")), dict(ledger=REGISTER.replace("2025-02-03", "pending")),
            dict(extra=MODULES), dict(extra=HANDOVER), dict(extra=DRIVES),
            dict(terms=HANDOVER.replace("Signed by", "Draft for")),
        ):
            with self.subTest(sources=list(changes)):
                check = self.check(**changes)
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertNotIn("zones", check["calculations"])

    def test_missing_controls_cannot_be_borrowed_from_other_documents(self):
        for key, source, clause in (
            ("terms", HANDOVER, "Two bays share one handover."),
            ("terms", HANDOVER, "including part-load"),
            ("terms", HANDOVER, "Changes to assets or duty basis require a signed revision."),
            ("terms", HANDOVER, "Converters, matched builds and cable pairs retain their registered positions."),
            ("terms", HANDOVER, "Each circuit range covers pairs of the same specification."),
            ("terms", HANDOVER, "with joints from tails to cabinet terminals"),
            ("terms", HANDOVER, "Both states use reference irradiance."),
            ("lot", MODULES, "linear and relative to their reference voltages"),
            ("lot", MODULES, "Coefficients and currents apply at the reference irradiance."),
            ("lot", MODULES, "Voc: 40 V"), ("lot", MODULES, "No other corrections apply."),
            ("lot", MODULES, "Ratings include module tails."), ("lot", MODULES, "Approved for all bays."),
            ("drives", DRIVES, "DC ratings apply to all builds"), ("drives", DRIVES, "DC cable working voltage: 675 V"),
        ):
            with self.subTest(clause=clause):
                check = self.check(**{key: source.replace(clause, ""), "notes": clause})
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertTrue(check["action"].endswith("?"))

    def test_contradictory_clauses_prevent_release(self):
        for addition in ("The endpoints are exclusive.", "Partial acceptance is allowed.",
                         "Double the hot loop resistance.", "Coefficients are absolute.", "Apply a 3% correction.",
                         "Apply the general tracking range for hot duty."):
            with self.subTest(addition=addition):
                check = self.check(ledger=REGISTER.replace(",375,", ",250,"), extra=addition)
                self.assertEqual(check["status"], "unverified")
                self.assertIn(addition, [item["quote"] for item in check["evidence"]])

    def test_negations_and_exceptions_do_not_authorize_an_otherwise_feasible_layout(self):
        for key, source, before, after in (
            ("terms", HANDOVER, "a signed revision", "an unsigned revision"),
            ("terms", HANDOVER, "a signed revision", "no signed revision"),
            ("terms", HANDOVER, "the complete electrical basis", "not the complete electrical basis"),
            ("terms", HANDOVER, "including part-load", "except at part-load"),
            ("terms", HANDOVER, "are inclusive", "are inclusive except for the lower limit"),
            ("terms", HANDOVER, "pairs of the same", "pairs that do not have the same"),
            ("terms", HANDOVER, "registered positions", "unregistered positions"),
            ("terms", HANDOVER, "Both states use reference", "Both states use different reference"),
            ("terms", HANDOVER, "Wiring is direct", "Wiring is not direct"),
            ("terms", HANDOVER, "must obey all", "need not obey all"),
            ("lot", MODULES, "Approved for all", "Not approved for all"),
            ("lot", MODULES, "operating point uses", "operating point does not use"),
            ("lot", MODULES, "No other corrections apply", "No other corrections apply unless specified later"),
            ("drives", DRIVES, "per MPPT at converter", "not per MPPT at converter"),
        ):
            with self.subTest(after=after):
                check = self.check(ledger=REGISTER.replace(",375,", ",250,"), **{key: source.replace(before, after)})
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertNotIn("zones", check["calculations"])

    def test_resistance_or_matching_build_can_change_result(self):
        for register in (REGISTER.replace(",375,", ",250,"), REGISTER.replace("EastBus,Echo,460", "EastBus,Delta,480"),
                         REGISTER.replace("mOhm", "Ohm").replace(",250,", ",0.25,").replace(",375,", ",0.2,")):
            with self.subTest(register=register):
                check = self.check(ledger=register)
                self.assertEqual(check["status"], "compliant", check["message"])

    def test_cable_can_govern_and_current_can_block(self):
        check = self.check(drives=DRIVES.replace("675 V", "522 V"))
        group = check["calculations"]["groups"][0]
        self.assertEqual((group["governing_limits"], group["cold_max_modules"]), (["cable"], 11))
        check = self.check(ledger=REGISTER.replace(",375,", ",250,"), drives=DRIVES.replace("12 A", "9 A"))
        self.assertEqual(check["status"], "blocked")
        self.assertIn("short circuit", check["message"])

    def test_unverified_hardware_and_units(self):
        for source, original, old, new in (
            ("ledger", REGISTER, "mOhm", "MOhm"), ("ledger", REGISTER, "mOhm", "mV"),
            ("ledger", REGISTER, "AC_line_V", "AC_line_kV"), ("ledger", REGISTER, "W1-W3", "W1-W2"),
            ("ledger", REGISTER, "E1-E3", "E1-F3"), ("ledger", REGISTER, "R-88", "R-89"),
            ("ledger", REGISTER, "Echo,460", "Delta,460"), ("ledger", REGISTER, ",375,", ",-375,"),
            ("drives", DRIVES, "349 V DC", "349 V AC"), ("drives", DRIVES, "540 V DC", "540"),
            ("lot", MODULES, "-0.25 %/°C", "-0.25 V/°C"), ("lot", MODULES, "65 °C", "59 °C"),
            ("lot", MODULES, "Imp at 60", "Imp at 61"), ("lot", MODULES, "8 A", "8 mA"),
            ("terms", HANDOVER, "minus 5 °C", "5 °F"), ("terms", HANDOVER, "inclusive", "exclusive"),
            ("terms", HANDOVER, "round-trip", "one-way"), ("terms", HANDOVER, "dedicated", "shared"),
        ):
            with self.subTest(old=old, new=new):
                check = self.check(**{source: original.replace(old, new)})
                self.assertEqual(check["status"], "unverified", check["message"])
                self.assertTrue(check["calculations"]["unverified"])

    def test_duplicate_or_conflicting_evidence(self):
        for changed in (dict(lot=MODULES + "Voc: 40.1 V\n"), dict(drives=DRIVES + "460 VAC | 301-350 V | Echo\n"),
                        dict(ledger=REGISTER + "003,EastBus,Echo,460,E2-E3,100,East,R-88,Hall-8,2025-02-03\n")):
            with self.subTest(changed=changed):
                self.assertEqual(self.check(**changed)["status"], "unverified")

    def test_unrelated_ratings_are_silent(self):
        self.assertIsNone(voltage_check(_texts(manual=DRIVES)))
        self.assertIsNone(voltage_check(_texts(manual=DRIVES, note="Hot loop alarm on the water pump.")))
        self.assertIsNone(voltage_check(_texts(notes="Voc 42 V. Tracking range: 100-600 V. Rated-duty band: 200-480 V.")))

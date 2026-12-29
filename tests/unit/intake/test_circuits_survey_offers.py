import hashlib
import json
import unittest

from pvsyst_auto import domain
from pvsyst_auto.intake import circuits, commercial, offers, sheets, survey
from pvsyst_auto.intake.tokens import Evidence, Token


def evidence(text, name="schedule", revision="R3"):
    digest = hashlib.sha256(text.encode()).hexdigest()
    source = domain.Source(name, revision, digest, domain.fingerprint("synthetic.text", text))
    return Evidence(source, "LakeWorks")


def selected(book, field):
    return [fact for fact in book.facts if fact.field == field]


def decision(objective):
    owner = evidence(objective, "owner-decision")
    for field, value in (("objective", objective), ("reference_candidate", "Ridge")):
        owner.add(Token(value, "line:2"), field, value, "approved", "project", owner.project, "project")
    return owner.facts


class RegisterTests(unittest.TestCase):
    header = ("DC conductor register\nProject: LakeWorks\n"
              "String ID,Plane,Module model,Modules in series,Inverter ID,MPPT,Terminal,State,"
              "Cable ID,One-way length [cm],Conductor [mm²],Metal,Tilt [deg],Bearing clockwise from north [deg],Total\n")
    first = "S8,Deck,Leo,14,Box-A,1,J4,active,LineC,840,6,Cu,17,159,28\n"
    second = "S3,Deck,Leo,14,Box-A,1,J5,active,LineF,900,6,Copper,17,159,28\n"

    def parse(self, text, purpose):
        book = evidence(text)
        kind = circuits.role(text, purpose=purpose)
        groups = circuits.register(book, text, kind, purpose=purpose)
        return book, groups

    def test_active_needs_scope_and_signed_purpose_switches_wiring_only(self):
        text = self.header + self.first + self.second
        self.assertEqual(circuits.role(text), "circuits")
        unclear, groups = self.parse(text, None)
        self.assertFalse(groups)
        self.assertIn("signed purpose", unclear.diagnostics[0])
        for purpose, state in (("design", "declared"), ("as_built", "energized"), ("revision", "energized")):
            with self.subTest(purpose=purpose):
                book, groups = self.parse(text, purpose)
                self.assertFalse(book.diagnostics)
                axis, topology, runs = groups[0]
                self.assertEqual(axis, "project")
                self.assertEqual([item.string_id for item in topology.strings], ["S3", "S8"])
                self.assertEqual([item.state for item in runs], [state, state])
                self.assertEqual(runs[1].conductor, circuits.Conductor("Cu", 8.4, 6.0, "LineC"))
                self.assertEqual(runs[1].endpoint, ("S8", "Box-A", "1", "J4"))
                self.assertEqual({field: value for field, value, token in runs[1].geometry},
                                 {"tilt_deg": 17.0, "azimuth_deg": -21.0})
                self.assertEqual(bool(selected(book, "installed_wiring")), purpose != "design")
                self.assertIn("LineC", selected(book, "total_quantity")[0].locator)
                book.batch()

    def test_disconnect_is_cited_but_not_counted_or_assigned(self):
        isolated = self.first.replace("active", "locked open").replace("Leo", "Spare")
        text = self.header + (isolated + self.second).replace(",28\n", ",14\n")
        book, groups = self.parse(text, "as_built")
        self.assertEqual(len(groups[0][1].strings), 1)
        self.assertEqual(len(groups[0][2]), 2)
        self.assertEqual([fact.normalized for fact in selected(book, "equipment")], ["Leo"])
        locked = next(fact for fact in selected(book, "installed_wiring") if fact.condition == "locked_open")
        self.assertEqual(locked.endpoint, ("S8", "Box-A", "1", "J4"))
        with self.assertRaisesRegex(ValueError, "signed purpose"):
            self.parse(text, "design")

    def test_role_and_endpoint_mutations_do_not_depend_on_row_order(self):
        for rows in (self.first + self.second, self.second + self.first):
            with self.assertRaisesRegex(ValueError, "duplicate endpoint"):
                self.parse(self.header + rows.replace("J5", "J4"), "design")
            with self.assertRaisesRegex(ValueError, "duplicate conductor"):
                self.parse(self.header + rows.replace("LineF", "LineC"), "design")
            with self.assertRaisesRegex(ValueError, "conflicting tilt"):
                self.parse(self.header + rows.replace("Cu,17", "Cu,16"), "design")
            with self.assertRaisesRegex(ValueError, "contradictory register"):
                self.parse(self.header + rows.replace("J5,active", "J5,proposed").replace("J4,active", "J4,energized"), None)

    def test_offer_is_not_a_circuit_and_zero_is_not_a_valid_conductor(self):
        for old, new in (("active", "offered"), ("840", "0"), ("840", ""), ("mm²", "m")):
            with self.subTest(new=new):
                book, groups = self.parse((self.header + self.first + self.second).replace(old, new), "design")
                self.assertFalse(groups)
                self.assertIn("line:4", book.diagnostics[0])


class SurveyTests(unittest.TestCase):
    text = """Roof survey
Project: LakeWorks
Common origin: (110, 260) m
Axes: X east, Y north
Usable roof bounds: (110, 260) m to (160, 290) m
Obstruction: (131, 260) m to (134, 264) m
Obstruction clearance: 1 m
Family: commercial roof
Module width: 980 mm; Module length: 186 cm; Row pitch: 4 m
Wiring loss: 0%; Mismatch: 1.5%; Elevation: 600 mm
Rows: 2; Columns: 8
Plane: Sunward
Roof section: West-7
Plane offset: (0, 0) m
Width: 20 m; Depth: 18 m; Tilt: 14 deg; Azimuth: -17 deg
Plane: Courtyard
Roof section: East-9
Plane origin: (135 m, 261 m)
Width: 25 m; Depth: 21 m; Tilt: 12 deg; Azimuth: 25 deg"""

    def measured(self, text):
        book = evidence(text, "roof-notes")
        survey.survey(book, tuple(sheets.labels(text)))
        return book

    def authorized(self, instruction, candidate="CoolB"):
        book = evidence(instruction, "owner", "R4")
        for field, value in (("candidate", candidate), ("authorization", instruction)):
            book.add(Token(value, "line:9"), field, value, "approved", "project", book.project, "project")
        measured = self.measured(self.text)
        self.assertFalse(measured.diagnostics)
        return measured.facts + book.facts

    def test_coordinate_frames_and_rectangular_limits(self):
        book = self.measured(self.text)
        self.assertFalse(book.diagnostics)
        self.assertEqual({fact.applicability: json.loads(fact.normalized) for fact in selected(book, "plane_origin")},
                         {"Sunward": [110, 260], "Courtyard": [135, 261]})
        first, second = selected(book, "geometry")
        self.assertEqual(json.loads(first.normalized)["module_width_m"], 0.98)
        self.assertEqual(json.loads(second.normalized)["wiring_loss"], 0.0)
        self.assertIn("line:3", first.locator)
        self.assertEqual([fact.normalized for fact in selected(book, "roof_section")], ["West-7", "East-9"])
        for old, new, reason in (("25 m; Depth", "25.1 m; Depth", "outside"), ("1 m\nFamily", "1.1 m\nFamily", "clearance"),
                                 ("X east", "X west", "east-positive"), ("(0, 0) m", "(0, 0)", "missing_unit")):
            with self.subTest(new=new):
                mutated = self.measured(self.text.replace(old, new))
                self.assertIn(reason, " ".join(mutated.diagnostics))

    def test_project_revision_requires_matching_scope_and_one_surveyed_target(self):
        plane = selected(self.measured(self.text), "geometry")[0]
        signed = self.authorized("Revise project LakeWorks tilt to 14 deg; retain circuits")[-1]
        self.assertEqual(list(survey.overrides([plane, signed])), [])
        for text in ("Revise project Other tilt to 14 deg", "Revise project LakeWorks tilt to 15 deg",
                     "Revise project LakeWorks tilt to 14 m"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                list(survey.overrides([plane, self.authorized(text)[-1]]))
        with self.assertRaises(ValueError):
            list(survey.overrides([*selected(self.measured(self.text), "geometry"), signed]))
        with self.assertRaises(ValueError):
            list(survey.overrides(self.authorized(signed.normalized)))

    def test_signed_relative_and_absolute_changes_preserve_every_other_field(self):
        facts = self.authorized("For option CoolB, increase tilt on plane Sunward by 2 deg; "
                                "CoolB: set plane Sunward row pitch to 430 cm; keep other planes unchanged")
        original = [fact for fact in facts if fact.field == "geometry"]
        changed, = survey.overrides(facts)
        expected = json.loads(original[0].normalized)
        expected.update(tilt_deg=16.0, pitch_m=4.3)
        self.assertEqual(json.loads(changed.normalized), expected)
        self.assertEqual((changed.model_column, changed.applicability), ("candidate=CoolB", "Sunward"))
        self.assertEqual(list(offers.replacements(facts + [changed])), [("candidate=CoolB", "geometry")])
        self.assertEqual(list(survey.overrides(reversed(facts))), [changed])
        self.assertIn(original[0].fact_id, changed.locator)
        self.assertIn(facts[-1].fact_id, changed.locator)
        self.assertIn("roof-notes:R3", changed.locator)
        self.assertEqual(json.loads(original[1].normalized)["tilt_deg"], 12.0)
        self.assertNotIn(original[1].fact_id, changed.locator)

    def test_equivalent_units_and_placement_of_scope_are_invariant(self):
        for bounds in ("(110,260) to (160,290) m", "X=110..160 m, Y=260..290 m", "50 x 30 m"):
            book = self.measured(self.text.replace("(110, 260) m to (160, 290) m", bounds))
            self.assertFalse(book.diagnostics)
            self.assertEqual(len(selected(book, "geometry")), 2)
        instructions = ("For candidate CoolB, set the tilt of plane Sunward to 16 deg",
                        "CoolB: increase tilt by 2 deg on plane Sunward",
                        "CoolB: change plane Sunward tilt from 14 to 16 degrees")
        results = [next(survey.overrides(self.authorized(line))) for line in instructions]
        self.assertEqual(len({fact.normalized for fact in results}), 1)
        self.assertEqual(len({fact.fact_id for fact in results}), len(instructions))

    def test_separate_prohibition_and_unrelated_option_are_not_interchangeable(self):
        facts = self.authorized("CoolB: set plane Sunward tilt to 21 deg")
        for subject, blocked in (("Sunward", True), ("Courtyard", False)):
            restriction = self.authorized("Keep geometry on plane " + subject + " unchanged")[-1]
            if blocked:
                with self.assertRaisesRegex(ValueError, "locked geometry"):
                    list(survey.overrides(facts + [restriction]))
            else:
                self.assertEqual(len(list(survey.overrides(facts + [restriction]))), 1)

    def test_inflected_signed_change_on_ground_and_roof_leaves_wiring_and_other_plane_intact(self):
        register = ("Installed DC string register\nString ID,Plane,Module,Count,Inverter,MPPT,Terminal,State\n"
                    "Run6,Sunward,Film,13,Unit4,1,T6,energized\nRun7,Courtyard,Film,13,Unit4,2,T7,energized")
        wiring = evidence(register, "wiring")
        circuits.register(wiring, register, "installed", purpose="as_built")
        self.assertFalse(wiring.diagnostics)
        for family in ("fixed ground", "commercial roof"):
            text = self.text.replace("commercial roof", family)
            if family == "fixed ground":
                text = text.replace("Roof survey", "Ground survey").replace("Usable roof bounds", "Parcel bounds")
                text = "\n".join(line for line in text.splitlines() if not line.startswith("Roof section"))
            measured = self.measured(text)
            self.assertFalse(measured.diagnostics)
            for wording, change in (("changes tilt of Sunward to 19 deg", {"tilt_deg": 19.0}),
                                    ("raises the tilt of Sunward by 3 deg", {"tilt_deg": 17.0}),
                                    ("changes tilt of Sunward to 18 deg, keep wiring unchanged", {"tilt_deg": 18.0}),
                                    ("lowers tilt on plane Sunward by 2 degrees", {"tilt_deg": 12.0}),
                                    ("reduces row pitch of Sunward by 20 cm", {"pitch_m": 3.8}),
                                    ("sets Sunward pitch to 455 cm", {"pitch_m": 4.55})):
                with self.subTest(family=family, wording=wording):
                    directive = f"Authorized changes: CoolB {wording}; keep tilt of Courtyard unchanged; lock wiring"
                    signed = self.authorized(directive)[-2:]
                    facts = measured.facts + wiring.facts + signed
                    before = tuple(facts)
                    derived, = survey.overrides(facts)
                    common = selected(measured, "geometry")[0]
                    self.assertEqual((derived.applicability, derived.model_column), ("Sunward", "candidate=CoolB"))
                    self.assertEqual(json.loads(derived.normalized), {**json.loads(common.normalized), **change})
                    self.assertNotEqual(derived.normalized, common.normalized)
                    self.assertEqual(tuple(facts), before)
                    self.assertEqual(list(offers.replacements(facts + [derived])), [("candidate=CoolB", "geometry")])

    def test_unsupported_material_instruction_is_cited_instead_of_returning_unchanged(self):
        for text in ("changes tilt to 17 deg", "resets pitch of Sunward around 4 m", "changes tilt of Sunward to 20",
                     "changes pitch of Sunward to 20 deg", "changes tilt of Mystery to 13 deg",
                     "changes pitch of Sunward to an unspecified value, keep wiring unchanged",
                     "changes tilt of Sunward to 22 deg and moves a terminal", "changes tilt of Sunward and Courtyard to 20 deg"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "owner:line:9"):
                list(survey.overrides(self.authorized("Authorized changes: CoolB " + text)))
        for lock in ("Keep tilt of Sunward unchanged", "Locked fields: tilt", "Do not change geometry"):
            with self.subTest(lock=lock), self.assertRaisesRegex(ValueError, "locked geometry"):
                list(survey.overrides(self.authorized(f"CoolB changes tilt of Sunward to 17 deg; {lock}")))

    def test_invalid_override_scope_units_locks_or_sign_do_not_grant_permission(self):
        directive = "CoolB: raise tilt on plane Courtyard to 15 degrees"
        for old, new in (("CoolB", "coolb"), ("Courtyard", "Absent"), ("degrees", "cm"), ("15", "11"),
                         ("degrees", "degrees; keep tilt unchanged"), ("degrees", "degrees if built")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                list(survey.overrides(self.authorized(directive.replace(old, new))))
        self.assertFalse(list(survey.overrides(self.authorized("Do not change tilt on plane Courtyard to 15 deg"))))

    def test_offered_geometry_cannot_expand_a_signed_change_to_another_plane(self):
        facts = self.authorized("CoolB: change plane Sunward tilt from 14 deg to 18 deg")
        for plane, tilt, allowed in (("Sunward", 18, True), ("Sunward", 19, False), ("Courtyard", 18, False)):
            text = f"Option,Plane,Tilt [deg]\nCoolB,{plane},{tilt}"
            book = evidence(text)
            offers.offers(book, text, None, facts=facts)
            self.assertEqual(bool(selected(book, "geometry")), allowed)
            self.assertEqual(bool(book.diagnostics), not allowed)


class QuoteTests(unittest.TestCase):
    text = """Quotation register
Project: LakeWorks
Issue date: 2031-02-15
Effective date: 2031-03-01
Valid until: 2031-05-07
Currency: NZD
Quote ID,Option,Reference,Whole plant CAPEX,Incremental cost,Annual OPEX,Incremental annual OPEX,Quote status,OPEX escalation [%]
RX-84,Ridge,Ridge,34650,0,590,0,Firm,1.25
RX-85,Cedar,Ridge,34600,-50,595,+5,Binding,1.25"""

    def quoted(self, text):
        book = evidence(text, "pricing")
        book.add(Token("Ridge", "owner:2"), "reference_candidate", "Ridge", "approved", "project", book.project, "project")
        offers.commercial(book, Token("2031-03-01", "owner:4"), "valuation_date", "2031-03-01")
        offers.offers(book, text, "Ridge")
        return book

    def test_signed_differences_validity_and_annual_units(self):
        book = self.quoted(self.text)
        self.assertFalse(book.diagnostics)
        self.assertEqual(list(offers.disputes(book.facts)), [])
        terms = {fact.field: fact.normalized for fact in book.facts if fact.model_column == "candidate=Cedar"}
        self.assertEqual(terms, {"capital_cost": 34600, "incremental_cost": -50, "annual_opex": 595,
                                 "incremental_opex": 5, "currency": "NZD", "quote_id": "RX-85", "offer_status": "firm",
                                 "effective_date": "2031-03-01", "issue_date": "2031-02-15", "valid_until": "2031-05-07",
                                 "opex_escalation": .0125})
        change = selected(book, "incremental_opex")[1]
        self.assertIn("Ridge", change.locator)
        self.assertIn("RX-85", change.locator)
        self.assertEqual(change.raw, "+5")
        book.batch()

    def test_paired_cost_and_date_mutations_preserve_other_quotes(self):
        for old, new, reason in (("-50", "+50", "incremental cost mismatch"), ("+5", "-5", "incremental opex mismatch"),
                                 ("Binding", "Indicative", "indicative"), ("Binding", "Expired", "expired"),
                                 ("03-01", "03-02", "outside"), ("05-07", "02-28", "invalid offer validity")):
            with self.subTest(new=new):
                book = self.quoted(self.text.replace(old, new))
                errors = " ".join(offers.disputes(book.facts))
                self.assertIn(reason, errors)
                self.assertIn("pricing:R3:line:", errors)
                self.assertEqual(selected(book, "incremental_opex")[0].normalized, 0.0)

    def test_missing_amount_reference_and_zero_are_distinct(self):
        book = self.quoted(self.text.replace("590,0,Firm", "590,,Firm"))
        self.assertEqual([fact.normalized for fact in selected(book, "incremental_opex")], [5.0])
        self.assertEqual(book.diagnostics, [])
        wrong = self.quoted(self.text.replace("Cedar,Ridge", "Cedar,SomeoneElse"))
        self.assertIn("signed reference", wrong.diagnostics[0])
        self.assertEqual([fact.normalized for fact in selected(wrong, "incremental_cost")], [0.0])
        self.assertEqual(offers.amount(Token("NZD 1,200 per year", "line:1"), True), (1200, "NZD"))
        with self.assertRaisesRegex(ValueError, "period"):
            offers.amount(Token("1200 NZD", "line:1"), True)

    def test_indicative_blanks_are_not_malformed_or_firm_for_either_objective(self):
        text = ("Option,Quote status,Whole plant CAPEX [GBP],Annual OPEX [GBP]\n"
                "Ridge,Indicative,,\nCedar,Indicative,,")
        for objective in ("E_Grid", "incremental_npv"):
            signed = decision(objective)
            book = evidence(text)
            offers.offers(book, text, "Ridge", facts=signed)
            self.assertFalse(book.diagnostics)
            self.assertEqual([fact.normalized for fact in book.facts], ["indicative", "indicative"])
            problems = list(offers.disputes(signed + book.facts))
            self.assertEqual(len(problems), 0 if objective == "E_Grid" else 2)
            self.assertTrue(all("indicative offer" in problem for problem in problems))
        altered = text.replace("Ridge,Indicative,,", "Ridge,Indicative,0,0").replace("Cedar,Indicative,,", "Cedar,Indicative,unpriced,?")
        book = evidence(altered)
        offers.offers(book, altered, "Ridge", facts=decision("E_Grid"))
        self.assertEqual([fact.normalized for fact in book.facts if fact.field in offers.COSTS], [0, 0])
        self.assertEqual(len(book.diagnostics), 2)
        self.assertTrue(all("line:3" in message for message in book.diagnostics))

    def test_delta_only_pricing_requires_a_matching_quoted_and_signed_basis(self):
        signed = decision("incremental_npv")
        text = ("Option,Reference,Quote status,Whole plant CAPEX [GBP],Annual OPEX [GBP],"
                "Delta CAPEX [GBP],Incremental annual OPEX [GBP]\nCedar,Ridge,Firm,,,-70,+3")
        for quote in (text, text.replace("Ridge", "Ridge2"), text.replace("Ridge", ""),
                      text.replace("Reference,", "").replace("Ridge,", "")):
            book = evidence(quote)
            offers.offers(book, quote, "Ridge", facts=signed)
            amounts = [fact for fact in book.facts if fact.field in offers.COSTS]
            if quote == text:
                self.assertFalse(book.diagnostics)
                self.assertEqual([fact.normalized for fact in amounts], [-70, 3])
                self.assertTrue(all("Ridge" in fact.locator and signed[1].fact_id in fact.locator for fact in amounts))
                self.assertFalse(list(offers.disputes(signed + book.facts)))
            else:
                self.assertFalse(amounts)
                self.assertIn("reference", " ".join(book.diagnostics))

    def test_unknown_price_columns_are_visible_even_on_physical_work(self):
        text = "Option,Quote status,Cost contingency [GBP]\nRidge,Indicative,20"
        book = evidence(text)
        offers.offers(book, text, "Ridge", facts=decision("E_Grid"))
        self.assertIn("unknown_offer_column", book.diagnostics[0])
        self.assertIn("line:2", book.diagnostics[0])

    def test_independent_sources_require_an_explicit_matching_quote(self):
        original = self.quoted(self.text)
        for quote, expected in (("", "identify matching quote"), ("RX-99", "conflicting quote_id"), ("RX-85", "")):
            supplement = "Option: Cedar\nEffective date: 2031/03/01"
            if quote:
                supplement += "\nQuote ID: " + quote
            book = evidence(supplement, "amendment")
            offers.offers(book, supplement, "Ridge")
            self.assertFalse(book.diagnostics)
            problems = " ".join(offers.disputes(original.facts + book.facts))
            if expected:
                self.assertIn(expected, problems)
            else:
                self.assertFalse(problems)


class MeterTermsTests(unittest.TestCase):
    text = """Settlement agreement
Project: LakeWorks
Account: Flow-6
Calendar year: 2032
Settlement boundary: grid injection (E_Grid)
Settlement deduction: deduct external service once per hour
Currency: CAD
Flat import debit: 16 cents/kWh
Start (inclusive),End (exclusive),Export credit [CAD/MWh]
09:00,18:00,85
18:00,24:00,0
00:00,09:00,42"""

    def parse(self, text):
        book = evidence(text, "utility")
        offers.rates(book, text)
        return book

    def test_mixed_rates_keep_flat_debit_zero_band_and_settlement_scope(self):
        book = self.parse(self.text)
        self.assertFalse(book.diagnostics)
        self.assertEqual(list(offers.disputes(book.facts)), [])
        self.assertEqual({fact.model_column: fact.normalized for fact in selected(book, "tariff")},
                         {"tariff:import:CAD": .16, "tariff:export:h0-9:CAD": .042,
                          "tariff:export:h9-18:CAD": .085, "tariff:export:h18-24:CAD": 0})
        self.assertEqual(selected(book, "settlement_boundary")[0].normalized, "E_Grid")
        term = selected(book, "settlement_deduction")[0]
        self.assertEqual((term.normalized, term.model_column), ("deduct_external_service", "account=Flow-6|period=2032"))
        self.assertIn("Flow-6", term.locator)

    def test_window_gap_overlap_blank_and_inclusive_end(self):
        for old, new, reason in (("18:00,24", "19:00,24", "incomplete"), ("18:00,24", "17:00,24", "overlapping"),
                                 ("18:00,24", "18:30,24", "invalid tariff hours"), ("24:00,0", "24:00,", "missing tariff"),
                                 ("End (exclusive)", "End (inclusive)", "ambiguous tariff endpoint")):
            with self.subTest(new=new):
                book = self.parse(self.text.replace(old, new))
                self.assertIn(reason, " ".join([*book.diagnostics, *offers.disputes(book.facts)]))
                self.assertEqual(selected(book, "tariff")[0].normalized, .16)

    def test_hourly_coverage_includes_both_day_edges_and_every_priced_month(self):
        for old, new in (("00:00,09", "01:00,09"), ("18:00,24", "18:00,23")):
            book = self.parse(self.text.replace(old, new))
            problems = list(offers.disputes(book.facts))
            self.assertEqual(len(problems), 1)
            self.assertIn("incomplete export tariff hours", problems[0])
        text = "Month,Start,End,Export [GBP/kWh]\n" + "\n".join(f"{month},0,24,0.14" for month in range(1, 13))
        for tariff, missing in ((text, False), (text.replace("10,0,24,0.14\n", ""), True)):
            book = self.parse(tariff)
            self.assertFalse(book.diagnostics)
            errors = list(offers.disputes(decision("year1_revenue") + book.facts))
            self.assertEqual(bool(errors), missing)
            if missing:
                self.assertIn("months [10]", errors[0])

    def test_explicit_half_open_prose_and_incompatible_currency(self):
        text = "Import debit: CAD 192 per MWh\nExport credit: [0, 8) 0 CAD/kWh\nExport credit: 8 to 24 9 CAD cents/kWh"
        book = evidence(text)
        offers.terms(book, tuple(sheets.labels(text)))
        self.assertFalse(book.diagnostics)
        self.assertEqual([fact.normalized for fact in selected(book, "tariff")], [.192, 0, .09])
        self.assertFalse(list(offers.disputes(book.facts)))
        with self.assertRaisesRegex(ValueError, "currency"):
            commercial.energy_price("12", "USD/MWh", "CAD")

    def test_only_an_explicit_remainder_prices_hours_outside_the_window(self):
        base = "Export credit: 07:00 to 16:00 74 CAD/MWh"
        for suffix, count in (("", 1), (", otherwise 0 CAD/kWh", 3)):
            text = base + suffix
            book = evidence(text)
            offers.terms(book, tuple(sheets.labels(text)))
            self.assertFalse(book.diagnostics)
            prices = selected(book, "tariff")
            self.assertEqual(len(prices), count)
            if suffix:
                self.assertEqual({fact.model_column for fact in prices if fact.normalized == 0},
                                 {"tariff:export:h0-7:CAD", "tariff:export:h16-24:CAD"})
                self.assertTrue(all("07:00 to 16:00" in fact.locator for fact in prices))

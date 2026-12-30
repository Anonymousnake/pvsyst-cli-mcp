import hashlib
import json
import unittest

from pvsyst_auto import domain
from pvsyst_auto.intake import circuits, commercial, equipment, offers, sheets, survey
from pvsyst_auto.intake.tokens import Evidence, Token
from pvsyst_auto.modeling.project import evidence_holds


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

    def test_conductor_alternatives_keep_both_faces_shared_tracker_and_fixed_endpoints(self):
        header = ("DC string ID;Roof face;Module;Count;Inverter;Tracker;DC terminal ID;State;Cable ID;"
                  "One-way route length [m];Conductor cross-section [mm²];Metal\n")
        strings = ("Ibis;Orchard;Ion;11;Drive;MPPT-1;J4;active;RunA;18.5;4;Copper",
                   "Gull;Orchard;Ion;11;Drive;MPPT-1;J5;active;RunB;20;4;Cu",
                   "Swan;Canal;Ion;13;Drive;MPPT-2;J1;active;RunC;24;4;Cu")
        installed = "The existing DC string register for project LakeWorks follows.\n" + header + "\n".join(strings)
        original, ((axis, topology, members),) = self.parse(installed, "revision")
        self.assertFalse(original.diagnostics)
        self.assertEqual(axis, "project")
        self.assertEqual({run.plane_id for run in topology.strings}, {"Orchard", "Canal"})
        self.assertEqual({item.endpoint for item in members}, {("Ibis", "Drive", "1", "J4"),
                         ("Gull", "Drive", "1", "J5"), ("Swan", "Drive", "2", "J1")})
        self.assertEqual(len(selected(original, "installed_wiring")), 4)
        rows = [option + ";" + row.replace(";4;", f";{area};")
                for row in reversed(strings) for option, area in (("Slim", 4), ("Wide", 10))]
        text = "Proposed DC string and conductor schedule on fixed routes\nOption;" + header.replace("mm²", "mm2")
        proposal, groups = self.parse(text + "\n".join(rows), "revision")
        self.assertFalse(proposal.diagnostics)
        self.assertFalse(selected(proposal, "installed_wiring"))
        self.assertEqual([axis for axis, plan, runs in groups], ["candidate=Slim", "candidate=Wide"])
        for axis, plan, runs in groups:
            self.assertEqual(plan.strings, topology.strings)
            self.assertEqual({run.state for run in runs}, {"declared"})
            for run, fixed in zip(runs, members, strict=True):
                self.assertEqual(run.endpoint, fixed.endpoint)
                area = 4 if axis == "candidate=Slim" else 10
                self.assertEqual(run.conductor, circuits.Conductor("Cu", fixed.conductor.length_m, area, fixed.conductor.cable_id))
        proposal.batch()

    def test_heading_scope_cannot_reclassify_an_installed_register(self):
        text = ("Proposed conductor schedule for option Foil\n"
                "String,Face,Module,Count,Inverter,MPPT,Terminal,State,Cable ID,Length [m],Area [mm²],Metal\n"
                "Strip1,North,Glass,17,West,2,PortB,active,W2,16,12,Aluminium")
        book, ((axis, plan, (run,)),) = self.parse(text, "revision")
        self.assertEqual((axis, run.conductor), ("candidate=Foil", circuits.Conductor("Al", 16, 12, "W2")))
        self.assertIn("option Foil", selected(book, "total_quantity")[0].locator)
        legacy = text.replace("Proposed conductor schedule for option Foil", "as_built_DC_string_schedule")
        self.assertEqual(self.parse(legacy, "revision")[1][0][2][0].state, "energized")
        unsafe, groups = self.parse(text.replace("for option Foil", "for option Foil. Do not bypass interlock"), "revision")
        self.assertFalse(groups)
        self.assertIn("unknown_material_clause", unsafe.diagnostics[0])
        for change in (text.replace("Proposed", "As-built"), text.replace("active", "energized"),
                       text.replace("String,", "Option,String,").replace("Strip1,", "Other,Strip1,")):
            rejected, groups = self.parse(change, "revision")
            self.assertTrue(rejected.diagnostics)
            self.assertFalse(groups or rejected.facts)
        with self.assertRaisesRegex(ValueError, "project_scope_mismatch"):
            self.parse(text.replace("for option Foil", "for project Elsewhere"), "revision")
        with self.assertRaisesRegex(ValueError, "signed purpose"):
            self.parse(text, "as_built")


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

    def test_indicative_blanks_are_unpriced_not_malformed_or_firm(self):
        text = ("Option,Quote status,Whole plant CAPEX [GBP],Annual OPEX [GBP]\n"
                "Ridge,Indicative,,\nCedar,Indicative,,")
        for objective in ("E_Grid", "incremental_npv"):
            signed = decision(objective)
            book = evidence(text)
            offers.offers(book, text, "Ridge", facts=signed)
            self.assertEqual(len(book.diagnostics), 0 if objective == "E_Grid" else 4)
            self.assertTrue(all(issue.startswith("commercial: missing_value") for issue in book.diagnostics))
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

    def test_delta_only_pricing_uses_the_unique_signed_basis_even_when_not_repeated(self):
        signed = decision("incremental_npv")
        text = ("Option,Reference,Quote status,Whole plant CAPEX [GBP],Annual OPEX [GBP],"
                "Delta CAPEX [GBP],Incremental annual OPEX [GBP]\nCedar,Ridge,Firm,,,-70,+3")
        for quote in (text, text.replace("Ridge", ""), text.replace("Reference,", "").replace("Ridge,", "")):
            book = evidence(quote)
            offers.offers(book, quote, None, facts=signed)
            amounts = [fact for fact in book.facts if fact.field in offers.COSTS]
            self.assertFalse(book.diagnostics)
            self.assertEqual([fact.normalized for fact in amounts], [-70, 3])
            self.assertTrue(all(signed[1].fact_id in fact.locator for fact in amounts))
            self.assertFalse(list(offers.disputes(signed + book.facts)))
        conflict = evidence("reference", "amendment")
        for project, candidate in (("LakeWorks", "Hollow"), ("Elsewhere", "Ridge")):
            conflict.add(Token(candidate, "line:5"), "reference_candidate", candidate, "approved", "project", project, "project")
        for quote, facts in ((text, []), (text, signed[:1]), (text, signed + conflict.facts),
                             (text, conflict.facts[1:]), (text.replace("Ridge", "Ridge2"), signed)):
            book = evidence(quote)
            offers.offers(book, quote, "Ridge", facts=facts)
            self.assertFalse([fact for fact in book.facts if fact.field in offers.COSTS])
            self.assertIn("reference", " ".join(book.diagnostics))

    def test_missing_replacement_terms_identify_each_cell_not_the_retained_reference(self):
        header = "Option,Delta CAPEX [CHF],Delta OPEX [CHF/year],Quote ID,Issue date,Valid until,Status\n"
        for objective in ("incremental_npv", None):
            signed = decision(objective or "incremental_npv")
            if not objective:
                signed = signed[1:]
            for baseline in ("Ridge,0,0,,,,", "Ridge,0,0,,,,Retained", "Ridge,,,,,,Existing"):
                for rows, line in (((baseline, "Cedar,,,,,,"), 3), (("Cedar,,,,,,", baseline), 2)):
                    text = header + "\n".join(rows)
                    book = evidence(text)
                    offers.offers(book, text, "Ridge", facts=signed)
                    self.assertEqual(len(book.diagnostics), 6)
                    for index, issue in enumerate(book.diagnostics, 2):
                        self.assertTrue(issue.startswith("commercial: missing_value"))
                        self.assertIn(f"candidate=Cedar at line:{line}:column:{index}", issue)
                        self.assertNotIn("candidate=Ridge", issue)
                    self.assertFalse(selected(book, "offer_status"))
                    self.assertEqual([fact.normalized for fact in selected(book, "incremental_cost")],
                                     [] if "Existing" in baseline else [0])
                    self.assertFalse(list(offers.disputes(signed + book.facts)))

    def test_zero_price_is_not_a_retention_claim_for_a_purchase_or_a_new_option(self):
        text = ("Option,Capital cost [JPY],Delta cost [JPY],Delta OPEX [JPY/year],Status\n"
                "Ridge,260000,0,0,\nCedar,,0,0,\nAsh,,370,2,retained")
        book = evidence(text)
        offers.offers(book, text, "Ridge", facts=decision("incremental_npv"))
        self.assertEqual(len(book.diagnostics), 3)
        for index, name in enumerate(("Ridge", "Cedar", "Ash"), 2):
            self.assertIn(f"candidate={name} at line:{index}:column:5", book.diagnostics[index - 2])
        self.assertFalse(selected(book, "offer_status"))

    def test_zero_whole_plant_capex_retains_reference_with_ongoing_operating_cost(self):
        header = "Option,Reference,Capital cost [EUR],Annual OPEX [EUR/year],Quote ID,Status,Issue date,Valid until\n"
        for base, cost, status in (("Ridge", "0", ""), ("", "985", ""), ("Ridge", "985", "retained")):
            text = header + f"Ridge,{base},0.00,{cost},,{status},,\nCedar,,,,,,,"
            book = evidence(text)
            offers.offers(book, text, "Ridge", facts=decision("incremental_npv"))
            self.assertEqual([fact.normalized for fact in selected(book, "capital_cost")], [0])
            self.assertEqual([fact.normalized for fact in selected(book, "annual_opex")], [float(cost)])
            self.assertFalse(selected(book, "offer_status"))
            self.assertEqual(len(book.diagnostics), 6)
            for index, issue in enumerate(book.diagnostics, 3):
                self.assertTrue(issue.startswith("commercial: missing_value"))
                self.assertIn(f"candidate=Cedar at line:3:column:{index}", issue)
        for row in ("Ridge,Other,0,15,,,,", "Ridge,Ridge,150,15,,,,", "Ridge,Ridge,0,15,,Firm,,"):
            book = evidence(header + row)
            offers.offers(book, header + row, "Ridge", facts=decision("incremental_npv"))
            self.assertIn("missing_value issue_date for candidate=Ridge", " ".join(book.diagnostics))

    def test_blank_physical_schedule_only_restricts_quoting_even_without_other_offer_facts(self):
        text = ("Option,Delta CAPEX [SEK],Delta OPEX [SEK/year],Quote ID,Issue date,Valid until,Quote status\n"
                "Cedar,,,,,,")
        book = evidence(text)
        owner = evidence("physical only", "mandate")
        owner.add(Token("E_Grid", "line:1"), "objective", "E_Grid", "approved", "project", owner.project, "project")
        offers.offers(book, text, None, facts=owner.facts)
        batch = domain.ExtractionBatch((owner.source, book.source), tuple(owner.facts), book.batch().diagnostics)
        holds = evidence_holds(batch, book.project)
        self.assertTrue(holds.prohibits("quote"))
        self.assertFalse(any(holds.prohibits(use) for use in ("launch", "compare", "construct", "recommend")))
        self.assertEqual(len(book.diagnostics), 1)
        self.assertNotIn("missing_value", book.diagnostics[0])
        self.assertTrue(all(issue.startswith("commercial:") and "candidate=Cedar" in issue for issue in book.diagnostics))
        self.assertFalse(any(fact.scope == "commercial" for fact in book.facts))

    def test_energy_only_retrofit_skips_empty_commercial_cells_not_physical_or_invalid_values(self):
        header = ("Option,Inverter,Capital cost [EUR],Annual OPEX [EUR/year],Offer status,Issue date,Valid until,"
                  "Quote ID,Degradation [%],OPEX escalation [%]\n")
        for model, amount, problem in (("Windrow", "", ""), ("", "", "missing equipment"),
                                       ("Windrow", "8 kWh", "incompatible_units"), ("Windrow", "pending", "incompatible_units")):
            text = header + "Ridge,Spring,0,80,,,,,,\n" + f"Cedar,{model},{amount},,,,,,,"
            book = evidence(text)
            offers.offers(book, text, "Ridge", facts=decision("E_Grid"))
            issues = " ".join(book.diagnostics)
            self.assertNotIn("missing_value", issues)
            self.assertNotIn("candidate=Ridge", issues)
            self.assertIn("candidate=Cedar", issues)
            if problem:
                self.assertIn(problem, issues)
            else:
                self.assertEqual([fact.normalized for fact in selected(book, "equipment")], ["Spring", "Windrow"])
                self.assertEqual(len(book.diagnostics), 1)
                self.assertTrue(issues.startswith("commercial:"))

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

    def test_tariff_correspondence_binds_direction_scope_and_only_explicit_remainder(self):
        text = ("Settlement terms\nProject: LakeWorks\n"
                "For account Brook-9 in calendar year 2034, settle on E_Grid and deduct nothing.\n"
                "Exports are credited at 120 CAD/MWh from 07:00 to 19:00, otherwise 65 CAD/MWh. "
                "Imports are charged at a flat rate of 15 CAD cents/kWh.")
        for variant in (text, text.replace("Exports are credited at", "The time-of-use export rate is")
                        .replace(". Imports are charged at a flat rate of", ", while the flat import rate is"),
                        text.replace("from 07:00 to 19:00", "between 07:00 and 19:00"),
                        text.replace("Exports are", "From 07:00 to 19:00, exports are").replace(" from 07:00 to 19:00", "")):
            book = self.parse(variant)
            self.assertFalse(book.diagnostics)
            self.assertEqual({fact.model_column: fact.normalized for fact in selected(book, "tariff")},
                             {"tariff:export:h7-19:CAD": .12, "tariff:export:h0-7:CAD": .065,
                              "tariff:export:h19-24:CAD": .065, "tariff:import:CAD": .15})
            self.assertFalse(list(offers.disputes(book.facts)))
            for field, value in (("settlement_boundary", "E_Grid"), ("settlement_deduction", "included")):
                term, = selected(book, field)
                self.assertEqual((term.normalized, term.model_column), (value, "account=Brook-9|period=2034"))
                self.assertIn("line:3:char:1", term.locator)
                self.assertIn("Brook-9", term.locator)
        for old, new, problem in (("07:00", "07:45", "invalid tariff hours"), ("120 CAD", "120 GBP", "currencies"),
                                  (", otherwise 65 CAD/MWh", "", "incomplete export"), ("15 CAD", "-15 CAD", "negative")):
            book = self.parse(text.replace(old, new))
            self.assertIn(problem, " ".join([*book.diagnostics, *offers.disputes(book.facts)]))

    def test_reversed_credit_and_debit_are_not_standard_tariffs(self):
        for verb in ("Imports are credited at", "Charge exports at", "Exports cost", "Credit imports at"):
            book = self.parse(f"Settlement terms\n{verb} 95 EUR/MWh.")
            self.assertFalse(selected(book, "tariff"))
            self.assertIn("line:2", " ".join(book.diagnostics))


class CertificateTests(unittest.TestCase):
    electrical = """Signed manufacturer electrical certificate
Project: LakeWorks
Issued 2033-04-05 by Harborside Modules.
At STC, module Tern-42 has Pmax 435 W, Voc 54 V, Vmp 41 V, Imp 10.6 A and Isc 11.2 A.
The design cell temperature range is -12 to 68 °C.
Inverter model Larch-2 has 3 independent MPPTs with 2 terminals per MPPT.
Each MPPT supports 26 A operating current and 39 A short-circuit current.
Each terminal has 14 A operating current and 20 A short-circuit current.
The MPPT voltage window is 190 to 790 V and the absolute maximum voltage is 960 V."""
    uncertainty = """Independent Uncertainty Statement
Project: LakeWorks
Issuer: Tidal Metrology
Signed by: Ana Holt
Issue date: 2034-02-04
Uncertainty basis: paired annual yield studies
Relative tolerance: 0.375%
Absolute tolerance: 450 Wh"""

    def read(self, text):
        book = evidence(text, "independent-report")
        equipment.certificate(book, sheets.labels(text))
        self.assertFalse({fact.field for fact in book.facts} & {"authorization", "candidate", "equipment"})
        return book

    def test_prose_electrical_ratings_preserve_model_condition_and_distinct_current_limits(self):
        book = self.read(self.electrical)
        self.assertFalse(book.diagnostics)
        modules = {(fact.field, fact.condition): fact.normalized for fact in book.facts if fact.model_column == "Tern-42"}
        self.assertEqual(modules, {("rated_power", "STC"): 435, ("open_circuit_voltage", "STC"): 54,
                                   ("operating_voltage", "STC"): 41, ("operating_current", "STC"): 10.6,
                                   ("short_circuit_current", "STC"): 11.2, ("cell_min_temperature", "declared"): -12,
                                   ("cell_max_temperature", "declared"): 68})
        inverter = {(fact.field, fact.scope): fact.normalized for fact in book.facts if fact.model_column == "Larch-2"}
        self.assertEqual(inverter, {("mppt_count", "inverter"): 3, ("terminal_count", "mppt"): 2,
                                    ("operating_current", "mppt"): 26, ("short_circuit_current", "mppt"): 39,
                                    ("terminal_current", "inverter"): 14, ("terminal_short_circuit", "inverter"): 20,
                                    ("mppt_min_voltage", "inverter"): 190, ("mppt_max_voltage", "inverter"): 790,
                                    ("absolute_voltage", "inverter"): 960})
        self.assertIn("Each terminal", selected(book, "terminal_current")[0].locator)
        self.assertTrue(all("Harborside Modules" in fact.locator for fact in book.facts))
        book.batch()

    def test_electrical_prose_cannot_sign_a_change_or_override_units_and_ranges(self):
        for old, new, field in (("At STC, ", "", "rated_power"), ("790 V", "140 V", "mppt_min_voltage"),
                                ("68 °C", "68 °F", "cell_max_temperature"), ("Voc 54 V", "Voc 54 A", "open_circuit_voltage")):
            with self.subTest(new=new):
                book = self.read(self.electrical.replace(old, new))
                self.assertTrue(book.diagnostics)
                self.assertFalse(selected(book, field))
                self.assertEqual(selected(book, "terminal_current")[0].normalized, 14)
        attempt = self.read(self.electrical + "\nAuthorized changes: replace all modules\nCandidate: Backup")
        self.assertTrue(all("unknown_material_clause" in issue for issue in attempt.diagnostics))
        self.assertEqual(len(attempt.diagnostics), 2)

    def test_signed_tolerance_variants_use_exact_project_wide_values_and_cited_basis(self):
        self.assertTrue({"uncertainty basis", "basis", "rationale", "relative tolerance", "absolute tolerance"}
                        <= equipment.CERTIFICATE_FIELDS)
        for title in ("Uncertainty Certificate", "Independent Uncertainty Statement", "Tie Tolerance Certificate",
                      "Decision Tolerance Record"):
            self.assertTrue(equipment.certificate_title(Token(title, "line:1")))
            for relative in ("0.375%", "0.00375 fraction", "0.00375"):
                text = self.uncertainty.replace("Independent Uncertainty Statement", title).replace("0.375%", relative)
                book = self.read(text)
                self.assertFalse(book.diagnostics)
                self.assertEqual([(fact.field, fact.normalized, fact.raw) for fact in book.facts],
                                 [("relative_tolerance", .00375, relative), ("absolute_tolerance", .45, "450 Wh")])
                for fact in book.batch().facts:
                    self.assertEqual((fact.condition, fact.scope, fact.applicability, fact.model_column),
                                     ("approved", "project", "LakeWorks", "project"))
                    for phrase in ("Ana Holt", "2034-02-04", "paired annual yield studies", title):
                        self.assertIn(phrase, fact.locator)

    def test_standalone_signed_prose_and_single_threshold_are_sufficient(self):
        text = ("Decision Tolerance Record for project LakeWorks\nSigned by Les Keene on 2032-11-27.\n"
                "Rationale: calibrated reference meter\nThe relative tolerance is 0.45% and the absolute tolerance is 0.012 MWh.")
        book = self.read(text)
        self.assertFalse(book.diagnostics)
        self.assertEqual([fact.normalized for fact in book.facts], [.0045, 12])
        issued = self.uncertainty.replace("Independent", "Signed Independent").replace("Signed by: Ana Holt\n", "")
        self.assertEqual(len(self.read(issued).facts), 2)
        for name, value in (("relative_tolerance", .00375), ("absolute_tolerance", .45)):
            lines = [line for line in self.uncertainty.splitlines()
                     if "tolerance:" not in line or line.lower().startswith(name.split("_")[0])]
            fact, = self.read("\n".join(lines)).facts
            self.assertEqual((fact.field, fact.normalized), (name, value))

    def test_independent_custodian_bare_labels_and_unit_inference(self):
        prefix = "Uncertainty Note\nProject: LakeWorks\nCustodian: Drift Standards\nUncertainty_basis: meter repeatability\n"
        cases = (("Uncertainty", "0.5%", "relative_tolerance", .005),
                 ("Uncertainty_pct", "0.5", "relative_tolerance", .005),
                 ("Uncertainty pct", "0.5", "relative_tolerance", .005),
                 ("Uncertainty percentage", "0.5%", "relative_tolerance", .005),
                 ("Tie uncertainty", "0.002 fraction", "relative_tolerance", .002),
                 ("Tie tolerance", "12 percent", "relative_tolerance", .12),
                 ("Uncertainty", "500 kWh", "absolute_tolerance", 500),
                 ("Tolerance", "0.025 MWh", "absolute_tolerance", 25),
                 ("Decision tolerance", "1300 Wh", "absolute_tolerance", 1.3))
        for label, raw, field, expected in cases:
            with self.subTest(label=label, raw=raw):
                book = self.read(prefix + f"{label}: {raw}")
                self.assertFalse(book.diagnostics)
                fact, = book.batch().facts
                self.assertEqual((fact.field, fact.normalized), (field, expected))
                self.assertEqual((fact.condition, fact.scope, fact.applicability, fact.model_column),
                                 ("approved", "project", "LakeWorks", "project"))
                self.assertIn("Drift Standards", fact.locator)
                self.assertIn("meter repeatability", fact.locator)
        for invalid in ("Uncertainty pct: 1 kWh", "Uncertainty percentage: 0.5 fraction", "Tolerance: 0.02",
                        "Uncertainty: -0.001%", "Uncertainty: 0 kWh", "Uncertainty: 8 kW", "Uncertainty pct: 101"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.read(prefix + invalid)

    def test_certificate_banners_and_named_attestations_do_not_borrow_scope_or_signature(self):
        self.assertTrue({"custodian", "certified by", "verified by", "tie uncertainty", "uncertainty pct",
                         "uncertainty percentage", "tolerance", "decision tolerance"} <= equipment.CERTIFICATE_FIELDS)
        for heading, signature in (("Uncertainty Report — Project: LakeWorks", "Certified by: Una Hall"),
                                   ("Decision Tolerance Declaration [LakeWorks]", "Verified by: Una Hall"),
                                   ("Independent Uncertainty Notice (LakeWorks)", "Custodian: Una Hall"),
                                   ("Tie Tolerance Note – LakeWorks", "Signed by: Una Hall"),
                                   ("Uncertainty Statement for project LakeWorks", "Certified by Una Hall on 2031-05-08")):
            self.assertTrue(equipment.certificate_title(Token(heading, "line:1")))
            text = f"{heading}\n{signature}\nBasis: meter drift\nTolerance: 0.35%"
            fact, = self.read(text).facts
            self.assertEqual((fact.field, fact.normalized), ("relative_tolerance", .0035))
            self.assertIn("Una Hall", fact.locator)
            with self.assertRaisesRegex(ValueError, "project_scope_mismatch"):
                self.read(text.replace("LakeWorks", "Elsewhere"))
        for role in ("Owner", "Utility", "Installer", "Manufacturer", "Vendor", "Supplier", "Not independent", "Unsigned"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.read(text.replace("Una Hall", role))

    def test_dates_optional_only_with_named_attestation_and_never_ignored(self):
        undated = self.uncertainty.replace("Issue date: 2034-02-04\n", "")
        self.assertEqual(len(self.read(undated).facts), 2)
        issuer_only = undated.replace("Signed by: Ana Holt\n", "").replace("Independent", "Signed Independent")
        with self.assertRaisesRegex(ValueError, "missing certificate issue date"):
            self.read(issuer_only)
        for suffix in ("Issue date: 2032-13-14", "Issue date: 2032-12-03\nDate issued: 2032-12-05",
                       "Signed on: 2032-12-03\nSignature date: 2032-12-06", "Status: unsigned"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                self.read(undated + "\n" + suffix)

    def test_invalid_independent_certificate_never_leaves_partial_approval(self):
        mutations = (("Signed by: Ana Holt\n", ""), ("Ana Holt", "TBD"), ("Independent", "Unsigned independent"),
                     ("Ana Holt", "not signed"), ("Ana Holt", "Anonymous"), ("Ana Holt", "Vendor"),
                     ("Independent", "Draft independent"), ("LakeWorks", "Other"), ("Project: LakeWorks\n", ""),
                     ("Issue date: 2034-02-04", "Issue date:"), ("2034-02-04", "2034-02-29"), ("0.375%", "-0.3%"),
                     ("0.375%", "0%"), ("0.375%", "1.01 fraction"), ("0.375%", "0.123456789012345678901%"),
                     ("450 Wh", "-1 kWh"), ("450 Wh", "0"), ("450 Wh", "45 kW"), ("paired annual yield studies", "none"),
                     ("Uncertainty basis: paired annual yield studies\n", ""), ("Tidal Metrology", "Project Owner"),
                     ("Relative tolerance: 0.375%\nAbsolute tolerance: 450 Wh", ""), ("450 Wh", "450 Wh\nCandidate: New"),
                     ("450 Wh", "450 Wh\nRelative tolerance: 1%"), ("450 Wh", "450 Wh\nStatus: withdrawn"))
        for old, new in mutations:
            with self.subTest(change=(old, new)):
                text = self.uncertainty.replace(old, new)
                book = evidence(text)
                with self.assertRaises(ValueError):
                    equipment.certificate(book, sheets.labels(text))
                self.assertEqual(book.facts, [])

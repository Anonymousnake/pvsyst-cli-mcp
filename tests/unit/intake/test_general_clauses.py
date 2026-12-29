"""Independent synthetic instruments and offers; no software launch or installed files."""

import json
from random import Random
import unittest

from pvsyst_auto.intake import authority, offers, survey
from pvsyst_auto.intake.packet import Document, inspect_documents
from pvsyst_auto.intake.sheets import labels
from pvsyst_auto.intake.tokens import Evidence, Token


class GeneralClauses(unittest.TestCase):
    def setUp(self):
        self.random = Random(873501)
        self.scope = f"Basin-{self.random.randrange(10000)}"
        self.project = f"Project: {self.scope}"

    def document(self, text, revision="unversioned"):
        name = f"q{self.random.getrandbits(64):016x}.txt"
        return Document(name, "text", revision, text.encode())

    def book(self, text, revision="B"):
        return Evidence(self.document(text, revision).source(self.scope), self.scope)

    def values(self, book):
        self.assertEqual(book.diagnostics, [])
        return {(fact.field, fact.model_column): fact.normalized for fact in book.facts}

    def test_dash_separates_labelled_banner_fields_but_not_names_or_ranges(self):
        for dash in (" – ", " — "):
            with self.subTest(dash=dash):
                site = f"West{dash}Annex"
                period = f"08:00{dash}17:00"
                banner = dash.join((f"Project reference: {self.scope}", "Revision: L", f"Site: {site}"))
                entries = list(labels(f"{banner}\nWindow: {period}"))
                self.assertEqual([(name, token.value) for name, token in entries],
                                 [("project", self.scope), ("revision", "L"), ("site", site), ("window", period)])
                self.assertIn(f"line:1:char:{banner.index('Revision') + 1}", entries[1][1].locator)

    def test_multi_clause_source_positions_restrictions_and_named_candidates(self):
        parts = [("", "Owner mandate"), ("project", self.scope), ("signed by", "Morgan Ferrin"),
                 ("", "Compare options Fir-3 and Slate_6"), ("", "Retain all wiring"),
                 ("locked fields", "module, inverter"), ("prohibitions", "No construction or quotation"),
                 ("", "Maximum 3 starts"), ("", "Maximize annual energy"), ("", "Use Fir-3 as the reference"),
                 ("absolute tolerance", "+/- 500 kWh"), ("relative tolerance", "0.6 %"),
                 ("", "Plane Opal is sensitivity only"), ("zero loss basis", "Compare even with zero clipping")]
        entries, text = [], ""
        for name, value in parts:
            if text:
                text += "; "
            token = Token(value, f"line:1:char:{len(text) + 1}")
            text += (name.title() + ": " if name else "") + value
            for normalize in (authority.clause, offers.clause, survey.clause):
                name, token = normalize(name, token)
            entries.append((name, token))
        book = self.book(text)
        authority.owner(book, entries, text)
        values = self.values(book)
        self.assertEqual(values["candidate", "candidate=Slate_6"], "Slate_6")
        self.assertEqual(values["reference_candidate", "project"], "Fir-3")
        self.assertEqual(values["objective", "project"], "E_Grid")
        self.assertEqual(values["absolute_tolerance", "project"], 500)
        self.assertEqual(values["relative_tolerance", "project"], .006)
        self.assertEqual(values["start_limit", "project"], 3)
        self.assertIn("zero clipping", values["zero_loss_comparison_basis", "project"])
        study, = [fact for fact in book.facts if fact.field == "study_only_authority"]
        self.assertEqual((study.applicability, study.condition), ("Opal", "study_only"))
        owner, = [fact for fact in book.facts if fact.field == "authorization"]
        self.assertIn("Retain all wiring", owner.raw)
        self.assertIn("Locked Fields: module, inverter", owner.raw)
        self.assertIn("No construction or quotation", owner.normalized)
        self.assertNotIn("Maximum", owner.normalized)
        self.assertIn("Morgan Ferrin", owner.locator)
        self.assertIn("line:1:char:", owner.locator)

    def test_finance_and_objective_units(self):
        for objective, expected in (("net present value", "incremental_npv"), ("incremental NPV", "incremental_npv"),
                                    ("first-year revenue", "year1_revenue"), ("annual E_Grid", "E_Grid")):
            tolerance = "± 0.4 MWh" if expected == "E_Grid" else "EUR 2500"
            text = (f"Issued owner directive\n{self.project}\nWe authorize comparison of options Red and Teal\n"
                    f"Objective: {objective}\nAt most 4 native simulations\nTolerance: {tolerance}\n"
                    "Valuation date: 2031-04-12\nStudy horizon: 19 years\nDiscount rate: 4.3 %\nAnnual degradation: 0.6 %/yr")
            book = self.book(text)
            authority.owner(book, tuple(labels(text)), text)
            values = self.values(book)
            self.assertEqual(values["objective", "project"], expected)
            self.assertEqual(values["absolute_tolerance", "project"], 400 if expected == "E_Grid" else 2500)
            if expected != "E_Grid":
                self.assertEqual(values["currency", "project"], "EUR")
            self.assertEqual(values["start_limit", "project"], 4)
            self.assertEqual(values["study_years", "project"], 19)
            self.assertEqual(values["discount_rate", "project"], .043)
            self.assertEqual(values["degradation", "project"], .006)
            self.assertEqual(values["valuation_date", "project"], "2031-04-12")

    def test_unsafe_instruments_do_not_create_approvals(self):
        for title, tail in (("Owner mandate", ""), ("Draft owner mandate", "Signed by: Jo"),
                            ("Signed owner mandate", "Status: revoked"), ("Owner instruction", "Signature: pending"),
                            ("Unsigned owner authorization", "Issued by: Unit"), ("Owner mandate", "Signed: no"),
                            ("Owner letter", "Signature: not provided"), ("Owner mandate", "Issued by: TBC")):
            self.assertEqual(authority.title_kind(Token(title, "line:1")), "authority")
            text = f"{title}\n{self.project}\nInstruction: Design new layout\n{tail}"
            book = self.book(text)
            with self.assertRaises(ValueError):
                authority.owner(book, tuple(labels(text)), text)
            self.assertEqual(book.facts, [])
        for bad in ("Absolute tolerance: EUR 19", "Start limit: four", "Independent comparison basis: not permitted",
                    "No native simulations", "Unknown restriction: emergency", "Study only planes: all"):
            text = f"Signed owner letter\n{self.project}\nInstruction: Design layout\nObjective: E_Grid\n{bad}"
            book = self.book(text)
            authority.owner(book, tuple(labels(text)), text)
            self.assertTrue(book.diagnostics, bad)
            self.assertFalse(any(fact.field == "zero_loss_comparison_basis" for fact in book.facts))

    def test_natural_finance_clauses_are_not_mistaken_for_actions(self):
        text = (f"Owner directive — signed by Taryn Voss\n{self.project}\nCompare Aspen and Onyx\nStudy period 22 years\n"
                "Study only for planes Yard and Delta\nObjective is annual energy\nTolerance +/- 500 kWh")
        book = self.book(text)
        authority.owner(book, tuple(labels(text)), text)
        values = self.values(book)
        self.assertEqual(values["study_years", "project"], 22)
        self.assertEqual(values["absolute_tolerance", "project"], 500)
        self.assertEqual(values["authorization", "project"], "Compare Aspen and Onyx")
        self.assertEqual({fact.normalized for fact in book.facts if fact.field == "candidate"}, {"Aspen", "Onyx"})
        self.assertEqual({fact.applicability for fact in book.facts if fact.field == "study_only_authority"}, {"Yard", "Delta"})

    def test_descriptive_headings_keep_instrument_proof_and_restrictions(self):
        code = f"MN-{self.random.randrange(100, 900)}"
        for title in ("Owner mandate — array alternatives", "Owner mandate - east addition", f"Owner mandate {code}",
                      "Owner directive for the east wing", "Owner instructions – feasibility comparison"):
            with self.subTest(title=title):
                text = (f"{title}\n{self.project}\nMandate ID: {code}\nSigned on: 2032-02-29\nSigned by: Casey Pell\n"
                        "Instruction: Compare proposed layouts; retain all circuits\nExport limit must remain locked\n"
                        "Controller setting must remain locked\nNo changes to the meter\nDo not change the inverter\nMaximum 3 starts")
                entries = tuple(labels(text))
                self.assertEqual(authority.title_kind(entries[0][1]), "authority")
                book = self.book(text)
                authority.owner(book, entries, text)
                operative = self.values(book)["authorization", "project"]
                self.assertIn("retain all circuits", operative)
                self.assertIn("Export limit must remain locked", operative)
                self.assertIn("Controller setting must remain locked", operative)
                self.assertIn("No changes to the meter", operative)
                self.assertIn("Do not change the inverter", operative)
                self.assertFalse(any(fact.field == "export_limit" for fact in book.facts))
                for fact in book.facts:
                    for source in (title, code, "2032-02-29", "Casey Pell"):
                        self.assertIn(source, fact.locator)

    def test_subject_or_code_is_not_proof_and_negative_declarations_win(self):
        for title, detail in (("Owner mandate — signed", ""), ("Owner mandate — generation study", "Status: approved"),
                              ("Owner mandate — array study", "Signatory: Rue"), ("Owner mandate", "Signed: 2032-04-02"),
                              ("Owner mandate XK-4", "Signed on: 2032-04-02"), ("Owner mandate — proposal only", "Signed by: Rue"),
                              ("Owner mandate — draft", "Signed by: Rue"), ("Signed owner mandate", "Status: unsigned"),
                              ("Signed owner mandate", "Signed by: Rue\nSigned by: Lane"),
                              ("Signed owner mandate", "Signed: no"), ("Issued owner letter", "Date: 2031-02-29"),
                              ("Signed owner letter", "Signed on: 2031-03-02\nSignature date: 2031-03-03")):
            with self.subTest(title=title, detail=detail):
                text = f"{title}\n{self.project}\n{detail}\nCompare options Fair and Ebb"
                entries = tuple(labels(text))
                self.assertEqual(authority.title_kind(entries[0][1]), "authority")
                book = self.book(text)
                with self.assertRaises(ValueError):
                    authority.owner(book, entries, text)
                self.assertEqual(book.facts, [])

    def test_descriptive_originals_reinspect_without_sharing_signatures(self):
        mandate = (f"Owner mandate — capacity comparison\n{self.project}\nMandate ID: KU-26\nDate: 2034-01-15\n"
                   "Signed by: Wynn Bay\nInstruction: Compare proposed layouts; retain the meter\nMaximum 3 starts")
        permit = (f"Grid connection permit – transformer works\n{self.project}\nPermit ID: PC-71\nIssued: 2034-01-14\n"
                  "Issued by: Alderline Distribution\nApproved AC: 82 kW\nNo export is allowed")
        originals = (self.document(mandate), self.document(permit))
        packet = inspect_documents(self.scope, originals)
        self.assertEqual(packet.batch.diagnostics, ())
        facts = {fact.field: fact for fact in packet.batch.facts}
        self.assertEqual(facts["authorization"].source_id, originals[0].name)
        self.assertEqual(facts["export_limit"].source_id, originals[1].name)
        self.assertEqual(facts["export_limit"].normalized, 0)
        self.assertEqual(inspect_documents(self.scope, packet.documents).evidence_id, packet.evidence_id)
        unissued = self.document(permit.replace("Issued by: Alderline Distribution\n", ""))
        blocked = inspect_documents(self.scope, (originals[0], unissued))
        self.assertTrue(blocked.batch.diagnostics)
        self.assertFalse(any(fact.field in {"approved_capacity", "export_limit"} for fact in blocked.batch.facts))

    def test_descriptive_utility_title_and_nonoperative_grid_units(self):
        header = f"Grid connection permit — feeder upgrade\n{self.project}\nPermit ID: VL-52\n"
        for zero in ("No export is permitted", "Zero-export is required", "No injection at the revenue meter"):
            text = (header + "Issue date: 2033-07-15\nIssued by: Clover Network\nApproved AC: 128 kW\n"
                    f"The controller setting is 41 kW\nApparent power limit: 0.16 MVA\n{zero}")
            entries = tuple(labels(text))
            self.assertEqual(authority.title_kind(entries[0][1]), "grid_permit")
            book = self.book(text)
            authority.permit(book, entries)
            self.assertEqual(self.values(book), {("export_limit", "project"): 0, ("approved_capacity", "project"): 128})
            for token in ("Clover Network", "VL-52", "2033-07-15", zero):
                self.assertIn(token, book.facts[-1].locator)
        for detail in ("Issued on: 2034-02-14", "Status: pending\nIssued by: Lin", "Issued by: Lin\nStatus: revoked",
                       "Issued by: Lin\nIssue date: 2035-04-31", "Issued by: Lin\nIssued by: Noor"):
            text = header + detail + "\nInjection limit: 12 kW"
            book = self.book(text)
            with self.assertRaises(ValueError):
                authority.permit(book, tuple(labels(text)))
            self.assertEqual(book.facts, [])
        for clause in ("Controller setting: 4 kVA", "Apparent power: 5 kW", "Controller setpoint: 12",
                       "Controller export setting: 1e400 W", "Apparent power limit: -4 VA"):
            text = header + "Issued by: Clover Network\n" + clause
            book = self.book(text)
            authority.permit(book, tuple(labels(text)))
            self.assertTrue(book.diagnostics, clause)
            self.assertEqual(book.facts, [])

    def permit(self, clauses, revision="B"):
        text = f"Grid permit\n{self.project}\nIssued by: Network West\nPermit ID: G-8\n{clauses}"
        book = self.book(text, revision)
        entries = tuple(labels(text))
        authority.permit(book, entries)
        return book, entries

    def test_permit_zero_and_partial_supersession_are_not_controller_or_owner_values(self):
        initial, entries = self.permit("Approved AC: 0.16 MW\nInjection cap: 124000 W\nController setting: 98 kW\nApparent power: 180 kVA")
        self.assertEqual(self.values(initial), {("approved_capacity", "project"): 160, ("export_limit", "project"): 124})
        update, next_entries = self.permit("Supersedes permit G-8 revision B\nNo export permitted", "C")
        token = Token("Unissued grid permit", "line:1")
        self.assertEqual(authority.title_kind(token), "grid_permit")
        with self.assertRaises(ValueError):
            authority.permit(update, (("", token), *next_entries[1:]))
        initial.add(Token("retain", "line:9"), "authorization", "retain", "approved", "project", self.scope, "project")
        update.add(Token("revise", "line:9"), "authorization", "revise", "approved", "project", self.scope, "project")
        authority.corrections([(update, next_entries), (initial, entries)])
        self.assertEqual(self.values(update)["export_limit", "project"], 0)
        self.assertEqual(self.values(initial), {("approved_capacity", "project"): 160, ("authorization", "project"): "retain"})
        with self.assertRaisesRegex(ValueError, "ambiguous superseded"):
            authority.corrections([(update, next_entries)])

    def test_permit_natural_phrasing_and_bad_units(self):
        book, entries = self.permit("The approved AC capacity is 83 kW\nActive injection at the revenue meter is capped at 62 kW")
        self.assertEqual(self.values(book), {("approved_capacity", "project"): 83, ("export_limit", "project"): 62})
        for invalid in ("Approved AC: 55 kVA", "Injection cap: 0", "Controller override: 99 kW", "Zero export: no"):
            book, entries = self.permit(invalid)
            self.assertTrue(book.diagnostics)
            self.assertEqual(book.facts, [])

    def test_equipment_declarations_have_no_inferred_inventory(self):
        for title, condition in (("Installed equipment schedule", "installed"), ("Proposed equipment schedule", "declared"),
                                 ("Equipment summary", "declared"), ("Installed equipment summary", "installed"),
                                 ("Proposed equipment summary", "declared"), ("Installed summary", "installed"),
                                 ("Proposed summary", "declared")):
            text = f"{title}\n{self.project}\nModule model: Bright Line 9\nInverter model: Line-28"
            entries = tuple(labels(text))
            self.assertTrue(survey.equipment_title(entries[0][1]))
            book = self.book(text)
            survey.equipment(book, entries)
            self.assertEqual(book.diagnostics, [])
            self.assertEqual([(item.field, item.scope, item.condition, item.normalized) for item in book.facts],
                             [("equipment", "module", condition, "Bright Line 9"), ("equipment", "inverter", condition, "Line-28")])
        text = f"Installed equipment\n{self.project}\nProposed module model: Haze"
        with self.assertRaisesRegex(ValueError, "contradictory"):
            survey.equipment(self.book(text), tuple(labels(text)))

    def geometry(self):
        text = (f"Plane survey\n{self.project}\nFamily: fixed ground\nPlane: Pond\nWidth: 46 m\nDepth: 60 m\n"
                "Elevation: 750 mm\nTilt: 21 deg\nAzimuth: -16 deg\nPitch: 4 m\nModule width: 1.1 m\n"
                "Module length: 2 m\nColumns: 9\nRows: 3\nWiring loss: 1.8 %\nMismatch: 0.5 %")
        book = self.book(text)
        survey.survey(book, tuple(labels(text)))
        self.assertEqual(book.diagnostics, [])
        return book.facts[0]

    def test_option_physical_cross_binding_and_citations(self):
        base = self.geometry()
        permit, entries = self.permit("Injection limit: 66 kW")
        text = ("Option,Plane,Tilt [deg],Azimuth [deg],Pitch [cm],Wiring loss [%],Mismatch [%],Export limit [W],CapEx [EUR]\n"
                "Fern,Pond,21,-16,400,1.8,0.5,66000,51000")
        book = self.book(text)
        facts = (base, *permit.facts)
        offers.offers(book, text, None, facts=facts)
        values = self.values(book)
        self.assertEqual(values["geometry", "candidate=Fern"], base.normalized)
        self.assertFalse(any(item.field == "export_limit" for item in book.facts))
        self.assertIn(base.source_id, book.facts[0].locator)
        for mutation in (text.replace(",21,", ",23,"), text.replace("Pond", "Other"), text.replace("66000", "65000")):
            rejected = self.book(mutation)
            offers.offers(rejected, mutation, None, facts=facts)
            self.assertTrue(rejected.diagnostics)
        proposal = text.replace(",21,", ",23,")
        instruction = (f"Signed owner mandate\n{self.project}\nInstruction: Compare proposed layouts\nOptions: Fern, Twig\n"
                       "Authorized changes: Fern replaces common geometry")
        owner = self.book(instruction)
        authority.owner(owner, tuple(labels(instruction)), instruction)
        replacement = self.book(proposal)
        offers.offers(replacement, proposal, None, facts=(*facts, *owner.facts))
        field = json.loads(self.values(replacement)["geometry", "candidate=Fern"])
        self.assertEqual((field["tilt_deg"], field["pitch_m"], field["mismatch"]), (23.0, 4.0, .005))
        self.assertIn(owner.source.source_id, replacement.facts[0].locator)
        self.assertEqual(json.loads(base.normalized)["tilt_deg"], 21)
        restricted = instruction + "\nLocked fields: tilt, pitch"
        locked = self.book(restricted)
        authority.owner(locked, tuple(labels(restricted)), restricted)
        blocked = self.book(proposal)
        offers.offers(blocked, proposal, None, facts=(*facts, *locked.facts))
        self.assertTrue(any("conflicts with survey" in issue for issue in blocked.diagnostics))
        self.assertFalse(any(item.field == "geometry" for item in blocked.facts))

    def test_invoice_bands_and_boundary_do_not_use_totals(self):
        for boundary in ("E_Grid", "EOutInv"):
            text = (f"Electricity invoice\n{self.project}\nAccount ID: Bay-6\nBilling period: 2032\nSettlement channel: {boundary}\n"
                    "Deductions: already included\nExport unit rate: 45 EUR/MWh\nImport unit price: EUR 0.17 per kWh\n"
                    "Export rate: 08:00-18:00 0.09 EUR/kWh\nInvoice total: 725 EUR\nAmount due: 716 EUR")
            self.assertTrue(offers.settlement_title(Token("Electricity invoice", "line:1")))
            book = self.book(text)
            offers.terms(book, tuple(labels(text)))
            self.assertEqual(self.values(book), {("tariff", "tariff:export:EUR"): .045, ("tariff", "tariff:import:EUR"): .17,
                                                ("tariff", "tariff:export:h8-18:EUR"): .09,
                                                ("settlement_boundary", "account=Bay-6|period=2032"): boundary,
                                                ("settlement_deduction", "account=Bay-6|period=2032"): "included"})
            self.assertEqual(len(book.facts), 5)
        for bad in ("Bill total: EUR 1280", "Export rate: 1600 EUR", "Import rate: 02:30-12:00 0.12 EUR/kWh", "Settlement boundary: E_Grid",
                    "Rate: 0.13 EUR/kWh", "Export unit price: 10 EUR/kW", "Settlement inclusion: uncertain"):
            text = f"Utility invoice\n{self.project}\n{bad}"
            book = self.book(text)
            offers.terms(book, tuple(labels(text)))
            self.assertTrue(book.diagnostics, bad)
            self.assertEqual(book.facts, [])

    def test_shuffled_offer_columns_preserve_validity_currency_and_signed_delta(self):
        for state in ("firm", "binding", "indicative", "disputed", "expired"):
            cells = [("Option", "Coral"), ("Reference", "Dune"), ("CapEx [EUR]", "43120"), ("Delta CapEx [EUR]", "-880"),
                     ("Annual OpEx [EUR/yr]", "420"), ("Status", state), ("Offer date", "2030-02-04"),
                     ("Valid through", "2030-07-01"), ("Inverter model", "Birch-88")]
            self.random.shuffle(cells)
            separator = self.random.choice((",", "\t", ";", "|"))
            text = "\n".join(separator.join(row) for row in zip(*cells))
            book = self.book(text)
            offers.offers(book, text, "Dune")
            values = self.values(book)
            expected = {"offer_status": "firm" if state == "binding" else state, "currency": "EUR", "equipment": "Birch-88",
                        "incremental_cost": -880, "capital_cost": 43120, "annual_opex": 420, "issue_date": "2030-02-04",
                        "valid_until": "2030-07-01"}
            self.assertEqual(values, {(field, "candidate=Coral"): value for field, value in expected.items()})
        text = "Option,Delta,Status,Valid until,Export limit [kW],Unknown\nStone,200 EUR,not binding,2030-02-30,0,4"
        book = self.book(text)
        offers.offers(book, text, None)
        self.assertEqual(len(book.diagnostics), 5)
        self.assertEqual(book.facts, [])

    def test_invoice_window_is_cited_and_totals_never_fill_a_missing_direction(self):
        text = (f"Utility invoice\n{self.project}\nTOU window: 07:00-13:00\nInvoice total: EUR 3110\n"
                "Export total: 774 EUR\nImport unit rate: 149 EUR/MWh")
        book = self.book(text)
        offers.terms(book, tuple(labels(text)))
        self.assertEqual(self.values(book), {("tariff", "tariff:import:h7-13:EUR"): .149})
        self.assertIn("07:00-13:00", book.facts[0].locator)
        for mutation in (text.replace("07:00", "07:30"), text.replace("13:00", "07:00"),
                         text.replace("149 EUR/MWh", "149 EUR"), text.replace("149 EUR/MWh", "08:00-11:00 149 EUR/MWh")):
            book = self.book(mutation)
            offers.terms(book, tuple(labels(mutation)))
            self.assertTrue(book.diagnostics)
            self.assertEqual(book.facts, [])

    def test_invoice_window_table_and_original_source_reinspection(self):
        table = ("Tariff schedule\nAccount: Hill-2\nPeriod: 2033\nSettlement boundary: E_Grid\nDeductions: included\n"
                 "Month,Window,Export unit rate [EUR/MWh],Import unit rate [EUR/kWh]\n"
                 "4,09:00-14:00,0,0.18\n4,14:00-19:00,84,0.23")
        owner = f"Signed owner mandate\n{self.project}\nInstruction: Compare layouts\nCandidates: Elm, Vine\nMaximum 3 starts"
        documents = (self.document(table), self.document(owner))
        inspection = inspect_documents(self.scope, documents)
        self.assertEqual(inspection.batch.diagnostics, ())
        prices = {item.model_column: item.normalized for item in inspection.batch.facts if item.field == "tariff"}
        self.assertEqual(prices["tariff:export:m4:h9-14:EUR"], 0)
        self.assertEqual(prices["tariff:import:m4:h14-19:EUR"], .23)
        terms = {item.field: item.normalized for item in inspection.batch.facts if item.model_column == "account=Hill-2|period=2033"}
        self.assertEqual(terms, {"settlement_boundary": "E_Grid", "settlement_deduction": "included"})
        repeated = inspect_documents(self.scope, tuple(reversed(inspection.documents)))
        self.assertEqual(repeated.evidence_id, inspection.evidence_id)
        self.assertEqual({item.data for item in inspection.documents}, {item.data for item in documents})

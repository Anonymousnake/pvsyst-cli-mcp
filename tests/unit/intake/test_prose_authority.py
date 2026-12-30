"""Synthetic correspondence, with source-local proof and independent grid measurements."""

import unittest
from unittest.mock import patch

from pvsyst_auto.intake import authority, sheets
from pvsyst_auto.intake.packet import Document, inspect_documents
from pvsyst_auto.intake.sheets import labels
from pvsyst_auto.intake.tokens import Evidence, Token


class ProseAuthority(unittest.TestCase):
    scope = "Juniper-27"
    mandate = """Owner mandate — Juniper-27
Issued 2037-04-01 by Arbor Owner. Signed by Nina Vale on 2037-04-02.
Reconstruct the as-built array. Compare base (existing strings), add_unit (add a second inverter), and trim (disconnect group C).
At most three native simulations. Retain the surveyed footprint and all wiring. Last year the site delivered 0.42 GWh.

Rank by incremental NPV relative to base. Value as of 2037-06-01 over 18 years, discount rate 6%, degradation 0.2%, tariff escalation 0.8%, and OPEX escalation 1.5%.
Use a relative tolerance of 0.3% and absolute tolerance of GBP 170."""
    utility = """Utility permit WK-73 (Juniper-27) revision D
Issued 2035-03-01 by Eider Utility. Signed by Lea Neve on 2035-03-02.
The approved AC capacity is 118 kW, and active injection at revenue meter Dock9 is limited to 56 kW.
Apparent power is 120 kVA and inverter terminal output is 99 kW. Effective from 2035-04-01 through 2036-08-30."""
    controls = """Commissioning report for project Juniper-27
Issuer: River Installer. Signed by Nico Finch on 2035-03-21.
Both commissioned export controllers RXA and RXB are saved at 64 kW at revenue meter Dock9.
Effective from 2035-04-01 through 2036-08-30."""
    correction = """Utility permit WK-73 [Juniper-27] revision E
Issued 2035-03-15 by Eider Utility. Signed by Pia Day on 2035-03-16.
This letter supersedes permit WK-73 revision D for export limit only.
At revenue meter Dock9, active export shall not exceed 64000 W.
Effective from 2035-04-01 through 2036-08-30."""

    def packet(self, *letters):
        documents = tuple(Document(f"letter-{index}.txt", "text", "unversioned", text.encode())
                          for index, text in enumerate(letters))
        return inspect_documents(self.scope, documents)

    def read_owner(self, text):
        source = Document("correspondence.txt", "authority", "D", text.encode()).source(self.scope)
        book = Evidence(source, self.scope)
        authority.owner(book, tuple(labels(text)), text)
        return book

    def test_identifier_suffixes_are_not_electrical_measurements(self):
        for code in ("Flint-e834f5a", "Flint-17a", "Alder-c03f5a", "RM-01A", "UTL-2026-5A", "Option-1A",
                     "Section-2A", "P17A", "North-8V", "Basin-20mA", "Grid.11kV", "Dock.50Hz"):
            with self.subTest(code=code):
                self.assertIsNone(authority.HAZARD.search(code))
                token = Token(f"Retain {code} unchanged", "line:4")
                self.assertEqual(authority.clause("instruction", token), ("instruction", token))

    def test_named_identifiers_preserve_the_original_instruction(self):
        for text in ("Revise project Flint-17a tilt to 24 deg", "Revise project 17a tilt to 24 deg",
                     "Revise project Flint-e834f5a pitch to 10 m", "For project Flint-e834f5a compare Option 1A and Option 2A",
                     "Under permit UTL-5A we approve 120 kW at meter RM-2A", "Section 2A is study-only",
                     "Compare candidate 1A and alternative 2A on plane 3A", "Use permit 5A revision 4A and approval 2A rev. 3A"):
            with self.subTest(text=text):
                token = Token(text, "line:4")
                self.assertEqual(authority.clause("instruction", token), ("instruction", token))
                self.assertNotEqual(authority.clause("", token)[0], "unrecognized safety clause")

    def test_standalone_measurements_and_safety_conditions_still_block(self):
        for condition in ("7.3 A", ".5 A", "5a", "8 V", "20mA", "11 kV", "50 Hz", "-10 °C", "45°C", "> 100", "< 50",
                          "≤ 30", "≥ 20", "interlock", "overcurrent", "derating", "project overvoltage"):
            with self.subTest(condition=condition):
                self.assertIsNotNone(authority.HAZARD.search(condition))
                token = Token(f"Revise project Flint-17a tilt to 24 deg subject to {condition}", "line:4")
                self.assertEqual(authority.clause("instruction", token), ("unrecognized safety clause", token))
        for text in ("Option 1A shall not exceed 7.3 A", "project overvoltage", "project 8 V", "Option 7.3 A",
                     "Under permit UTL-5A we approve 120 kW at meter RM-2A subject to 5a"):
            with self.subTest(text=text):
                token = Token(text, "line:4")
                self.assertEqual(authority.clause("", token), ("unrecognized safety clause", token))

    def test_mandate_preserves_instructions_and_binds_financial_terms(self):
        packet = self.packet(self.mandate)
        self.assertEqual(packet.batch.diagnostics, ())
        values = {fact.field: fact.normalized for fact in packet.batch.facts}
        expected = {"start_limit": 3, "objective": "incremental_npv", "reference_candidate": "base",
                    "valuation_date": "2037-06-01", "study_years": 18, "discount_rate": .06, "degradation": .002,
                    "tariff_escalation": .008, "opex_escalation": .015, "relative_tolerance": .003,
                    "absolute_tolerance": 170, "currency": "GBP"}
        self.assertEqual({name: values[name] for name in expected}, expected)
        self.assertEqual({fact.normalized for fact in packet.batch.facts if fact.field == "candidate"},
                         {"base", "add_unit", "trim"})
        for phrase in ("as-built", "add a second inverter", "disconnect group C", "Retain the surveyed footprint",
                       "Last year the site delivered 0.42 GWh"):
            self.assertIn(phrase, values["authorization"])
        for fact in packet.batch.facts:
            for proof in ("Nina Vale", "Arbor Owner", "2037-04-01", "2037-04-02", "Juniper-27"):
                self.assertIn(proof, fact.locator)
        self.assertEqual(inspect_documents(self.scope, packet.documents).evidence_id, packet.evidence_id)

    def test_design_layout_inline_definitions_and_cited_external_tolerance(self):
        text = """Signed owner study mandate [Juniper-27]
Design a new array. The layout has eight rows, two-up and 32 across.
Evaluate base, wider (pitch 5.7 m), and flatter (tilt 12 degrees). Keep the fence and routes unchanged.
Optimize for energy only. Apply the separate signed uncertainty certificate. Two native starts per study."""
        book = self.read_owner(text)
        self.assertEqual(book.diagnostics, [])
        values = {fact.field: fact.normalized for fact in book.facts}
        self.assertEqual((values["objective"], values["start_limit"], values["reference_candidate"]), ("E_Grid", 2, "base"))
        self.assertNotIn("relative_tolerance", values)
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == "candidate"], ["base", "wider", "flatter"])
        for phrase in ("Design a new array", "eight rows", "pitch 5.7 m", "tilt 12 degrees", "Keep the fence"):
            self.assertIn(phrase, values["authorization"])

    def test_disclosed_metrics_are_not_ranking_instructions(self):
        heading = "Signed owner study mandate (Juniper-27)\n"
        for text in ("Historical annual grid energy delivery was 185 MWh; evaluate retain versus replace by incremental NPV.",
                     "Compare annual grid energy, first-year revenue, and incremental NPV; rank options by incremental NPV.",
                     "Compare retain versus replace. Report first-year revenue and annual grid energy.\nObjective: incremental NPV",
                     "Compare retain versus replace. This is not an energy-only study. Rank by incremental NPV.",
                     "Compare retain and replace on incremental NPV and disclose first-year revenue."):
            with self.subTest(text=text):
                packet = self.packet(heading + text)
                self.assertEqual(packet.batch.diagnostics, ())
                objectives = [fact for fact in packet.batch.facts if fact.field == "objective"]
                self.assertEqual([fact.normalized for fact in objectives], ["incremental_npv"])
                self.assertNotIn("Historical annual", objectives[0].locator)
        incidental = self.read_owner(heading + "Compare retain and replace. Historical annual grid energy delivery was 185 MWh.")
        self.assertEqual(incidental.diagnostics, [])
        self.assertNotIn("objective", {fact.field for fact in incidental.facts})
        with self.assertRaisesRegex(ValueError, "conflicting objective"):
            self.read_owner(heading + "Compare retain and replace. Rank by E_Grid.\nObjective: incremental NPV")

    def test_only_explicit_ranking_cues_select_the_metric(self):
        heading = "Signed owner study mandate (Juniper-27)\nCompare strand and slate. "
        for wording, expected in (("Select by annual grid energy", "E_Grid"), ("Optimise for E_Grid", "E_Grid"),
                                  ("The criterion is first-year revenue", "year1_revenue"),
                                  ("This is an energy-only comparison", "E_Grid"),
                                  ("Evaluate strand and slate on incremental NPV", "incremental_npv"),
                                  ("Our objective is to maximize first-year revenue", "year1_revenue")):
            with self.subTest(wording=wording):
                book = self.read_owner(heading + wording + ".")
                self.assertEqual(book.diagnostics, [])
                self.assertEqual([fact.normalized for fact in book.facts if fact.field == "objective"], [expected])

    def test_historical_age_and_warranty_do_not_set_study_years(self):
        for text in ("After 4 years of historical delivery, evaluate retain versus replace over a 15-year NPV horizon.",
                     "Evaluate retain versus replace with a 9-year warranty over 15 years.",
                     "Compare retain and replace. Our analysis period is 15 years with a 9-year warranty.",
                     "Compare retain and replace. Historical annual grid energy over 4 years was 192 MWh. Use a 15-year horizon.",
                     "Compare retain and replace. Warranty coverage over 4 years is available. The financial horizon is 15 years.",
                     "Compare retain and replace. Delivery over 4 years of history informs the 15-year cash-flow study."):
            with self.subTest(text=text):
                book = self.read_owner("Signed owner decision [Juniper-27]\n" + text)
                self.assertEqual(book.diagnostics, [])
                self.assertEqual([fact.normalized for fact in book.facts if fact.field == "study_years"], [15])
        book = self.read_owner("Signed owner decision [Juniper-27]\nEvaluate retain versus replace by NPV after 4 years of service.")
        self.assertNotIn("study_years", {fact.field for fact in book.facts})

    def test_descriptive_proposal_and_specific_use_holds_do_not_revoke_the_study(self):
        text = """Signed owner mandate for project Juniper-27
This mandate authorizes comparison of the requested tilt changes.
No vendor proposal is required for this energy-only study.
We permit sensitivity analysis only for section North.
Do not authorize construction, recommendation, or quotation pending the structural survey."""
        for description in ("requested", "proposed"):
            packet = self.packet(text.replace("requested", description))
            self.assertEqual(packet.batch.diagnostics, ())
            values = {fact.field: fact.normalized for fact in packet.batch.facts}
            self.assertEqual(values["objective"], "E_Grid")
            self.assertIn(description + " tilt changes", values["authorization"])
            self.assertIn("Do not authorize construction", values["authorization"])
            self.assertIn("study_only_authority", values)
            self.assertEqual(list(authority.replacements(packet.batch.facts)), [])
        for condition in ("for this study", "pending owner approval", "subject to utility consent"):
            packet = self.packet(text.replace("pending the structural survey", condition))
            self.assertEqual(packet.batch.diagnostics, ())
            self.assertIn("study_only_authority", {fact.field for fact in packet.batch.facts})

    def test_real_requests_and_study_level_denials_still_block(self):
        header = "Signed owner mandate [Juniper-27]\nCompare retain and replace. "
        for text in ("We request approval to compare.", "Seek authorization for the study.", "Apply for owner consent.",
                     "We propose a comparison.", "This is a proposal to compare two layouts.",
                     "This letter is a request for owner consent.", "The comparison is subject to utility approval.",
                     "Do not authorize simulation.", "Do not authorize comparison or quotation.",
                     "Do not authorize this study.", "We do not permit construction or simulation."):
            with self.subTest(text=text):
                packet = self.packet(header + text)
                self.assertTrue(packet.batch.diagnostics)
                self.assertNotIn("authorization", {fact.field for fact in packet.batch.facts})
        unsigned = self.packet(header.removeprefix("Signed ") + "The vendor proposal is attached.")
        self.assertIn("unsigned", str(unsigned.batch.diagnostics))
        self.assertNotIn("authorization", {fact.field for fact in unsigned.batch.facts})

    def test_against_reference_split_budgets_and_document_review(self):
        heading = "Signed owner decision\nFor project Juniper-27, we authorize "
        text = heading + "a revision. Compare Fir against Birch. Rank by year-one revenue. Two starts per study, four total."
        book = self.read_owner(text)
        self.assertEqual(book.diagnostics, [])
        values = {fact.field: fact.normalized for fact in book.facts}
        self.assertEqual((values["reference_candidate"], values["objective"], values["start_limit"]),
                         ("Birch", "year1_revenue", 4))
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == "candidate"], ["Fir", "Birch"])
        for wording in ("document review only; no native starts.", "an as-built review. Zero starts."):
            review = self.packet(heading + wording)
            self.assertEqual(review.batch.diagnostics, ())
            self.assertEqual([fact.normalized for fact in review.batch.facts if fact.field == "start_limit"], [0])

    def test_wrapped_options_and_heading_purpose_preserve_the_change_scope(self):
        text = """Signed owner design mandate [Juniper-27]
Compare original (unchanged layout),
meadow (add an inverter), and strand (disconnect group X).
Use the retained baseline original as reference. Objective: energy-only (E_Grid). Allow ten native starts."""
        book = self.read_owner(text)
        self.assertEqual(book.diagnostics, [])
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == "candidate"], ["original", "meadow", "strand"])
        values = {fact.field: fact.normalized for fact in book.facts}
        self.assertEqual((values["reference_candidate"], values["objective"], values["start_limit"]), ("original", "E_Grid", 10))
        self.assertIn("design", values["authorization"])
        self.assertIn("disconnect group X", values["authorization"])
        self.assertIn("line:3:", next(fact.locator for fact in book.facts if fact.field == "candidate"))

    def test_separate_memo_sentences_require_comparison_permission(self):
        text = """Signed owner revision memo (Juniper-27)
We authorize the allocation comparison for maintenance planning.
This applies even when observed IL_Pmax is zero. This is not a claim of recovered loss."""
        book = self.read_owner(text)
        self.assertEqual(book.diagnostics, [])
        basis, = book.facts
        self.assertEqual(basis.field, "zero_loss_comparison_basis")
        self.assertIn("line:2:", basis.locator)
        self.assertIn("line:3:", basis.locator)
        blocked = self.read_owner(text.replace("We authorize the allocation comparison for maintenance planning.", ""))
        self.assertTrue(blocked.diagnostics)
        self.assertEqual(blocked.facts, [])

    def test_signed_metadata_and_wrong_role_are_not_authorization(self):
        header = "Owner mandate (Juniper-27)\nSigned by Nina Vale on 2037-04-02.\n"
        instruction = "Compare Iris against Dune."
        for text in (header + "Issue date: 2037-04-02", header + "We request approval to compare Iris against Dune.",
                     header.replace("Nina Vale", "Drain Utility") + instruction, header.replace("Juniper-27", "Other") + instruction,
                     header.replace(" (Juniper-27)", "") + instruction, "Draft " + header + instruction,
                     "Owner mandate [Juniper-27]\nSigned on 2037-04-02.\n" + instruction,
                     header + "Project: Different\n" + instruction):
            with self.subTest(text=text):
                packet = self.packet(text)
                self.assertTrue(packet.batch.diagnostics)
                self.assertNotIn("authorization", {fact.field for fact in packet.batch.facts})

    def test_safety_mutations_remain_located_even_inside_a_known_instruction(self):
        for hazard in ("Unclassified interlock current shall not exceed 7.3 A.", "Never bypass the cutout.",
                       "Keep wiring unchanged but suspend work on an overvoltage trip.", "Hazard: exposed bus."):
            with self.subTest(hazard=hazard):
                packet = self.packet(self.mandate + "\n" + hazard)
                diagnostic = " ".join(packet.batch.diagnostics)
                self.assertIn("unknown_material_clause", diagnostic)
                self.assertIn("letter-0.txt", diagnostic)
                self.assertIn("line:8:", diagnostic)

    def test_positive_permission_and_separate_holds(self):
        text = """Signed owner mandate for project Juniper-27
Design a new roof array. Compare base and south.
We permit sensitivity analysis only for section North. Recommendation, construction and quotation are prohibited."""
        for scope, subject in (("section North", "North"), ("the entire study", self.scope)):
            packet = self.packet(text.replace("section North", scope))
            self.assertEqual(packet.batch.diagnostics, ())
            permit, = (fact for fact in packet.batch.facts if fact.field == "study_only_authority")
            self.assertEqual((permit.condition, permit.applicability), ("study_only", subject))
            instruction, = (fact for fact in packet.batch.facts if fact.field == "authorization")
            self.assertIn("Recommendation, construction and quotation are prohibited", instruction.normalized)

    def test_independent_basis_never_replaces_owner_or_licenses_recovery(self):
        memo = """Signed allocation memo for project Juniper-27
We authorize comparison even if observed IL_Imax is zero for maintenance planning.
Do not claim recovered loss."""
        for text in (memo, memo.replace("allocation memo", "owner revision memo").replace("IL_Imax", "IL_Pmax")):
            packet = self.packet(self.mandate, text)
            self.assertEqual(packet.batch.diagnostics, ())
            basis, = (fact for fact in packet.batch.facts if fact.field == "zero_loss_comparison_basis")
            self.assertEqual(basis.source_id, "letter-1.txt")
            self.assertEqual(sum(fact.field == "authorization" for fact in packet.batch.facts), 1)
        inline = self.read_owner(memo.replace("allocation memo", "owner mandate"))
        self.assertEqual({fact.field for fact in inline.facts}, {"authorization", "zero_loss_comparison_basis"})
        for invalid in (memo.replace("Do not claim", "We claim"), memo.replace("Signed ", ""),
                        memo.replace("authorize", "do not authorize"), memo.replace("Juniper-27", "Other")):
            packet = self.packet(invalid)
            self.assertTrue(packet.batch.diagnostics)
            self.assertNotIn("zero_loss_comparison_basis", {fact.field for fact in packet.batch.facts})

    def test_distinct_controls_and_revenue_point_not_terminal_power(self):
        packet = self.packet(self.utility, self.controls)
        self.assertEqual(packet.batch.diagnostics, ())
        facts = packet.batch.facts
        controls = [fact for fact in facts if fact.field == "controller_limit"]
        self.assertEqual([fact.normalized for fact in controls], [64, 64])
        self.assertEqual(len({fact.fact_id for fact in controls}), 2)
        for name, fact in zip(("RXA", "RXB"), controls):
            self.assertIn("controller " + name, fact.locator)
            self.assertIn("Nico Finch", fact.locator)
        self.assertEqual([fact.normalized for fact in facts if fact.field == "export_limit"], [56])
        self.assertEqual([fact.normalized for fact in facts if fact.field == "approved_capacity"], [118])
        conflict, = authority.grid_conflicts(facts)
        self.assertEqual(len(conflict.candidate_ids), 3)
        self.assertIn("Dock9", conflict.remedy)
        self.assertNotIn("grid_authority", {issue.code for issue in self.packet(self.utility, self.controls.replace("Dock9", "Other")).conflicts})

    def test_zero_export_and_claim_specific_substitution(self):
        zero = self.utility.replace("active injection at revenue meter Dock9 is limited to 56 kW", "active export at revenue meter Dock9 is limited to zero")
        packet = self.packet(zero)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual([fact.normalized for fact in packet.batch.facts if fact.field == "export_limit"], [0])
        for prior in ((), (self.utility,)):
            packet = self.packet(self.correction, self.controls, *prior)
            self.assertEqual(packet.batch.diagnostics, ())
            self.assertFalse(list(authority.grid_conflicts(packet.batch.facts)))
            self.assertEqual([fact.normalized for fact in packet.batch.facts if fact.field == "export_limit"], [64])
            self.assertEqual(sum(fact.field == "approved_capacity" for fact in packet.batch.facts), len(prior))
            self.assertEqual(sum(fact.field == "controller_limit" for fact in packet.batch.facts), 2)

    def test_prose_project_and_negative_or_unrelated_approval(self):
        text = """Signed utility decision
For project Juniper-27, the utility approves 0.136 MW of AC capacity.
At POI Park8, active injection is limited to 71 kW."""
        packet = self.packet(text)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual({fact.field: fact.normalized for fact in packet.batch.facts},
                         {"approved_capacity": 136, "export_limit": 71})
        for change in (text.replace("Juniper-27", "Different"), text.replace("limited to", "not limited to")):
            packet = self.packet(change)
            self.assertTrue(packet.batch.diagnostics)
            self.assertNotIn("export_limit", {fact.field for fact in packet.batch.facts})

    def test_invalid_corrections_never_erase_the_original(self):
        for old, new in (("Eider Utility", "Rival Utility"), (self.scope, "Unrelated"), ("2035-03-15", "2034-12-31"),
                         ("Dock9", "Second"), ("revision D", "revision Q"), ("Utility permit", "Draft utility permit")):
            with self.subTest(change=new):
                packet = self.packet(self.utility, self.controls, self.correction.replace(old, new))
                self.assertTrue(packet.batch.diagnostics)
                self.assertIn(56, [fact.normalized for fact in packet.batch.facts if fact.field == "export_limit"])
                self.assertIn("grid_authority", {issue.code for issue in packet.conflicts})

    def test_natural_permit_references_with_and_without_the_previous_letter(self):
        prior = self.utility.replace("WK-73", "P-100").replace("revision D", "revision 1").replace("2035-03-01", "2025-11-18")
        for citation in ("the earlier permit P-100 dated 2025-11-18", "prior utility approval P-100 (rev 1)",
                         "permit P-100, rev. 1, for export limit only"):
            update = self.correction.replace("permit WK-73 revision D for export limit only", citation)
            for original in ((), (prior,)):
                with self.subTest(citation=citation, prior=bool(original)):
                    packet = self.packet(update, self.controls, *original)
                    self.assertEqual(packet.batch.diagnostics, ())
                    facts = packet.batch.facts
                    self.assertFalse(list(authority.grid_conflicts(facts)))
                    limit, = (fact for fact in facts if fact.field == "export_limit")
                    self.assertEqual(limit.normalized, 64)
                    self.assertIn("P-100", limit.locator)
                    self.assertEqual(sum(fact.field == "approved_capacity" for fact in facts), len(original))

    def test_dated_reference_identifies_the_prior_issue_and_cannot_regress(self):
        update = self.correction.replace("permit WK-73 revision D", "the earlier permit WK-73 dated 2035-03-01")
        for prior in ((), (self.utility,)):
            packet = self.packet(update, *prior)
            self.assertEqual(packet.batch.diagnostics, ())
            self.assertEqual([fact.normalized for fact in packet.batch.facts if fact.field == "export_limit"], [64])
        for date, originals in (("2035-03-02", (self.utility,)), ("2035-03-19", ()), ("2035-02-30", ())):
            packet = self.packet(update.replace("2035-03-01", date), *originals)
            self.assertIn("grid corrections", str(packet.batch.diagnostics))
            if originals:
                self.assertIn(56, [fact.normalized for fact in packet.batch.facts if fact.field == "export_limit"])

    def test_banner_scope_with_and_without_shared_project_mentions(self):
        owner = "Owner Study Mandate — Cedar Mesa (CM4012)\nSigned by Iris Dale. Compare lake and river."
        grid = "Utility Connection Permit — CM4012\nSigned by River Utility. Export limit: 31 kW"
        documents = tuple(Document(f"source-{index}.txt", "text", "unversioned", text.encode())
                          for index, text in enumerate((owner, grid)))
        for helper in (None, lambda text: (Token("CM4012", "line:1"),) if "CM4012" in text else ()):
            with patch.object(sheets, "project_mentions", helper, create=True):
                packet = inspect_documents("CM4012", documents)
                self.assertEqual(packet.batch.diagnostics, ())
                self.assertEqual({fact.field for fact in packet.batch.facts}, {"authorization", "candidate", "export_limit"})
                self.assertIn("project_scope_mismatch", str(inspect_documents("CM4013", documents).batch.diagnostics))
        with patch.object(sheets, "project_mentions", return_value=(Token("CM4013", "line:1"),), create=True):
            self.assertIn("project_scope_mismatch", str(inspect_documents("CM4012", documents).batch.diagnostics))

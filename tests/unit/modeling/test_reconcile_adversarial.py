"""Adversarial reconciliation of independently cited synthetic project documents."""

from dataclasses import replace
from hashlib import sha256
import json
import unittest

from pvsyst_auto import domain
from pvsyst_auto.intake.extract import extract
from pvsyst_auto.modeling.reconcile import ReconciliationIntent, reconcile
from pvsyst_auto.modeling.wiring import propose_wiring


def sheet(path, text, *, revision="issued", kind="text", scope="array"):
    data = text.encode()
    source = domain.Source(path, revision, sha256(data).hexdigest(), domain.fingerprint("settings", kind))
    return extract(data, source=source, kind=kind, scope=scope)


def combine(*documents):
    return domain.ExtractionBatch(
        tuple(source for document in documents for source in document.sources),
        tuple(fact for document in documents for fact in document.facts),
        tuple(issue for document in documents for issue in document.diagnostics),
    )


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.design = sheet(
            "design/basis.txt", "Site: Plot-7\nModule model: LM-54\nInverter model: AC-3\n"
            "Plane: Rack\nGeometry: Layout-A\nAuthorization: Order-7",
        )
        site, module, inverter, self.geometry, order = self.design.facts
        self.authority = order.fact_id
        self.inventory = sheet("register/modules.txt", "Total modules: 24", revision="issue-9")
        total, = self.inventory.facts
        self.topology = domain.Topology("separate trackers", (
            domain.StringAssignment("R-01", "Rack", "LM-54", 12, "INV-1", 1),
            domain.StringAssignment("R-02", "Rack", "LM-54", 12, "INV-1", 2),
        ))
        first, second = self.topology.strings
        self.alternative = replace(self.topology, strings=(first, replace(second, mppt=3)))
        self.physical = domain.PhysicalIntent("Plot-7", site.fact_id, "a" * 64, 24, total.fact_id, False)
        self.equipment = (domain.Equipment("module", "LM-54", "b" * 64, module.fact_id),
                          domain.Equipment("inverter", "AC-3", "c" * 64, inverter.fact_id))

    def case(self, *supplements, inventory=None):
        batch = combine(self.design, inventory or self.inventory, *supplements)
        revisions = tuple((source.source_id, source.revision) for source in batch.sources)
        intent = ReconciliationIntent(
            "design", "array", "fixed_ground", revisions, 2, ("original", "rerouted"), self.physical,
            (domain.Plane("Rack", 24, 0, 24, self.geometry.fact_id),), self.equipment,
            domain.ProposedWiring(self.topology, (self.authority,), None), authority_ids=(self.authority,),
        )
        return batch, intent

    def assertNonWaivable(self, batch, intent, code, candidates):
        ledger, spec, policy = reconcile(batch, intent, ())
        conflict, = ledger.conflicts
        self.assertEqual(conflict.code, code)
        self.assertCountEqual(conflict.candidate_ids, [fact.fact_id for fact in candidates])
        self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        hold, = (hold for hold in policy.holds.holds if hold.subject == conflict.conflict_id)
        self.assertEqual((hold.code, hold.evidence_ids), (code, conflict.candidate_ids))
        self.assertCountEqual(hold.prohibited_uses, ("launch", "compare", "recommend", "construct", "quote"))
        self.assertEqual(hold.remedy, conflict.remedy)
        for fact in candidates:
            choice = domain.EvidenceChoice("pick", conflict.conflict_id, fact.fact_id, fact.scope,
                                           self.authority, "Use the signed issue for this configuration")
            with self.assertRaisesRegex(ValueError, "non-waivable"):
                reconcile(batch, intent, (choice,))
        return ledger

    def test_electrical_conflict_keeps_both_full_paths_original_units_and_locators(self):
        manual = sheet("factory/ratings.txt", "Model: LM-54\n[STC]\nIsc: 14.2 A", revision="print-3")
        schedule = sheet("submittal/ratings.txt", "Model: LM-54\n[STC]\nVoc: 46.5 V\nIsc: 15100 mA",
                         revision="issue-2")
        voltage, current = schedule.facts
        batch, intent = self.case(manual, schedule)
        ledger = self.assertNonWaivable(batch, intent, "safety", (*manual.facts, current))
        replay = domain.decode_record(domain.encode_record(ledger))
        self.assertEqual(replay.cite(voltage.fact_id, "open_circuit_voltage"), voltage)
        by_id = {fact.fact_id: fact for fact in replay.facts}
        disputed = [by_id[identity] for identity in replay.conflicts[0].candidate_ids]
        self.assertCountEqual(disputed, (*manual.facts, current))
        self.assertCountEqual(
            [(fact.source_id, fact.revision, fact.raw, fact.normalized, fact.unit, fact.locator.split(" | ")[0])
             for fact in disputed],
            [("factory/ratings.txt", "print-3", "14.2 A", 14.2, "A", "line:3:char:1"),
             ("submittal/ratings.txt", "issue-2", "15100 mA", 15.1, "A", "line:4:char:1")],
        )
        self.assertTrue(all(fact.model_column == "LM-54" and fact.condition == "STC" for fact in disputed))
        self.assertEqual(reconcile(replace(batch, facts=batch.facts[::-1]), intent, ())[0], ledger)

    def test_equivalent_voltages_keep_both_source_units_without_a_safety_hold(self):
        sheet_volts = sheet("ratings/table.txt", "Model: LM-54\n[STC]\nVmp: 40 V")
        sheet_kilovolts = sheet("ratings/summary.txt", "Model: LM-54\n[STC]\nVmp: 0.04 kV")
        batch, intent = self.case(sheet_volts, sheet_kilovolts)
        ledger, spec, policy = reconcile(batch, intent, ())
        conflict, = ledger.conflicts
        self.assertEqual(conflict.code, "equivalent")
        citations = [ledger.cite(identity, "operating_voltage") for identity in conflict.candidate_ids]
        self.assertCountEqual([(fact.raw, fact.unit, fact.normalized) for fact in citations],
                              [("40 V", "V", 40), ("0.04 kV", "V", 40)])
        self.assertIsNotNone(spec)
        self.assertFalse(policy.holds.prohibits("launch"))
        pick = domain.EvidenceChoice("drop-copy", conflict.conflict_id, citations[0].fact_id, "module",
                                     self.authority, "Prefer the manufacturer table")
        with self.assertRaisesRegex(ValueError, "non-waivable"):
            reconcile(batch, intent, (pick,))

    def test_current_tolerance_is_not_a_transitive_chain_of_near_matches(self):
        sheets = tuple(sheet(f"ratings/{name}.txt", f"Model: LM-54\n[STC]\nIsc: {value}") for name, value in (
            ("low", "14.20 A"), ("middle", "14209 mA"), ("high", "14211 mA"),
        ))
        for pair in (sheets[:2], sheets[1:]):
            batch, intent = self.case(*pair)
            ledger, spec, _ = reconcile(batch, intent, ())
            self.assertIsNotNone(spec)
            self.assertEqual([conflict.code for conflict in ledger.conflicts], ["equivalent"])
        candidates = tuple(document.facts[0] for document in sheets)
        for order in (sheets, sheets[::-1], (sheets[1], sheets[0], sheets[2])):
            batch, intent = self.case(*order)
            self.assertNonWaivable(batch, intent, "safety", candidates)

    @unittest.expectedFailure
    def test_exact_decimal_current_tolerance_preserves_both_citations(self):
        """Open gap: binary subtraction puts 14.21 minus 14.20 just above the 0.01 A tolerance."""
        first = sheet("ratings/first.txt", "Model: LM-54\n[STC]\nIsc: 14.20 A")
        second = sheet("ratings/second.txt", "Model: LM-54\n[STC]\nIsc: 14210 mA")
        batch, intent = self.case(first, second)
        ledger, spec, _ = reconcile(batch, intent, ())
        self.assertEqual([conflict.code for conflict in ledger.conflicts], ["equivalent"])
        self.assertTrue({first.facts[0].fact_id, second.facts[0].fact_id} <= set(ledger.resolved_ids))
        self.assertIsNotNone(spec)

    def test_equal_grid_numbers_remain_distinct_and_cannot_exchange_citations(self):
        permit = sheet("grid/approval.txt", "Approved capacity: 0.008 MW", kind="permit")
        controls = sheet("grid/controls.txt", "Export limit: 8 kW", kind="permit")
        capacity, = permit.facts
        limit, = controls.facts
        batch, intent = self.case(permit, controls)
        physical = replace(self.physical, export_limit_kw=8, export_fact_id=limit.fact_id)
        ledger, spec, policy = reconcile(batch, replace(intent, physical_intent=physical), ())
        self.assertFalse(ledger.conflicts)
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertEqual(ledger.cite(capacity.fact_id, "approved_capacity").normalized, 8)
        self.assertEqual(ledger.cite(limit.fact_id, "export_limit").normalized, 8)
        self.assertEqual(spec.intent.export_fact_id, limit.fact_id)
        swapped = replace(physical, export_fact_id=capacity.fact_id)
        with self.assertRaisesRegex(ValueError, "wrong citation kind"):
            reconcile(batch, replace(intent, physical_intent=swapped), ())

    def test_only_conflicting_export_limits_require_grid_correction(self):
        approval = sheet("grid/connection.txt", "Approved capacity: 8 kW\nExport limit: 8 kW")
        relay = sheet("grid/relay.txt", "Export limit: 0 kW")
        batch, intent = self.case(approval, relay)
        capacity, export = approval.facts
        ledger = self.assertNonWaivable(batch, intent, "grid_authority", (export, *relay.facts))
        self.assertEqual(ledger.cite(capacity.fact_id, "approved_capacity"), capacity)

    def test_divergent_site_identity_is_not_an_owner_selectable_alternative(self):
        other = sheet("survey/site.txt", "Site: Plot-8")
        batch, intent = self.case(other)
        self.assertNonWaivable(batch, intent, "missing_identity", (self.design.facts[0], *other.facts))

    def revised_inventory(self):
        current = sheet("register/modules.txt", "Total modules:\nString: R-01\nModules per string: 24",
                        revision="issue-10")
        active, intent = self.case(inventory=current)
        return combine(active, self.inventory), intent

    def test_current_blank_cannot_use_a_superseded_total_or_an_equal_local_count(self):
        batch, intent = self.revised_inventory()
        old, = self.inventory.facts
        local, = (fact for fact in batch.facts if fact.field == "local_quantity")
        self.assertEqual((local.scope, local.normalized), ("string", old.normalized))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertIn(old, batch.facts)
        self.assertIn(local.fact_id, ledger.resolved_ids)
        self.assertNotIn(old.fact_id, ledger.resolved_ids)
        self.assertIn("missing_value", " ".join(ledger.diagnostics))
        self.assertIn("total_quantity", ledger.gaps)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "unresolved citation"):
            ledger.cite(old.fact_id, "total_quantity")

    def test_equal_local_count_is_not_a_substitute_citation_for_a_known_total(self):
        runs = sheet("field/layout.txt", "String: R-01\nModules per string: 24")
        local, = runs.facts
        batch, intent = self.case(runs)
        ledger, spec, _ = reconcile(batch, intent, ())
        self.assertEqual(ledger.cite(local.fact_id, "local_quantity").normalized, spec.intent.module_count)
        wrong = replace(self.physical, quantity_fact_id=local.fact_id)
        with self.assertRaisesRegex(ValueError, "wrong citation kind"):
            reconcile(batch, replace(intent, physical_intent=wrong), ())

    @unittest.expectedFailure
    def test_superseded_source_and_fact_remain_auditable_in_the_returned_provenance(self):
        """Open gap: the returned ledger drops the superseded source and its observations."""
        batch, intent = self.revised_inventory()
        ledger, _, _ = reconcile(batch, intent, ())
        self.assertIn(self.inventory.sources[0], ledger.sources)
        self.assertIn(self.inventory.facts[0], ledger.facts)

    def survey_choice(self, *supplements):
        survey = sheet("survey/setout.txt", "Plane: Rack\nGeometry: Layout-B")
        batch, intent = self.case(survey, *supplements)
        pending, spec, policy = reconcile(batch, intent, ())
        conflict, = pending.conflicts
        self.assertEqual(conflict.code, "selectable")
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        choice = domain.EvidenceChoice("confirm", conflict.conflict_id, self.geometry.fact_id, "plane",
                                       self.authority, "Order-7 retains the original rack boundary")
        return batch, intent, pending, choice

    def test_selection_needs_an_eligible_candidate_correct_scope_and_cited_authority(self):
        external = sheet("other/order.txt", "Authorization: Order-8", scope="other-array")
        batch, intent, pending, choice = self.survey_choice(external)
        ledger, spec, policy = reconcile(batch, intent, (choice,))
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertEqual(spec.planes[0].geometry_fact_id, choice.candidate_id)
        self.assertEqual(ledger.choices, (choice,))
        self.assertEqual(set(ledger.resolved_ids).intersection(pending.conflicts[0].candidate_ids),
                         {choice.candidate_id})
        self.assertEqual(ledger.evidence_id, pending.evidence_id)
        self.assertNotEqual(ledger.ledger_id, pending.ledger_id)
        for invalid, reason in (
            (replace(choice, scope="project"), "wrong choice scope"),
            (replace(choice, authority_id=self.geometry.fact_id), "uncited authority"),
            (replace(choice, authority_id=external.facts[0].fact_id), "uncited authority"),
            (replace(choice, candidate_id=self.authority), "ineligible candidate"),
            (replace(choice, supersedes="unrecorded"), "broken supersession"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                reconcile(batch, intent, (invalid,))
        foreign = replace(intent, authority_ids=(self.authority, external.facts[0].fact_id))
        with self.assertRaisesRegex(ValueError, "stale authority"):
            reconcile(batch, foreign, (replace(choice, authority_id=external.facts[0].fact_id),))
        with self.assertRaisesRegex(ValueError, "blank text"):
            replace(choice, rationale="  ")

    def test_valid_selection_cannot_resolve_missing_physical_identity(self):
        batch, intent, _, choice = self.survey_choice()
        incomplete = replace(intent, equipment=(self.equipment[0],))
        ledger, spec, policy = reconcile(batch, incomplete, (choice,))
        self.assertEqual(ledger.cite(choice.candidate_id, "geometry"), self.geometry)
        self.assertIn("equipment", ledger.gaps)
        self.assertIn(("missing_identity", "equipment"), {(hold.code, hold.subject) for hold in ledger.holds.holds})
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))

    def test_decoded_selection_revalidates_scope_authority_and_the_exact_resolution(self):
        batch, intent, pending, choice = self.survey_choice()
        ledger, _, _ = reconcile(batch, intent, (choice,))
        payload = domain.encode_record(ledger)
        self.assertEqual(domain.decode_record(payload), ledger)
        other, = set(pending.conflicts[0].candidate_ids) - {choice.candidate_id}
        for field, value, reason in (
            ("scope", "project", "wrong choice scope"),
            ("authority_id", other, "uncited authority"),
            ("candidate_id", other, "choice disagrees"),
            ("supersedes", "missing", "broken supersession"),
            ("rationale", None, "expected text"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, reason):
                changed = json.loads(payload)
                changed["choices"][0][field] = value
                domain.decode_record(json.dumps(changed).encode())
        with self.assertRaisesRegex(ValueError, "mandatory_readback"):
            reconcile(batch, replace(intent, required_evidence=("settlement",)), (choice,))

    def test_commercial_choice_can_be_superseded_without_rewriting_physical_evidence(self):
        initial = sheet("offers/first.txt", "Tariff: 0.11 USD/kWh", kind="commercial")
        revised = sheet("offers/second.txt", "Tariff: 125 USD/MWh", kind="commercial")
        copy = sheet("offers/summary.txt", "Tariff: 0.125 USD/kWh", kind="commercial")
        batch, intent = self.case(initial, revised, copy)
        pending, original, policy = reconcile(batch, intent, ())
        conflict, = pending.conflicts
        self.assertEqual(conflict.code, "selectable")
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertCountEqual(conflict.affected_actions, ("compare", "recommend", "quote"))
        for use in conflict.affected_actions:
            self.assertTrue(policy.holds.prohibits(use))
        first = domain.EvidenceChoice("initial", conflict.conflict_id, initial.facts[0].fact_id, "commercial",
                                      self.authority, "Use initial energy schedule")
        last = replace(first, decision_id="amendment", candidate_id=revised.facts[0].fact_id,
                       rationale="Adopt revised energy schedule", supersedes=first.decision_id)
        ledger, selected, policy = reconcile(batch, intent, (first, last))
        self.assertEqual(ledger.choices, (first, last))
        self.assertEqual(set(ledger.resolved_ids).intersection(conflict.candidate_ids),
                         {revised.facts[0].fact_id, copy.facts[0].fact_id})
        self.assertEqual(pending.evidence_id, ledger.evidence_id)
        self.assertNotEqual(pending.ledger_id, ledger.ledger_id)
        self.assertEqual((original.intent, original.wiring), (selected.intent, selected.wiring))
        self.assertFalse(policy.holds.holds)
        with self.assertRaisesRegex(ValueError, "broken supersession"):
            reconcile(batch, intent, (last,))

    def test_incompatible_export_units_cannot_supply_a_required_limit_after_selection(self):
        grid = sheet("grid/limit.txt", "Export limit: 8 kVA")
        self.assertFalse(grid.facts)
        self.assertIn("incompatible_units", " ".join(grid.diagnostics))
        batch, intent, _, choice = self.survey_choice(grid)
        valid, = sheet("grid/limit.txt", "Export limit: 8 kW", revision="draft").facts
        missing = replace(self.physical, export_limit_kw=8, export_fact_id=valid.fact_id)
        ledger, spec, policy = reconcile(batch, replace(intent, physical_intent=missing), (choice,))
        self.assertIn(choice.candidate_id, ledger.resolved_ids)
        self.assertIn("export_limit", ledger.gaps)
        self.assertEqual(ledger.diagnostics, grid.diagnostics)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            replace(valid, unit="kVA")

    @unittest.expectedFailure
    def test_selecting_geometry_cannot_clear_an_incompatible_grid_declaration(self):
        """Open gap: the diagnostic survives, but a spec is emitted without a physical hold."""
        grid = sheet("grid/limit.txt", "Export limit: 8 kVA")
        batch, intent, _, choice = self.survey_choice(grid)
        ledger, spec, policy = reconcile(batch, intent, (choice,))
        self.assertIn("incompatible_units", " ".join(ledger.diagnostics))
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertIsNone(spec)

    def test_conflicting_installed_endpoints_for_one_run_are_not_selectable(self):
        header = "HomeRun;Inverter;MPPT;Terminal\n"
        first = sheet("field/HomeRuns.csv", header + "R-01;INV-1;1;A", kind="homeruns")
        other = sheet("panel/HomeRuns.csv", header + "R-01;INV-1;1;B", kind="homeruns")
        batch, intent = self.case(first, other)
        as_built = replace(intent, purpose="as_built", wiring=None)
        self.assertNonWaivable(batch, as_built, "installed_contradiction", first.facts + other.facts)

    @unittest.expectedFailure
    def test_different_installed_runs_are_not_competing_versions_of_one_endpoint(self):
        """Open gap: project-wide singleton grouping misclassifies separate string terminations."""
        runs = sheet("field/HomeRuns.csv", "HomeRun;Inverter;MPPT;Terminal\n"
                     "R-01;INV-1;1;A\nR-02;INV-1;2;B", kind="homeruns")
        batch, intent = self.case(runs)
        ledger, _, _ = reconcile(batch, replace(intent, purpose="as_built", wiring=None), ())
        self.assertFalse(ledger.conflicts)
        self.assertCountEqual([fact for fact in ledger.facts if fact.field == "installed_wiring"], runs.facts)

    def test_installed_tracker_assignment_is_locked_even_with_a_signed_change(self):
        evidence = sheet("field/signoff.txt", f"Installed wiring: {self.topology.topology_id}")
        batch, intent = self.case(evidence)
        installed = domain.InstalledWiring(self.topology, (evidence.facts[0].fact_id,))
        as_built = replace(intent, purpose="as_built", wiring=installed)
        _, original, policy = reconcile(batch, as_built, ())
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertEqual(original.wiring, installed)
        change = domain.AuthorizedChange("wiring", self.authority, self.alternative.topology_id)
        with self.assertRaisesRegex(ValueError, "locked change"):
            reconcile(batch, replace(as_built, changes=(change,)), ())
        rerouted = replace(installed, topology=self.alternative)
        with self.assertRaisesRegex(ValueError, "installed topology changed"):
            reconcile(batch, replace(as_built, wiring=rerouted), ())
        with self.assertRaisesRegex(ValueError, "installed or proposed"):
            replace(as_built, wiring=intent.wiring)
        self.assertEqual(original.wiring.topology.strings[1].mppt, 2)

    def test_new_design_can_reroute_with_authority_but_not_installed_evidence(self):
        signoff = sheet("field/signoff.txt", f"Installed wiring: {self.topology.topology_id}")
        batch, intent = self.case(signoff)
        _, original, _ = reconcile(batch, intent, ())
        proposal = propose_wiring(self.alternative, authorization_ids=(self.authority,), parent=None)
        change = domain.AuthorizedChange("wiring", self.authority, self.alternative.topology_id)
        rerouted = replace(intent, wiring=proposal, changes=(change,))
        _, revised, policy = reconcile(batch, rerouted, ())
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertEqual(policy.changes, (change,))
        self.assertIsInstance(revised.wiring, domain.ProposedWiring)
        self.assertNotEqual(revised.spec_id, original.spec_id)
        self.assertEqual((original.wiring.topology.strings[1].mppt, revised.wiring.topology.strings[1].mppt), (2, 3))
        with self.assertRaisesRegex(ValueError, "locked change"):
            reconcile(batch, replace(rerouted, locked_fields=("wiring",)), ())
        with self.assertRaisesRegex(ValueError, "installed or proposed"):
            replace(intent, wiring=domain.InstalledWiring(self.topology, ("signoff",)))
        uncited = replace(proposal, authorization_ids=(signoff.facts[0].fact_id,))
        ledger, spec, policy = reconcile(batch, replace(intent, wiring=uncited), ())
        self.assertIn("authorization", ledger.gaps)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))

    def test_authorized_revision_is_a_child_not_a_reinterpretation_of_the_installation(self):
        signoff = sheet("field/signoff.txt", f"Installed wiring: {self.topology.topology_id}")
        batch, intent = self.case(signoff)
        installed = domain.InstalledWiring(self.topology, (signoff.facts[0].fact_id,))
        _, original, _ = reconcile(batch, replace(intent, purpose="as_built", wiring=installed), ())
        sealed = domain.encode_record(original)
        lineage = domain.ParentLineage(original.spec_id, installed.topology.topology_id)
        proposal = propose_wiring(self.alternative, authorization_ids=(self.authority,), parent=installed)
        change = domain.AuthorizedChange("wiring", self.authority, self.alternative.topology_id)
        revision = replace(intent, purpose="revision", parent=lineage, wiring=proposal, changes=(change,))
        _, child, policy = reconcile(batch, revision, ())
        self.assertEqual(child.parent, lineage)
        self.assertEqual(child.wiring.parent_topology_id, lineage.topology_id)
        self.assertEqual(policy.changes[0].change_sha256, child.wiring.topology.topology_id)
        self.assertNotEqual(child.spec_id, original.spec_id)
        with self.assertRaisesRegex(ValueError, "matching parent topology"):
            reconcile(batch, replace(revision, parent=replace(lineage, topology_id="d" * 64)), ())
        with self.assertRaisesRegex(ValueError, "not change authorization"):
            propose_wiring(self.alternative, authorization_ids=installed.supporting_fact_ids, parent=installed)
        self.assertEqual(domain.encode_record(original), sealed)

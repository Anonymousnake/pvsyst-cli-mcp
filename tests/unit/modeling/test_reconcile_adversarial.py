"""Adversarial reconciliation of independently cited synthetic project documents."""

from dataclasses import replace
import json
import unittest

from pvsyst_auto import domain
from pvsyst_auto.modeling.reconcile import ReconciliationIntent, reconcile
from pvsyst_auto.modeling.wiring import propose_wiring


def row(key, value, *, scope=None, subject="array", condition=None, column="project", raw=None, locator=None):
    spec = domain.FIELD_SPECS[key]
    return dict(field=key, raw=raw or str(value), normalized=value, unit=spec.unit, model_column=column,
                condition=condition or spec.conditions[0], applicability=subject, scope=scope or spec.scopes[0],
                locator=locator)


def sheet(path, *rows, revision="issued"):
    facts = tuple(domain.CandidateFact(f"{path}:{revision}:{n}", source_id=path, revision=revision,
                                       **(item | {"locator": item["locator"] or f"row:{n}"}))
                  for n, item in enumerate(rows, 1))
    source = domain.Source(path, revision, domain.fingerprint("observations", facts), "0" * 64)
    return domain.ExtractionBatch((source,), facts)


def rating(key, value, raw, line=3):
    return row(key, value, condition="STC", column="LM-54", raw=raw, locator=f"line:{line}:char:1")


def endpoints(path, *assignments):
    return sheet(path, *(row("installed_wiring", json.dumps([run, inv, str(port), pin]), condition="installed")
                         for run, inv, port, pin in assignments))


def combine(*documents):
    return domain.ExtractionBatch(
        tuple(source for document in documents for source in document.sources),
        tuple(fact for document in documents for fact in document.facts),
        tuple(issue for document in documents for issue in document.diagnostics),
    )


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.design = sheet("design/basis.txt", row("site", "Plot-7"),
                            row("equipment", "LM-54", scope="module"), row("equipment", "AC-3", scope="inverter"),
                            row("geometry", "Layout-A", subject="Rack"), row("authorization", "Order-7"))
        site, module, inverter, self.geometry, order = self.design.facts
        self.authority = order.fact_id
        self.inventory = sheet("register/modules.txt", row("total_quantity", 24), revision="issue-9")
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
        manual = sheet("factory/ratings.txt", rating("short_circuit_current", 14.2, "14.2 A"), revision="print-3")
        schedule = sheet("submittal/ratings.txt", rating("open_circuit_voltage", 46.5, "46.5 V"),
                         rating("short_circuit_current", 15.1, "15100 mA", 4), revision="issue-2")
        voltage, current = schedule.facts
        batch, intent = self.case(manual, schedule)
        ledger = self.assertNonWaivable(batch, intent, "safety", (*manual.facts, current))
        replay = domain.decode_record(domain.encode_record(ledger))
        self.assertEqual(replay.cite(voltage.fact_id, "open_circuit_voltage"), voltage)
        by_id = {fact.fact_id: fact for fact in replay.facts}
        disputed = [by_id[identity] for identity in replay.conflicts[0].candidate_ids]
        self.assertCountEqual(disputed, (*manual.facts, current))
        self.assertCountEqual(
            [(fact.source_id, fact.revision, fact.raw, fact.normalized, fact.unit, fact.locator)
             for fact in disputed],
            [("factory/ratings.txt", "print-3", "14.2 A", 14.2, "A", "line:3:char:1"),
             ("submittal/ratings.txt", "issue-2", "15100 mA", 15.1, "A", "line:4:char:1")],
        )
        self.assertTrue(all(fact.model_column == "LM-54" and fact.condition == "STC" for fact in disputed))
        self.assertEqual(reconcile(replace(batch, facts=batch.facts[::-1]), intent, ())[0], ledger)

    def test_equivalent_voltages_keep_both_source_units_without_a_safety_hold(self):
        sheet_volts = sheet("ratings/table.txt", rating("operating_voltage", 40, "40 V"))
        sheet_kilovolts = sheet("ratings/summary.txt", rating("operating_voltage", 40, "0.04 kV"))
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
        sheets = tuple(sheet(f"ratings/{name}.txt", rating("short_circuit_current", value, token))
                       for name, value, token in (("low", 14.2, "14.20 A"), ("middle", 14.209, "14209 mA"),
                                                  ("high", 14.211, "14211 mA")))
        for pair in (sheets[:2], sheets[1:]):
            batch, intent = self.case(*pair)
            ledger, spec, _ = reconcile(batch, intent, ())
            self.assertIsNotNone(spec)
            self.assertEqual([conflict.code for conflict in ledger.conflicts], ["equivalent"])
        candidates = tuple(document.facts[0] for document in sheets)
        for order in (sheets, sheets[::-1], (sheets[1], sheets[0], sheets[2])):
            batch, intent = self.case(*order)
            self.assertNonWaivable(batch, intent, "safety", candidates)

    def test_exact_decimal_current_tolerance_preserves_both_citations(self):
        """The inclusive decimal tolerance preserves both citations."""
        first = sheet("ratings/first.txt", rating("short_circuit_current", 14.2, "14.20 A"))
        second = sheet("ratings/second.txt", rating("short_circuit_current", 14.21, "14210 mA"))
        batch, intent = self.case(first, second)
        ledger, spec, _ = reconcile(batch, intent, ())
        self.assertEqual([conflict.code for conflict in ledger.conflicts], ["equivalent"])
        self.assertTrue({first.facts[0].fact_id, second.facts[0].fact_id} <= set(ledger.resolved_ids))
        self.assertIsNotNone(spec)

    def test_equal_grid_numbers_remain_distinct_and_cannot_exchange_citations(self):
        permit = sheet("grid/approval.txt", row("approved_capacity", 8, raw="0.008 MW"))
        controls = sheet("grid/controls.txt", row("export_limit", 8))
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

    def test_controller_and_utility_overlap_is_inclusive_and_not_an_authority_choice(self):
        approval = sheet("grid/power.txt", row("export_limit", 8))
        limit = replace(approval.facts[0], model_column='meter:["A","2026-04-01","2026-06-01","export"]')
        setting = replace(limit, fact_id="saved", field="controller_limit", condition="installed", normalized=7,
                          model_column='meter:["A","2026-06-01","","export"]')
        batch, intent = self.case(replace(approval, facts=(setting, limit)))
        self.assertNonWaivable(batch, intent, "grid_authority", (limit, setting))
        for point, start in (("B", "2026-06-01"), ("A", "2026-06-02")):
            other = replace(setting, model_column="meter:" + json.dumps([point, start, "", "export"]))
            batch, intent = self.case(replace(approval, facts=(other, limit)))
            physical = replace(self.physical, export_limit_kw=8, export_fact_id=limit.fact_id)
            ledger, spec, _ = reconcile(batch, replace(intent, physical_intent=physical), ())
            self.assertFalse(ledger.conflicts)
            self.assertIsNone(spec)
            self.assertIn("export_limit", ledger.gaps)
            self.assertTrue(any(hold.evidence_ids == (other.fact_id,) for hold in ledger.holds.holds))

    def test_controller_alone_cannot_resolve_a_missing_permit(self):
        source = sheet("grid/saved.txt", row("export_limit", 8))
        setting = replace(source.facts[0], field="controller_limit", condition="installed")
        batch, intent = self.case(replace(source, facts=(setting,)))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertIn("export_limit", ledger.gaps)
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertIsNone(spec)

    def test_only_conflicting_export_limits_require_grid_correction(self):
        approval = sheet("grid/connection.txt", row("approved_capacity", 8), row("export_limit", 8))
        relay = sheet("grid/relay.txt", row("export_limit", 0))
        batch, intent = self.case(approval, relay)
        capacity, export = approval.facts
        ledger = self.assertNonWaivable(batch, intent, "grid_authority", (export, *relay.facts))
        self.assertEqual(ledger.cite(capacity.fact_id, "approved_capacity"), capacity)

    def test_divergent_site_identity_is_not_an_owner_selectable_alternative(self):
        other = sheet("survey/site.txt", row("site", "Plot-8"))
        batch, intent = self.case(other)
        self.assertNonWaivable(batch, intent, "missing_identity", (self.design.facts[0], *other.facts))

    def revised_inventory(self):
        current = sheet("register/modules.txt", row("local_quantity", 24, subject="R-01"), revision="issue-10")
        active, intent = self.case(inventory=current)
        gap = domain.ExtractionGap("register/modules.txt", "missing_value", "row:2", "Missing total")
        return combine(active, self.inventory), replace(intent, extraction_gaps=(gap,))

    def test_current_blank_cannot_use_a_superseded_total_or_an_equal_local_count(self):
        batch, intent = self.revised_inventory()
        old, = self.inventory.facts
        local, = (fact for fact in batch.facts if fact.field == "local_quantity")
        self.assertEqual((local.scope, local.normalized), ("string", old.normalized))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertIn(old, batch.facts)
        self.assertIn(local.fact_id, ledger.resolved_ids)
        self.assertNotIn(old.fact_id, ledger.resolved_ids)
        self.assertEqual(ledger.extraction_gaps, intent.extraction_gaps)
        self.assertIn("total_quantity", ledger.gaps)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "unresolved citation"):
            ledger.cite(old.fact_id, "total_quantity")

    def test_equal_local_count_is_not_a_substitute_citation_for_a_known_total(self):
        runs = sheet("field/layout.txt", row("local_quantity", 24, subject="R-01"))
        local, = runs.facts
        batch, intent = self.case(runs)
        ledger, spec, _ = reconcile(batch, intent, ())
        self.assertEqual(ledger.cite(local.fact_id, "local_quantity").normalized, spec.intent.module_count)
        wrong = replace(self.physical, quantity_fact_id=local.fact_id)
        with self.assertRaisesRegex(ValueError, "wrong citation kind"):
            reconcile(batch, replace(intent, physical_intent=wrong), ())

    def test_superseded_source_and_fact_remain_auditable_in_the_returned_provenance(self):
        """Superseded source observations remain in returned provenance."""
        batch, intent = self.revised_inventory()
        ledger, _, _ = reconcile(batch, intent, ())
        self.assertIn(self.inventory.sources[0], ledger.sources)
        self.assertIn(self.inventory.facts[0], ledger.facts)

    def survey_choice(self, *supplements):
        survey = sheet("survey/setout.txt", row("geometry", "Layout-B", subject="Rack"))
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
        external = sheet("other/order.txt", row("authorization", "Order-8", subject="other-array"))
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
        initial = sheet("offers/first.txt", row("tariff", 0.11))
        revised = sheet("offers/second.txt", row("tariff", 0.125, raw="125 USD/MWh"))
        copy = sheet("offers/summary.txt", row("tariff", 0.125))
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

    def incompatible_grid(self):
        batch, intent, _, choice = self.survey_choice(sheet("grid/limit.txt"))
        problem = domain.TypedDiagnostic("incompatible_units", "export_limit", "project",
                                         ("grid/limit.txt",), "Provide active power.")
        return batch, replace(intent, typed_diagnostics=(problem,)), choice

    def test_incompatible_export_units_cannot_supply_a_required_limit_after_selection(self):
        batch, intent, choice = self.incompatible_grid()
        self.assertFalse(any(f.source_id == "grid/limit.txt" for f in batch.facts))
        valid, = sheet("grid/limit.txt", row("export_limit", 8), revision="draft").facts
        missing = replace(self.physical, export_limit_kw=8, export_fact_id=valid.fact_id)
        ledger, spec, policy = reconcile(batch, replace(intent, physical_intent=missing), (choice,))
        self.assertIn(choice.candidate_id, ledger.resolved_ids)
        self.assertIn("export_limit", ledger.gaps)
        self.assertEqual(ledger.typed_diagnostics, intent.typed_diagnostics)
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            replace(valid, unit="kVA")

    def test_selecting_geometry_cannot_clear_an_incompatible_grid_declaration(self):
        """An incompatible grid declaration remains a physical launch hold."""
        batch, intent, choice = self.incompatible_grid()
        ledger, spec, policy = reconcile(batch, intent, (choice,))
        self.assertEqual(ledger.typed_diagnostics[0].code, "incompatible_units")
        hold, = [item for item in ledger.holds.holds if item.code == "incompatible_units"]
        self.assertIn("grid/limit.txt", hold.evidence_ids)
        encoded = json.loads(domain.encode_record(ledger))
        holds = encoded["holds"]["holds"]
        holds.remove(next(item for item in holds if item["code"] == "incompatible_units"))
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            domain.decode_record(json.dumps(encoded).encode())
        self.assertTrue(policy.holds.prohibits("launch"))
        self.assertIsNone(spec)

    def test_study_authority_restricts_each_claim_at_reconciliation(self):
        study = sheet("owner/permit.txt", row("study_only_authority", "S-14", subject="Rack"))
        authority, = study.facts
        batch, intent = self.case(study)
        plane = replace(intent.planes[0], roof_authority_id=authority.fact_id)
        roof = replace(intent, family="ci_roof", planes=(plane,), authority_ids=(self.authority, authority.fact_id))
        ledger, spec, policy = reconcile(batch, roof, ())
        self.assertIsNotNone(spec)
        self.assertEqual(ledger.holds, policy.holds)
        self.assertEqual(ledger.holds, spec.holds)
        self.assertFalse(ledger.holds.prohibits("launch"))
        claims = {hold.code: hold for hold in ledger.holds.holds if hold.scope == "plane"}
        self.assertEqual(set(claims), {"sensitivity_only", "recommendation_restricted",
                                       "construction_restricted", "quotation_restricted"})
        for code, use in (("recommendation_restricted", "recommend"), ("construction_restricted", "construct"),
                          ("quotation_restricted", "quote")):
            self.assertEqual(claims[code].prohibited_uses, (use,))
        for hold in claims.values():
            self.assertEqual(hold.subject, plane.plane_id)
            self.assertCountEqual(hold.evidence_ids, (plane.geometry_fact_id, authority.fact_id))
            remaining = domain.HoldSet(tuple(item for item in spec.holds.holds if item != hold))
            with self.assertRaisesRegex(ValueError, "discarded hold"):
                replace(spec, holds=remaining)
        self.assertEqual(domain.decode_record(domain.encode_record(spec)), spec)
        missing = replace(plane, plane_id="missing", geometry_fact_id="uncited", roof_authority_id=None)
        incomplete, withheld, _ = reconcile(batch, replace(roof, planes=(plane, missing)), ())
        self.assertIsNone(withheld)
        self.assertTrue(incomplete.holds.prohibits("launch"))
        incomplete.holds.includes(ledger.holds)

    def test_conflicting_installed_endpoints_for_one_run_are_not_selectable(self):
        first = endpoints("field/HomeRuns.csv", ("R-01", "INV-1", 1, "A"))
        other = endpoints("panel/HomeRuns.csv", ("R-01", "INV-1", 1, "B"))
        batch, intent = self.case(first, other)
        as_built = replace(intent, purpose="as_built", wiring=None)
        self.assertNonWaivable(batch, as_built, "installed_contradiction", first.facts + other.facts)

    def test_installed_socket_cannot_be_double_booked_by_distinct_runs(self):
        first = endpoints("field/HomeRuns.csv", ("R-01", "INV-1", 1, "A"))
        other = endpoints("panel/HomeRuns.csv", ("R-02", "INV-1", 1, "A"))
        batch, intent = self.case(first, other)
        self.assertNonWaivable(batch, replace(intent, purpose="as_built", wiring=None),
                               "installed_contradiction", first.facts + other.facts)

    def test_run_and_socket_conflicts_both_survive_reversed_order(self):
        rows = endpoints("field/HomeRuns.csv", ("R-01", "INV-1", 1, "A"), ("R-02", "INV-1", 1, "A"),
                         ("R-01", "INV-1", 1, "B"))
        first, second, third = rows.facts
        batch, intent = self.case(rows)
        as_built = replace(intent, purpose="as_built", wiring=None)
        ledger, _, _ = reconcile(batch, as_built, ())
        self.assertCountEqual([set(item.candidate_ids) for item in ledger.conflicts],
                              [{first.fact_id, second.fact_id}, {first.fact_id, third.fact_id}])
        self.assertTrue(set(ledger.resolved_ids).isdisjoint(item.fact_id for item in rows.facts))
        reverse = replace(batch, sources=batch.sources[::-1], facts=batch.facts[::-1])
        self.assertEqual(reconcile(reverse, as_built, ())[0], ledger)

    def test_installed_is_not_energized_and_opposing_states_keep_exact_citations(self):
        signoff = sheet("signed/topology.txt", row("installed_wiring", self.topology.topology_id))
        socket = ("R-02", "INV-1", 2, "B")
        installed = endpoints("field/HomeRuns.csv", socket)
        record = endpoints("field/Record.txt", socket)
        isolation = endpoints("field/Isolation.txt", socket)
        active = replace(record.facts[0], condition="energized", model_column="Record")
        record = replace(record, facts=(active,))
        wiring = domain.InstalledWiring(self.topology, (signoff.facts[0].fact_id, installed.facts[0].fact_id))
        batch, intent = self.case(signoff, installed, record)
        as_built = replace(intent, purpose="as_built", wiring=wiring)
        ledger, spec, _ = reconcile(batch, as_built, ())
        self.assertIsNotNone(spec)
        self.assertFalse(ledger.conflicts)
        for state in ("disconnected", "locked_open"):
            with self.subTest(state=state):
                open_fact = replace(isolation.facts[0], condition=state, model_column="Isolation")
                notice = replace(isolation, facts=(open_fact,))
                batch, intent = self.case(signoff, installed, notice)
                isolated = replace(intent, purpose="as_built", wiring=wiring)
                ledger, spec, policy = reconcile(batch, isolated, ())
                self.assertFalse(ledger.conflicts)
                self.assertIsNone(spec)
                self.assertTrue(policy.holds.prohibits("launch"))
                batch, intent = self.case(signoff, installed, record, notice)
                disputed = replace(intent, purpose="as_built", wiring=wiring)
                ledger = self.assertNonWaivable(batch, disputed, "installed_contradiction", (active, open_fact))
                self.assertIn(installed.facts[0].fact_id, ledger.resolved_ids)

    def test_full_schedule_preserves_equivalent_endpoints_without_false_conflicts(self):
        rows = [(f"S{n}", f"INV-{n // 16}", n // 2 % 8 + 1, str(n % 2 + 1)) for n in range(256)]
        schedule = endpoints("field/HomeRuns.csv", *rows)
        duplicate = endpoints("signed/confirmation.csv", rows[0])
        batch, intent = self.case(schedule, duplicate)
        ledger, _, _ = reconcile(batch, replace(intent, purpose="as_built", wiring=None), ())
        conflict, = ledger.conflicts
        self.assertEqual(conflict.code, "equivalent")
        self.assertEqual(len(schedule.facts), 256)
        self.assertCountEqual(conflict.candidate_ids, (schedule.facts[0].fact_id, duplicate.facts[0].fact_id))
        self.assertTrue({item.fact_id for item in schedule.facts + duplicate.facts} <= set(ledger.resolved_ids))

    def test_endpoint_must_match_the_signed_topology_even_when_not_listed_as_support(self):
        signoff = sheet("signed/topology.txt", row("installed_wiring", self.topology.topology_id))
        wiring = domain.InstalledWiring(self.topology, (signoff.facts[0].fact_id,))
        for socket in (("R-01", "INV-1", 2, "A"), ("R-01", "INV-2", 1, "A"), ("R-03", "INV-1", 1, "A")):
            runs = endpoints("field/HomeRuns.csv", socket)
            batch, intent = self.case(signoff, runs)
            with self.subTest(socket=socket), self.assertRaisesRegex(ValueError, "installed endpoint changed"):
                reconcile(batch, replace(intent, purpose="as_built", wiring=wiring), ())

    def test_settlement_boundary_and_deduction_disputes_are_scoped_and_nonwaivable(self):
        def settlement(key, field, value, column):
            return domain.CandidateFact(
                key, f"settlement:{key}", f"settlement-{key[-1]}", "issued", field, value, value,
                domain.FIELD_SPECS[field].unit, column, "declared", "array", "commercial",
            )

        boundary_a = settlement("boundary-a", "settlement_boundary", "EOutInv", "account=A|period=2025")
        boundary_b = settlement("boundary-b", "settlement_boundary", "E_Grid", "period=2025; account=A")
        unrelated = settlement("boundary-c", "settlement_boundary", "E_Grid", "account=B|period=2025")
        deduct = settlement("deduct-a", "settlement_deduction", "deduct loss and service", "account=A|period=2025")
        included = settlement("deduct-b", "settlement_deduction", "included; deduct nothing", "account=A|period=2025")
        prior = settlement("deduct-c", "settlement_deduction", "included; deduct nothing", "account=A|period=2024")
        for column in ("account=A", "period=2025", "account=A|period=2025|account=B"):
            with self.subTest(column=column), self.assertRaises(ValueError):
                replace(boundary_a, model_column=column)
        with self.assertRaisesRegex(ValueError, "invalid settlement boundary"):
            replace(boundary_a, normalized="E_Grid or EOutInv")
        first = domain.Source("settlement-a", "issued", "1" * 64, "2" * 64)
        second = domain.Source("settlement-b", "issued", "3" * 64, "4" * 64)
        third = domain.Source("settlement-c", "issued", "5" * 64, "6" * 64)
        tariff = sheet("terms.txt", row("tariff", 0.11))
        batch, intent = self.case(tariff)
        batch = domain.ExtractionBatch(
            (*batch.sources, first, second, third),
            (*batch.facts, boundary_a, boundary_b, unrelated, deduct, included, prior), ()
        )
        intent = replace(intent, active_revisions=tuple((source.source_id, source.revision)
                                                        for source in batch.sources))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertIsNotNone(spec)
        self.assertCountEqual([set(item.candidate_ids) for item in ledger.conflicts],
                              [{boundary_a.fact_id, boundary_b.fact_id}, {deduct.fact_id, included.fact_id}])
        self.assertTrue({unrelated.fact_id, prior.fact_id, tariff.facts[0].fact_id} <= set(ledger.resolved_ids))
        for conflict in ledger.conflicts:
            self.assertEqual(conflict.code, "commercial_dispute")
            self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
            hold, = [item for item in ledger.holds.holds if item.subject == conflict.conflict_id]
            self.assertEqual((hold.code, hold.scope, hold.evidence_ids),
                             ("commercial_dispute", "commercial", conflict.candidate_ids))
            self.assertCountEqual(hold.prohibited_uses, ("compare", "recommend", "quote"))
            choice = domain.EvidenceChoice("pick", conflict.conflict_id, conflict.candidate_ids[0],
                                           "commercial", self.authority, "Select this instruction")
            with self.assertRaisesRegex(ValueError, "non-waivable"):
                reconcile(batch, intent, (choice,))
            with self.assertRaisesRegex(ValueError, "missing restrictions"):
                replace(hold, prohibited_uses=("quote",))
        self.assertEqual(domain.decode_record(domain.encode_record(ledger)), ledger)
        with self.assertRaisesRegex(ValueError, "missing settlement dispute"):
            replace(ledger, conflicts=(), holds=domain.HoldSet(()))
        self.assertFalse(policy.holds.prohibits("launch"))
        self.assertFalse(policy.holds.prohibits("construct"))
        for use in ("compare", "recommend", "quote"):
            self.assertTrue(policy.holds.prohibits(use))

    def test_different_installed_runs_are_not_competing_versions_of_one_endpoint(self):
        """Separate installed runs are independently scoped endpoint claims."""
        runs = endpoints("field/HomeRuns.csv", ("R-01", "INV-1", 1, "A"), ("R-02", "INV-1", 2, "B"))
        batch, intent = self.case(runs)
        ledger, _, _ = reconcile(batch, replace(intent, purpose="as_built", wiring=None), ())
        self.assertFalse(ledger.conflicts)
        self.assertCountEqual([fact for fact in ledger.facts if fact.field == "installed_wiring"], runs.facts)

    def test_installed_tracker_assignment_is_locked_even_with_a_signed_change(self):
        evidence = sheet("field/signoff.txt", row("installed_wiring", self.topology.topology_id))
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
        signoff = sheet("field/signoff.txt", row("installed_wiring", self.topology.topology_id))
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
        signoff = sheet("field/signoff.txt", row("installed_wiring", self.topology.topology_id))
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

    def mandate(self):
        batch, intent = self.case()
        block = domain.SourceBlock(1, "design/basis.txt", "issued", "4" * 64, "row:5", 0, 10, "5" * 64)
        anchors = (domain.Anchor(1, block.source_id, 0, 10, block.content_sha256, True),)
        owner = domain.Instrument("order", "array", "owner", "client", "issued", "issued", True, anchors)
        grant = domain.GrantClaim("permission", "order", "array", "design", "grant",
                                  ("compare", "recommend", "construct"), anchors, start_limit=2,
                                  candidates=intent.allowed_candidates)
        return batch, replace(intent, blocks=(block,), instruments=(owner,), grants=(grant,))

    def test_only_current_issued_signed_scope_can_grant_uses(self):
        batch, intent = self.mandate()
        grant, = intent.grants
        owner, = intent.instruments
        self.assertCountEqual(reconcile(batch, intent, ())[2].granted_uses, grant.granted_uses)
        denial = replace(grant, claim_id="withdrawal", supersedes=grant.claim_id, disposition="deny", granted_uses=())
        for patch in (dict(instruments=(replace(owner, state="unsigned", signed=False),)),
                      dict(instruments=(replace(owner, state="draft"),)),
                      dict(instruments=(replace(owner, signed=False),)),
                      dict(instruments=(replace(owner, project_id="other"),)),
                      dict(grants=(replace(grant, candidates=("original",)),)),
                      dict(grants=(replace(grant, purpose="revision"),)),
                      dict(grants=(grant, denial)), dict(budget=3)):
            with self.subTest(patch=patch):
                invalid = replace(intent, granted_uses=grant.granted_uses, **patch)
                ledger, spec, policy = reconcile(batch, invalid, ())
                self.assertIsNotNone(spec)
                self.assertEqual(ledger.grants, invalid.grants)
                self.assertEqual(policy.granted_uses, ())

    def test_custom_claim_diagnostic_and_extraction_gap_preserve_prohibitions(self):
        batch, intent = self.mandate()
        claim = domain.RestrictionClaim("local", "order", "array", "project", "owner_limit",
                                        ("recommend",), intent.grants[0].anchors)
        issue = domain.TypedDiagnostic("invalid_delta", "option", "project", (), "Correct input.", ("compare",))
        gap = domain.ExtractionGap("design/basis.txt", "missing_page", "page:2", "Recover missing page.")
        intent = replace(intent, restrictions=(claim,), typed_diagnostics=(issue,), extraction_gaps=(gap,))
        ledger, spec, policy = reconcile(batch, intent, ())
        self.assertIsNone(spec)
        self.assertEqual(ledger.holds, policy.holds)
        holds = {h.subject: h for h in ledger.holds.holds}
        self.assertEqual(holds["array"].code, "unresolved_conflict")
        self.assertEqual(holds["array"].evidence_ids, ("local",))
        self.assertEqual(holds["array"].prohibited_uses, ("recommend",))
        self.assertEqual(holds["option"].code, "unresolved_conflict")
        self.assertEqual(holds["option"].prohibited_uses, ("compare",))
        self.assertEqual(holds["page:2"].code, "missing_coverage")
        self.assertIn("launch", holds["page:2"].prohibited_uses)
        self.assertEqual(domain.decode_record(domain.encode_record(ledger)), ledger)
        optional = replace(intent, extraction_gaps=(replace(gap, blocks_launch=False),))
        self.assertIsNotNone(reconcile(batch, optional, ())[1])

    def test_known_code_with_incompatible_minimum_uses_falls_back_without_losing_uses(self):
        batch, intent = self.mandate()
        issue = domain.TypedDiagnostic("safety", "rack", "plane", ("design/basis.txt",), "Stop.", ("launch",))
        ledger, spec, _ = reconcile(batch, replace(intent, typed_diagnostics=(issue,)), ())
        self.assertIsNone(spec)
        hold, = (h for h in ledger.holds.holds if h.subject == "rack")
        self.assertEqual((hold.code, hold.prohibited_uses), ("unresolved_conflict", ("launch",)))

    def test_trusted_dispute_removes_review_and_accountability_for_disputed_uses(self):
        batch, intent = self.mandate()
        original, _, _ = reconcile(batch, intent, ())
        agree = domain.ReviewAttestation("review", original.bundle_id, original.claim_set_sha256,
                                         original.disposition_sha256, ("compare", "recommend", "construct"),
                                         "engineer", "engineer", "agree", True, "proof")
        reviewed = replace(intent, assurance_level="independently_reviewed", reviews=(agree,))
        _, _, policy = reconcile(batch, reviewed, ())
        self.assertCountEqual(policy.reviewed_uses, agree.reviewed_uses)
        self.assertEqual(policy.accountable_uses, policy.reviewed_uses)
        dispute = replace(agree, review_id="other", verdict="dispute", reviewed_uses=("recommend", "construct"))
        for trusted, expected in ((True, ("compare",)), (False, policy.reviewed_uses)):
            current = replace(reviewed, reviews=(agree, replace(dispute, trusted=trusted)))
            ledger, _, updated = reconcile(batch, current, ())
            self.assertEqual(ledger.claim_set_sha256, original.claim_set_sha256)
            self.assertEqual(updated.reviewed_uses, expected)
            self.assertEqual(updated.accountable_uses, expected)
            self.assertEqual(updated.granted_uses, policy.granted_uses)

    def test_tariff_band_satisfies_settlement_without_a_tariff_fact(self):
        batch, intent = self.case()
        intent = replace(intent, required_evidence=("native_readback", "settlement"))
        pending, _, _ = reconcile(batch, intent, ())
        self.assertIn("tariff", pending.gaps)
        self.assertTrue(pending.holds.prohibits("compare"))
        band = domain.TariffBand("account", "export", "EUR", 0.15)
        ledger, spec, policy = reconcile(batch, replace(intent, tariffs=(band,)), ())
        self.assertIsNotNone(spec)
        self.assertEqual(ledger.tariffs, (band,))
        self.assertFalse(any(f.field == "tariff" for f in ledger.facts))
        self.assertNotIn("tariff", ledger.gaps)
        self.assertFalse(policy.holds.prohibits("quote"))

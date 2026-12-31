"""Physical conflicts survive reordered observations and different source columns."""

from dataclasses import replace
import unittest

from pvsyst_auto import domain
from pvsyst_auto.modeling import evidence_holds, reconcile


class ReconciliationTests(unittest.TestCase):
    def batch(self, key, values, *, scope="project", condition="declared", subject="farm"):
        source = domain.Source("register", "A", "a" * 64, "b" * 64)
        facts = tuple(domain.CandidateFact(str(i), f"row:{i}", "register", "A", key, str(value), value,
                                          domain.FIELD_SPECS[key].unit, key, condition, subject, scope)
                      for i, value in enumerate(values))
        return domain.ExtractionBatch((source,), facts)

    def test_tolerance_applies_to_the_full_range(self):
        pair = self.batch("operating_current", (10, 10.01), scope="mppt", condition="STC")
        self.assertEqual(reconcile(pair, "farm"), (pair.facts, domain.HoldSet(())))
        third = replace(pair.facts[0], fact_id="third", normalized=10.02)
        holds = evidence_holds(replace(pair, facts=(*pair.facts, third)), "farm")
        self.assertEqual(holds.holds[0].evidence_ids, ("0", "1", "third"))

    def test_capacity_is_separate_from_export_and_controller(self):
        batch = self.batch("export_limit", (0, 40))
        zero, capacity = batch.facts
        capacity = replace(capacity, field="approved_capacity")
        batch = replace(batch, facts=(capacity, zero))
        self.assertFalse(evidence_holds(batch, "farm").holds)
        control = replace(zero, field="controller_limit", condition="installed", normalized=1, fact_id="ctrl")
        holds = evidence_holds(replace(batch, facts=(capacity, zero, control)), "farm")
        self.assertEqual(holds.holds[0].code, "grid_conflict")
        self.assertEqual(holds.holds[0].evidence_ids, ("0", "ctrl"))

    def test_units_and_project_totals(self):
        batch = self.batch("total_quantity", (24, 25))
        first, second = batch.facts
        unrelated = replace(second, applicability="other")
        self.assertFalse(evidence_holds(replace(batch, facts=(first, unrelated)), "farm").holds)
        batch = replace(batch, facts=(first, replace(second, model_column="columnB")),
                        diagnostics=("incompatible_units",))
        self.assertEqual({h.code for h in evidence_holds(batch, "farm").holds}, {"safety", "incompatible_units"})

    def test_installed_socket_and_run_conflicts(self):
        batch = self.batch("installed_wiring", ('["A","U","1","X"]', '["B","U","1","X"]',
                                                '["B","U","1","Y"]'), condition="installed")
        self.assertEqual({h.evidence_ids for h in evidence_holds(batch, "farm").holds}, {("0", "1"), ("1", "2")})

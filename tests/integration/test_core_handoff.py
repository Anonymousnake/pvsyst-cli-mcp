"""Check the public package boundaries with original source bytes and no simulator."""

from dataclasses import replace
from hashlib import sha256
import unittest

from pvsyst_auto import decision, domain, intake, modeling


class CoreHandoffTests(unittest.TestCase):
    def test_permit_conflict_preserves_both_export_limits_but_not_as_approval(self):
        data = b"Grid approval capacity: 300 kW\nGrid injection limit: 0 kW\nGrid injection limit: 5 kW"
        source = domain.Source("permit", "A", sha256(data).hexdigest(), "f" * 64)
        batch = intake.extract(data, source=source, kind="permit", scope="campus")
        intent = modeling.ReconciliationIntent("design", "campus", "fixed_ground", (("permit", "A"),),
                                                1, ("baseline",))
        ledger, spec, policy = modeling.reconcile(batch, intent, ())
        approval, zero, positive = batch.facts
        self.assertEqual([fact.normalized for fact in batch.facts], [300, 0, 5])
        self.assertIn(approval.fact_id, ledger.resolved_ids)
        conflict, = ledger.conflicts
        self.assertEqual(conflict.code, "grid_authority")
        self.assertCountEqual(conflict.candidate_ids, (zero.fact_id, positive.fact_id))
        self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
        self.assertIsNone(spec)
        self.assertTrue(policy.holds.prohibits("launch"))

    def test_meter_energy_reaches_screening_once_on_the_original_time_axis(self):
        data = b"timestamp,load_kwh\n2025-01-01T00:00,2\n2025-01-01T00:15,0\n"
        load = intake.extract_load(data, utc_offset_minutes=60, cadence_seconds=900)
        schedule = decision.TariffSchedule("USD", 60, 0.30, 0.05)
        profile = decision.ScreeningInput("east", 1735686000, 900, "gregorian", (2.0, 1.0))
        score, = decision.screen_candidates((profile,), schedule=schedule, load=load)
        self.assertAlmostEqual(score.estimated_value, 0.65)
        shifted = replace(profile, start_utc=profile.start_utc + 900)
        with self.assertRaises(ValueError):
            decision.screen_candidates((shifted,), schedule=schedule, load=load)

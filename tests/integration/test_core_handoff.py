"""Check the public package boundaries with original source bytes and no simulator."""

from dataclasses import replace
import unittest

from pvsyst_auto import decision, intake
from pvsyst_auto.verify import check_documents


class CoreHandoffTests(unittest.TestCase):
    def test_permit_conflict_preserves_both_export_limits_but_not_as_approval(self):
        data = b"Grid approval capacity: 300 kW\nGrid injection limit: 0 kW\nGrid injection limit: 5 kW"
        read = intake.inspect_documents("campus", (intake.Document("Permit.txt", "text", "A", data),))
        self.assertEqual(read.intake_state, "needs_binding")
        fields = (("capacity", "approved_capacity", 300), ("zero", "export_limit", 0), ("positive", "export_limit", 5))
        claims = [dict(id=name, instrument="grid", at=[dict(block=block.block_id)],
                       body=dict(kind="grid", field=field, meter="Yard", direction="export", value=value, unit="kW"))
                  for block, (name, field, value) in zip(read.blocks, fields, strict=True)]
        instrument = dict(id="grid", role="grid", issuer="Grid", revision="A", state="issued", signed=True,
                          at=[dict(block=block.block_id) for block in read.blocks])
        bound = intake.bind_submission(read, dict(version="bind.v1", instruments=[instrument], claims=claims,
                                                  remaining=[]))
        self.assertEqual(bound.intake_state, "blocked")
        ledger = bound.ledger
        facts = {claim.claim_id: claim.body for claim in bound.bound_claims}
        approval, zero, positive = (facts[name] for name, _, _ in fields)
        self.assertCountEqual(ledger.facts, (approval, zero, positive))
        self.assertEqual([fact.normalized for fact in (approval, zero, positive)], [300, 0, 5])
        self.assertIn(approval.fact_id, ledger.resolved_ids)
        conflict, = ledger.conflicts
        self.assertEqual(conflict.code, "grid_authority")
        self.assertCountEqual(conflict.candidate_ids, (zero.fact_id, positive.fact_id))
        self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
        self.assertTrue(bound.holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "grid_authority"):
            check_documents(bound)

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

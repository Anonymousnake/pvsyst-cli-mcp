"""Check the public package boundaries with original source bytes and no simulator."""

from dataclasses import replace
import unittest

from pvsyst_auto import decision, intake


class CoreHandoffTests(unittest.TestCase):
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

"""Regression coverage for issue #335 findings 1, 3, 4 and 6."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from pvsyst_auto.components._pan_text import _parse_interleaved_header
from pvsyst_auto.scene.terrain import project_lonlat_to_enu
from pvsyst_auto.workflows.repower_ops import apply_losses_multi


class AntimeridianTests(unittest.TestCase):
    def test_circular_mean_centres_the_site_and_wraps_both_longitudes(self):
        west, east = project_lonlat_to_enu([(179.9, 0, 11), (-179.9, 0, 15)])
        self.assertAlmostEqual(west[0], -11119.5, delta=0.1)
        self.assertAlmostEqual(east[0], 11119.5, delta=0.1)
        self.assertEqual(west[1:], (0, 11))
        self.assertEqual(east[1:], (0, 15))

    def test_explicit_origins_wrap_in_both_directions_at_nonzero_latitude(self):
        for origin, longitude, east_m in [(179.9, -179.9, 11119.5), (-179.9, 179.9, -11119.5)]:
            with self.subTest(origin=origin):
                point, = project_lonlat_to_enu([(longitude, 60, 42)], origin_lon=origin, origin_lat=60)
                self.assertAlmostEqual(point[0], east_m, delta=0.1)
                self.assertEqual(point[1:], (0, 42))


class PanHeaderTests(unittest.TestCase):
    def test_short_and_malformed_condition_headers_are_not_groups(self):
        for row in ("", "STC", "Testing Condition | STC", "| NOCT |", "STC STC", "STC | other"):
            with self.subTest(row=row):
                self.assertIsNone(_parse_interleaved_header(row, 0))
        self.assertIsNone(_parse_interleaved_header("STC NOCT", 2))
        self.assertIsNone(_parse_interleaved_header("STC NOCT NOCT STC", 2))

    def test_without_model_row_detects_one_group_or_shortest_repeating_group(self):
        self.assertEqual(_parse_interleaved_header("Testing Condition | STC | NOCT", 0), (2, 0))
        self.assertEqual(_parse_interleaved_header("NMOT STC NMOT STC", 0), (2, 1))
        self.assertEqual(_parse_interleaved_header("STC NOCT BNPI STC NOCT BNPI", 2), (3, 0))


class RepowerLossTests(unittest.TestCase):
    variant = """PVObject_PVMainArray=pvMainArray
  Flags=$00140001
  UFactor=20.0
  PVObject_=pvSubArray
    Flags=$00140002
    LIDLoss=1.0
    PMismMPP=2.0
    PQualityModU=3.0
    PQualityModI=3.0
    PQualityModP=3.0
  End of PVObject pvSubArray
End of PVObject pvMainArray
"""

    def test_missing_fields_identify_the_key_without_partial_mutation(self):
        for field, loss in (
            ("UFactor", "UFactor"), ("LIDLoss", "LIDLoss"), ("PMismMPP", "PMismMPP"),
            ("PQualityModU", "ModuleQualityLoss"), ("PQualityModI", "ModuleQualityLoss"),
            ("PQualityModP", "ModuleQualityLoss"), ("Flags", "PMismMPP"), ("Flags", "ModuleQualityLoss"),
        ):
            with self.subTest(field=field, loss=loss):
                indent = "  " if field == "UFactor" else "    "
                lines = [line for line in self.variant.splitlines(keepends=True)
                         if not line.startswith(f"{indent}{field}=")]
                original = list(lines)
                with self.assertRaisesRegex(ValueError, rf"missing {field}\b"):
                    apply_losses_multi(lines, {loss: 25 if loss == "UFactor" else 1.5})
                self.assertEqual(lines, original)

    def test_complete_variant_updates_requested_losses_and_only_the_subarray_mask(self):
        lines = self.variant.splitlines(keepends=True)
        updated = apply_losses_multi(lines, {"UFactor": 25, "PMismMPP": 1.5, "ModuleQualityLoss": -1})
        self.assertEqual("".join(lines), self.variant)
        text = "".join(updated)
        for expected in ("Flags=$00140001", "Flags=$00000002", "UFactor=25.000", "PMismMPP=1.500",
                         "PQualityModU=-1.000", "PQualityModI=-1.000", "PQualityModP=-1.000", "LIDLoss=1.0"):
            self.assertIn(expected, text)


class ReleaseWorkflowTests(unittest.TestCase):
    def test_only_manual_macos_backfills_allow_existing_distributions(self):
        workflow = Path(__file__).resolve().parents[3] / ".github/workflows/publish-pypi.yml"
        jobs = re.split(r"(?m)^  ([\w-]+):\s*$", workflow.read_text(encoding="utf-8").split("\njobs:\n", 1)[1])
        bodies = dict(zip(jobs[1::2], jobs[2::2]))
        expected = "${{ github.event_name == 'workflow_dispatch' && inputs.include_macos }}"
        for job in ("publish-testpypi", "publish-pypi"):
            with self.subTest(job=job):
                self.assertEqual(re.findall(r"(?m)^ +skip-existing: (.+)$", bodies[job]), [expected])


if __name__ == "__main__":
    unittest.main()

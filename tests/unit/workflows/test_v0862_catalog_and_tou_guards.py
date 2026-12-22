"""Regression checks for issue #318 catalog current limits and TOU timestamps."""
from __future__ import annotations

from datetime import datetime
import unittest
from unittest.mock import patch

from pvsyst_auto.engineering._economics_monthly_tou import _check_stamp
from pvsyst_auto.engineering.catalog_selection import (
    _build_gap_specification,
    _evaluate_ond_candidate,
)


class CatalogCurrentTests(unittest.TestCase):
    def setUp(self):
        self.common = dict(
            pan_specs=dict(pnom_w=400, voc_v=50, vmp_v=40, imp_a=10, isc_a=12, vmax_iec_v=1500),
            pan_temps=(-0.3, -0.4, 0.1),
            temp_plan=dict(design_min_ambient_c=-10, min_operating_c=0, max_operating_c=75),
            bifacial_info=dict(current_factor=1.25), target_dc_kw=10,
            voltage_standard="IEC", min_dc_ac_ratio=0.9, max_dc_ac_ratio=1.35,
            ac_voltage_v=None, phases=None, orientation_count=1,
        )
        self.ond_specs = dict(pnom_ac_kw=10, vmpp_min_v=200, vmpp_max_v=800, vabs_max_v=1000,
                              nb_mppt=2, nb_inputs=4, idc_max_per_mppt_a=25, isc_max_per_mppt_a=14)

    def evaluate(self):
        return _evaluate_ond_candidate(**self.common, ond_id="test", ond_entry={"specs": self.ond_specs},
                                       ond_norm={}, capacity_tolerance_pct=8, scenario="ci")

    def test_gap_current_matches_candidate_plus_margin(self):
        for alpha, hot, expected in ((0.1, 75, 15.75), (-0.1, 75, 15), (0.1, 20, 15)):
            with self.subTest(alpha=alpha, hot=hot):
                self.common["pan_temps"] = (-0.3, -0.4, alpha)
                self.common["temp_plan"]["max_operating_c"] = hot
                candidate, reasons = self.evaluate()
                self.assertIsNone(candidate)
                self.assertEqual([r["code"] for r in reasons], ["MPPT_ISC_EXCEEDED"])
                candidate_isc = reasons[0]["observed"]
                self.assertAlmostEqual(candidate_isc, expected)
                gap = _build_gap_specification(**self.common, rejected_candidates=[])
                self.assertEqual(gap["required_min_isc_per_mppt_a"], round(1.05 * candidate_isc, 2))

    def test_nonpositive_module_currents_rejected(self):
        for field in ("imp_a", "isc_a"):
            for value in (0, -1):
                with self.subTest(field=field, value=value):
                    with patch.dict(self.common["pan_specs"], {field: value}):
                        candidate, reasons = self.evaluate()
                    self.assertIsNone(candidate)
                    self.assertEqual([r["code"] for r in reasons], ["INVALID_MODULE_CURRENT"])


class LoadTimestampTests(unittest.TestCase):
    def test_accept_iso_and_legacy(self):
        stamp = datetime(2024, 1, 1)
        for raw in ("2024-01-01T00:00:00.000", "2024-01-01 00:00:00.000",
                    "01.01.2024 00:00", "01/01/2024 00:00"):
            with self.subTest(raw=raw):
                _check_stamp(raw, stamp)

    def test_match_exact_microseconds(self):
        stamp = datetime(2024, 1, 1, microsecond=500001)
        _check_stamp("2024-01-01 00:00:00.500001", stamp)
        with self.assertRaisesRegex(ValueError, "not aligned"):
            _check_stamp("2024-01-01 00:00:00.500000", stamp)

    def test_reject_misalignment_and_timezones(self):
        for raw in ("2024-01-01T00:00:00.500", "2024-01-01 00:00:00.500", "01/01/2024 00:01",
                    "2024-01-01T00:00:00.000+00:00", "2024-01-01 00:00:00-05:00",
                    "2024-01-01T00:00:00Z", ""):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "not aligned"):
                _check_stamp(raw, datetime(2024, 1, 1))

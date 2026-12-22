"""Regression coverage for issue #318's project input guards."""
from __future__ import annotations

import re
import unittest
from unittest.mock import patch

from pvsyst_auto.project import template, variant_updates


class ProjectValidationGuardTests(unittest.TestCase):
    @staticmethod
    def allocation(oid):
        return dict(orientation_id=oid, n_mod_serie=20, n_string_ch=1, n_inverter=1, n_inv_mppt=1)

    def compile_allocations(self, second, first=None):
        return template.synthesize_utility_project(
            None, site_name="Test.SIT", met_name="Test.MET", independent_mppt=True,
            sub_orientations=[dict(tilt_deg=20, azimuth_deg=-30), dict(tilt_deg=20, azimuth_deg=30)],
            subarray_allocations=[self.allocation(1) if first is None else first, second],
        )

    def test_non_object_allocation(self):
        with self.assertRaisesRegex(ValueError, r"^subarray_allocations\[1\] must be an object$"):
            self.compile_allocations("bad")

    def test_invalid_sharing_id(self):
        msg = "subarray_allocations[1].power_sharing_inverter_id must be -1 or a non-negative integer"
        for value in (True, -2, 1.5, "0"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^" + re.escape(msg) + "$"):
                self.compile_allocations(dict(self.allocation(2), power_sharing_inverter_id=value))

    def test_valid_sharing_ids_preserved(self):
        for value in (-1, 0, 2):
            with self.subTest(value=value), patch.object(template, "synthesize_project_and_variant", return_value={}) as writer:
                first = self.allocation(1)
                if value >= 0:
                    first["power_sharing_inverter_id"] = value
                result = self.compile_allocations(dict(self.allocation(2), power_sharing_inverter_id=value), first)
                for records in (writer.call_args.kwargs["subarrays"], result["utility_summary"]["subarray_allocations"]):
                    self.assertEqual([row["power_sharing_inverter_id"] for row in records], [value, value])

    def test_auxiliary_rejected_before_store_access(self):
        for value in ("bad", [1], 123):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^auxiliary_updates must be an object$"):
                variant_updates.update_parameters(None, "Test.PRJ", "VC0", auxiliary_updates=value)

    def test_other_dict_controls_rejected_before_store_access(self):
        for key in ("bifacial_updates", "power_controls_updates", "native_economics_updates"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"^{key} must be an object$"):
                variant_updates.update_parameters(None, "Test.PRJ", "VC0", **{key: False})

    def test_valid_removal_and_scalar_controls(self):
        for controls in ({"auxiliary_updates": {"mode": "none"}, "grid_limit_updates": {"mode": "constant"}},
                         {"ageing_enabled": False, "auxiliary_updates": None}):
            with self.subTest(controls=controls):
                variant_updates._validate_request(
                    None, requested=(), generator_updates=None, dry_run=True, add_utf8_bom=False,
                    variant_name=None, power_sharing_enabled=None, independent_mppt_enabled=None,
                    control_params=controls,
                )

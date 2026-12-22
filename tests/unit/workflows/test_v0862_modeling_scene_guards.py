"""Regression tests for modeling edit, shared MPPT power and roof-plane guards."""
from __future__ import annotations

import unittest
from pathlib import Path

from pvsyst_auto.modeling._mppt_allocation import allocate_uneven_mppt_subarrays
from pvsyst_auto.modeling.patch import validate_edit_payload
from pvsyst_auto.scene._roof_dxf_planes import resolve_dxf_multiplane_bundle


class ModelingSceneGuardTests(unittest.TestCase):
    def test_invalid_obstacle_names_report_only_the_bad_field(self) -> None:
        for name in (["bad"], {"k": "v"}):
            for op in ("add_obstacle", "set_obstacle_height", "remove_obstacle"):
                with self.subTest(op=op, name=name):
                    invalid = {"op": op, "obstacle": {"name": name} if op == "add_obstacle" else name}
                    if op == "set_obstacle_height":
                        invalid["height_m"] = 1.0
                    # A non-string must not shadow a valid name by being coerced to str.
                    valid = {"op": "remove_obstacle", "obstacle": str(name)}
                    _, _, diagnostics = validate_edit_payload({
                        "expected_design_digest": "digest", "ops": [invalid, valid],
                    })
                    self.assertEqual([d.field for d in diagnostics], ["edit.ops[0].obstacle"])
                    self.assertTrue(diagnostics[0].blocking)
                    self.assertIn("invalid_edit:", diagnostics[0].message)

    def test_shared_mppt_weighted_power(self) -> None:
        for high, low, rated, expected in (
            (2, 3, 100.0, (28.58, 14.28)),
            (2, 2, 50.01, (16.67, 8.335)),
        ):
            with self.subTest(high=high, low=low, rated=rated):
                rows, _ = allocate_uneven_mppt_subarrays(
                    n_mod_serie=10, n_string_ch=2 * high + low, n_inverter=1,
                    mppt_per_inverter=high + low, ac_kw_per_inverter=rated, orientation_id=1,
                )
                self.assertEqual([r["n_inv_mppt"] for r in rows], [high, low])
                self.assertEqual(tuple(r["pnom_ac_in_mppt"] for r in rows), expected)
                total = sum(r["n_inv_mppt"] * r["pnom_ac_in_mppt"] for r in rows)
                self.assertLess(abs(total - rated), 1e-3)
                if rated == 100.0:
                    self.assertAlmostEqual(total, rated, delta=1e-9)

    def test_non_object_roof_planes_rejected_before_dxf_access(self) -> None:
        for bad in ("not-a-dict", 123):
            for roles in ({}, {"dxf_layers": {"obstacles": "Obstacles"}}):
                with self.subTest(bad=bad, roles=roles):
                    cfg = {"planes": [{"dxf_layer": "Roof"}, bad], "dxf_name": "missing.dxf", **roles}
                    with self.assertRaisesRegex(ValueError, "^Each roof plane must be an object$"):
                        resolve_dxf_multiplane_bundle(Path("."), cfg)

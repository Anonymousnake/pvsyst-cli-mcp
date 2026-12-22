"""Regression tests for issue #318's circuit, retry, and shard guards."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto.workflows import _shard_delivery, closed_loop_verify, house_auto


class WorkflowGuardsTest(unittest.TestCase):
    keys = ("n_inverter", "n_string_ch", "n_inv_mppt")
    problem = "Subarray 7 requires positive n_inverter, n_string_ch, and n_inv_mppt"

    def test_verify_requires_strictly_positive_integer_counts(self):
        row = dict.fromkeys(self.keys, 1)
        row.update(subarray_id=7, independent_mppt=True)
        for field, negative in zip(self.keys, (-1, -4, -2)):
            for value in (0, negative, True, False, 1.2, "2"):
                for gid in (-1, 0):
                    with self.subTest(field=field, value=value, gid=gid):
                        invalid = {**row, field: value, "power_sharing_inverter_id": gid}
                        with self.assertRaisesRegex(ValueError, "^" + self.problem + "$"):
                            house_auto.verify_roof_circuit(
                                [invalid], ond_ac_kw=10.0, nb_mppt=2, max_parallel=2)

    def test_hydration_rejects_bad_counts_before_component_lookup(self):
        for key in self.keys:
            for value in (0, -1, True):
                with self.subTest(key=key, value=value):
                    req = {"auto_layout": {}, "subarrays": [{"subarray_id": 7, key: value}]}
                    with self.assertRaisesRegex(ValueError, "^" + self.problem + "$"):
                        house_auto.hydrate_house_auto_layout(None, None, req)

    def test_hydration_preserves_omitted_count_defaults(self):
        planned = dict(house={}, layout={}, obstacles=None, shading_mode=None,
                       string_layout=None, orientations=[], summary={})
        limits = {"pnom_ac_kw": 10.0, "nb_mppt": 2}
        for overrides, expected in (({}, (1, 1, 1)), ({"n_string_ch": 2, "independent_mppt": True}, (1, 2, 2))):
            with self.subTest(overrides=overrides), (
                patch.object(house_auto, "_resolve_auto_layout_inputs", return_value=({}, 8, None, None))
            ), patch.object(house_auto, "_plan_auto_layout_dispatch", return_value=planned), patch.object(
                house_auto, "_validate_pan_ond_envelope", return_value=(limits, 8, 1)
            ), patch.object(house_auto, "verify_roof_circuit", wraps=house_auto.verify_roof_circuit) as verify:
                req = {"auto_layout": {"electrical_bom": False}, "subarrays": [{"subarray_id": 7, **overrides}]}
                house_auto.hydrate_house_auto_layout(SimpleNamespace(workspace=None), None, req)
                verify.assert_called_once()
                normalized = verify.call_args.args[0][0]
                self.assertEqual(tuple(normalized[k] for k in self.keys), expected)

    def test_lower_trigger_loss_requires_no_extra_yellows(self):
        proposal = {"should_retry": True, "trigger_code": "IL_Vmax"}
        base = dict(red_count=1, yellow_count=1, red_flags=[{"code": "same"}],
                    bounded_retry_proposal=proposal, traffic_light="red", confidence_tier="blocked")
        for yellows, expected in ((2, "A"), (1, "B"), (0, "B")):
            with self.subTest(yellows=yellows), patch.object(
                closed_loop_verify, "evaluate_verification_gate",
                side_effect=[base, {**base, "yellow_count": yellows}],
            ):
                result = closed_loop_verify.run_closed_loop_verification(
                    baseline_diagnostics={"findings": [{"code": "IL_Vmax", "observed": 3.0}]},
                    retry_executor=lambda _: {"diagnostics": {"findings": [{"code": "IL_Vmax", "observed": 2.0}]}},
                )
                self.assertEqual(result["recommended_variant"], expected)
                self.assertEqual(result["ab_comparison"]["gate_improved"], expected == "B")

    def test_shard_native_fallback_excludes_booleans(self):
        inventory = SimpleNamespace(coverage=[], snapshots={})
        valid = dict(NModSerie=1, NStringCh=1, NoOrientation=0, NoOrientation2=1)
        for overrides, counts in (
            ({}, (1, 2)), ({"NModSerie": True}, (None, 2)), ({"NStringCh": True}, (None, 2)),
            ({"NoOrientation": True}, (1, None)), ({"NoOrientation2": True}, (1, 1)),
        ):
            with self.subTest(overrides=overrides), patch.object(
                _shard_delivery, "_saved_arrays", return_value=[{**valid, **overrides}]
            ):
                entry = _shard_delivery._entry({"project": "demo"}, {}, [], {}, inventory)
                self.assertEqual((entry.module_count, entry.orientation_count), counts)

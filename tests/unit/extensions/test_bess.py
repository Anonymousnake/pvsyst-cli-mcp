"""Pure unit coverage for the quarantined BESS wrapper."""

from dataclasses import FrozenInstanceError
from unittest.mock import patch
import unittest

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import OfflineProvider, build_service, maintenance_extension
from pvsyst_auto.extensions import BessInputs as PublicInputs, ElectricalBom
from pvsyst_auto.extensions import bess


class BessUnitTests(unittest.TestCase):
    def setUp(self):
        self.inputs = bess.BessInputs(
            0.5, (1, 1), (0, 0), (1, 1), (12, 13), (12.0, 0.0), (2.0, 8.0), True,
            soc_min_f=0.0, soc_max_f=1.0, soc_init_f=0.0, reserve_f=0.0, rte=0.81,
            allow_grid_ch=False, peak_limit_cfg=2.0, margin=1.0, has_dc=False,
            win_flags=bytes(624), base_month_peaks=(0.0,) * 13, max_load=8.0,
        )

    def test_inputs_are_immutable_and_reject_misaligned_or_unsupported_strategy(self):
        with self.assertRaises(FrozenInstanceError):
            self.inputs.dt = 1.0
        with self.assertRaisesRegex(ValueError, "identical lengths"):
            bess.BessInputs(1.0, (1,), (0, 0), (1, 1), (12, 13), (1.0, 0.0), (1.0, 1.0), True)
        with self.assertRaisesRegex(ValueError, "strategy_code"):
            bess.dispatch_tou_peak_shaving(self.inputs, strategy_code=1)

    def test_omitted_and_explicit_zero_capacity_have_identical_native_energy(self):
        raw = ([1.0, -2.0], [0.0] * 13)
        with patch.object(bess, "_tou_kernel", return_value=raw) as native:
            omitted = bess.dispatch_tou_peak_shaving(self.inputs)
            explicit = bess.dispatch_tou_peak_shaving(self.inputs, bess_kwh=0.0, pcs_kw=99.0)
        self.assertEqual(omitted.energy, explicit.energy)
        self.assertEqual(omitted.monthly_peaks, explicit.monthly_peaks)
        self.assertEqual(omitted.bess_kwh, explicit.bess_kwh)
        self.assertEqual(omitted.pcs_kw, explicit.pcs_kw)
        self.assertEqual(native.call_count, 2)
        self.assertEqual(native.call_args_list[0], native.call_args_list[1])

    def test_dc_dispatch_and_sweep_preserve_native_order(self):
        dc_raw = ([1.0, 2.0], [0.0] * 13)
        sweep_raw = [([3.0], [0.0] * 13), ([4.0], [1.0] + [0.0] * 12)]
        with patch.object(bess, "_dc_kernel", return_value=dc_raw) as dc, \
                patch.object(bess, "_sweep_kernel", return_value=sweep_raw) as sweep:
            result = bess.dispatch_dc_coupled(self.inputs, (0.0, 1.0), bess_kwh=6.0,
                                              pcs_kw=8.0, dc_dc_eff=1.0, inv_eff=1.0,
                                              ac_limit_kw=8.0, strategy_code=0)
            candidates = ((5.0, 10.0, 3, False), (0.0, 0.0, 0, False))
            screened = bess.sweep_bess_batch(self.inputs, candidates)
        self.assertEqual(result.coupling, "dc")
        self.assertEqual(result.strategy, "self_consumption")
        self.assertEqual(dc.call_count, 1)
        self.assertEqual(screened.candidates, candidates)
        self.assertEqual(tuple(item.energy for item in screened.results), ((3.0,), (4.0,)))
        self.assertTrue(screened.screening)
        self.assertFalse(screened.verified)
        self.assertIsNone(screened.selected_id)
        self.assertEqual(screened.holds, domain.HoldSet(()))
        self.assertEqual(sweep.call_count, 1)

    def test_ac_strategy_zero_uses_self_consumption_kernel_path(self):
        raw = [([2.0], [0.0] * 13)]
        with patch.object(bess, "_sweep_kernel", return_value=raw) as native:
            result = bess.dispatch_tou_peak_shaving(self.inputs, bess_kwh=4.0, pcs_kw=2.0,
                                                    strategy_code=0)
        self.assertEqual(result.strategy, "self_consumption")
        self.assertEqual(result.energy, (2.0,))
        self.assertEqual(native.call_count, 1)

    def test_settlement_facade_delegates_to_authoritative_engine(self):
        receipt = object.__new__(domain.NativeReceipt)
        schedule = object.__new__(bess.TariffSchedule)
        expected = object()
        with patch.object(bess, "settle_columnar_year1", return_value=expected) as settle:
            actual = bess.settle_bess_year1(receipt, schedule=schedule, load=None)
        self.assertIs(actual, expected)
        settle.assert_called_once_with(receipt, schedule=schedule, load=None)


class ExtensionCompositionTests(unittest.TestCase):
    def test_only_explicit_maintenance_extensions_are_wired(self):
        self.assertIs(maintenance_extension("bess").BessInputs, PublicInputs)
        self.assertIs(maintenance_extension("bom").ElectricalBom, ElectricalBom)
        provider = OfflineProvider()
        self.assertFalse(build_service(provider).extensions)
        enabled = build_service(provider, extensions=("bess", "bom"))
        self.assertEqual(set(enabled.extensions), {"bess", "bom"})
        with self.assertRaises(TypeError):
            enabled.extensions["extra"] = None
        with self.assertRaisesRegex(ValueError, "unknown"):
            build_service(provider, extensions=("trading",))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            build_service(provider, extensions=("bom", "bom"))


if __name__ == "__main__":
    unittest.main()

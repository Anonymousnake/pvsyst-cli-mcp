"""Compiled-wheel coverage for the retained AC/DC BESS kernels."""

from dataclasses import replace
import unittest

from pvsyst_auto.extensions.bess import (
    BessInputs, dispatch_dc_coupled, dispatch_tou_peak_shaving, sweep_bess_batch,
)


class BessKernelTests(unittest.TestCase):
    def setUp(self):
        self.inputs = BessInputs(
            0.5, (1, 1), (0, 0), (1, 1), (12, 13), (12.0, 0.0), (2.0, 8.0), True,
            soc_min_f=0.0, soc_max_f=1.0, soc_init_f=0.0, reserve_f=0.0, rte=0.81,
            allow_grid_ch=False, peak_limit_cfg=2.0, margin=1.0, has_dc=False,
            win_flags=bytes(624), base_month_peaks=(0.0,) * 13, max_load=8.0,
        )

    def test_ac_dispatch_zero_capacity_matches_omitted_storage(self):
        omitted = dispatch_tou_peak_shaving(self.inputs)
        explicit = dispatch_tou_peak_shaving(self.inputs, bess_kwh=0.0, pcs_kw=10.0)
        self.assertEqual(omitted.energy, explicit.energy)
        self.assertEqual(omitted.monthly_peaks, explicit.monthly_peaks)

    def test_dc_dispatch_and_screening_sweep_use_retained_strategy_codes(self):
        dc_inputs = replace(self.inputs, dt=1.0, load_kw=(8.0, 6.0), rte=1.0)
        dc = dispatch_dc_coupled(
            dc_inputs, (2.0, 0.0), bess_kwh=6.0, pcs_kw=8.0, dc_dc_eff=1.0,
            inv_eff=1.0, ac_limit_kw=8.0, strategy_code=0,
        )
        self.assertEqual(dc.energy, (0.0, 0.0, 14.0, 6.0, 6.0, 6.0, 6.0, 6.0, 6.0, 0.0, 6.0))
        sweep = sweep_bess_batch(self.inputs, ((5.0, 10.0, 3, False), (0.0, 0.0, 0, False)))
        self.assertEqual(len(sweep.results), 2)
        self.assertEqual(sweep.results[0].strategy_code, 3)
        self.assertEqual(sweep.results[1].strategy_code, 0)
        self.assertIsNone(sweep.selected_id)


if __name__ == "__main__":
    unittest.main()

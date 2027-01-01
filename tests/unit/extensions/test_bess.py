"""Pure unit coverage for the quarantined BESS wrapper."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import OfflineProvider, build_operations, build_service, maintenance_extension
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

    def _receipt(self):
        stamps = (167400, 169200)
        values = {"E_Grid": (3, 0), "EOutInv": (3.5, 0), "IL_Pmax": (0.5, 0)}
        series = tuple(domain.IntervalSeries(k, "kWh", stamps, v) for k, v in values.items())
        offset = SimpleNamespace(field="utc_offset_minutes", normalized=60, applicability="site",
                                 fact_id="tz", source_id="site", revision="1", model_column="site", context="site")
        ledger = SimpleNamespace(facts=(offset,), resolved_ids=("tz",), scope="site")
        output = SimpleNamespace(cadence_seconds=1800, calendar="gregorian")
        model = SimpleNamespace(spec=SimpleNamespace(ledger=ledger))
        receipt = object.__new__(domain.NativeReceipt)
        object.__setattr__(receipt, "execution", SimpleNamespace(output=output, model=model))
        object.__setattr__(receipt, "readback", SimpleNamespace(series=series))
        return receipt

    def test_local_tou_and_incremental_cashflow(self):
        receipt = self._receipt()
        load = domain.LoadSeries("a" * 64, receipt.readback.series[0].timestamps_utc, 1800, (2, 8))
        peak = domain.TariffPeriodSpec(day_type="weekend", end_hour=1, import_rate=2)
        pricing = domain.PricingSpec(export_rate=0.2, import_rate=1, periods=(peak,), demand_rate_per_kw=3,
                                     capex=10, annual_opex=0, discount_rate=0, study_years=1)
        spec = dict(bess_kwh=4, pcs_kw=3, cost_per_kwh=1, cost_per_kw=2)
        raw = ([0.5, 3, 2.5, 1.5, 1, 1.1, 1.5, 0, 1.1], [0, 6] + [0] * 11)
        with patch.object(bess, "_tou_kernel", return_value=raw) as kernel:
            row = bess.evaluate_bess(receipt, spec, pricing=pricing, load=load)
        args = kernel.call_args.args
        self.assertEqual(args[:6], (0.5, (19700102, 19700103), (0, 1), (1, 1), (23, 0), (6, 0)))
        self.assertEqual((args[21][71:73], args[22][1], row["monthly_peaks_kw"]), (bytes([1, 2]), 8, raw[1][1:]))
        self.assertEqual(row["energy_accounting"]["equivalent_full_cycles"], 0.25)
        self.assertEqual({p["kind"] for p in row["provenance"]}, {"system_default", "user_assumption"})
        money = row["economics"]
        self.assertEqual((money["year1_revenue"], money["npv"], money["incremental_npv"]), (9.1, -11.05, -2.45))
        self.assertEqual((money["irr_pct"], money["lcoe"]), (-55.25, 8.06))

    def test_dc_delta_excludes_ac_losses_and_preserves_zero_limit(self):
        receipt = self._receipt()
        spec = dict(coupling="dc", energy_kwh=0, power_kw=0)
        raw = ([3.5] + [0] * 10, [0] * 13)
        with patch.object(bess, "_dc_kernel", return_value=raw) as kernel:
            row = bess.evaluate_bess(receipt, spec, pricing=domain.PricingSpec(export_rate=1))
            kernel.return_value = ([0] * 11, [0] * 13)
            zero = bess.evaluate_bess(receipt, dict(spec, ac_limit_kw=0.0))
        money = row["economics"]
        self.assertEqual((money["year1_revenue"], money["incremental_year1_revenue"]), (3, 0))
        limit = next(p for p in zero["provenance"] if p["parameter"] == "bess.ac_limit_kw")
        self.assertEqual((kernel.call_args.args[18], limit["kind"]), (0.0, "user_assumption"))

    def test_dc_accounting_and_ordered_screening(self):
        receipt = self._receipt()
        case = dict(energy_kwh=5, power_kw=3)
        with patch.object(bess, "_dc_kernel", return_value=(list(range(11)), [0] * 13)) as kernel:
            result = bess.evaluate_bess(receipt, dict(case, coupling="dc"))
        self.assertEqual(kernel.call_args.args[5:8], ((7, 0), (1, 0), (0, 0)))
        energy = result["energy_accounting"]
        self.assertEqual((energy["clipping_recovered_kwh"], energy["baseline_clipped_kwh"], energy["grid_charge_kwh"]),
                         (7, 8, 9))
        with patch.object(bess, "_sweep_kernel", return_value=[(list(range(9)), [0] * 13)] * 2):
            sweep = bess.evaluate_bess(receipt, dict(candidates=[case, dict(case, energy_kwh=1)]))
        self.assertEqual([row["energy_kwh"] for row in sweep["candidates"]], [5, 1])
        self.assertEqual((sweep["screening"], sweep["verified"], sweep["selected_id"]), (True, False, None))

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
        self.assertTrue(callable(maintenance_extension("routing").plan_siting_candidate))
        provider = OfflineProvider()
        self.assertFalse(build_service(provider).extensions)
        self.assertEqual(set(build_operations(provider=provider).service.extensions), {"bess", "bom", "routing"})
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

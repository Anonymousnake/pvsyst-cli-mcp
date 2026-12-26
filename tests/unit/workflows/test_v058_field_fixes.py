"""Offline unit tests for v0.58.0 Round-2 field-test fixes (7 items)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.api.schemas import SingleDesignRequest
from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy._bess_auto_sp import resolve_bess_pack_counts
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.modeling._mppt_allocation import allocate_uneven_mppt_subarrays
from pvsyst_auto.native.builtin_btr import (
    assess_btr_compatibility,
    lookup_builtin_btr,
    parse_btr_electrical,
)
from pvsyst_auto.native.cli import PVsystError, build_sfi
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import annual_summary
from pvsyst_auto.workflows.design import simulate_design
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


class _CountingBrokenCli(FakeCliBase):
    """Fake CLI that counts every native preflight / command call and fails if touched."""

    def __init__(self, ws: Path) -> None:
        super().__init__(ws, version="8.1.7")
        self.cli_calls = 0

    def version(self, *args, **kwargs) -> str:
        self.cli_calls += 1
        raise PVsystError("CLI binary should not be called")

    def help(self, *args, **kwargs):
        self.cli_calls += 1
        raise PVsystError("CLI binary should not be called")

    def license_info(self):
        self.cli_calls += 1
        raise PVsystError("CLI binary should not be called")


def _seed_central_ws(test: unittest.TestCase) -> tuple[Path, VariantStore, FakeCliBase]:
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    ws = init_workspace(Path(folder.name) / "PVsyst8.1_Data")
    pan = synthesize_pan_from_datasheet(
        manufacturer="Ramagundam", model="Poly-225W", pnom_w=225.0,
        isc_a=8.09, voc_v=36.42, imp_a=7.58, vmp_v=29.7,
        width_m=0.992, height_m=1.640,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="ABB", model="PVS800-57-0630kW-B", pnom_ac_kw=630.0, pmax_ac_kw=630.0,
        vmpp_min_v=525.0, vmpp_max_v=825.0, vabs_max_v=1100.0,
        nb_mppt=1, nb_inputs=120, idc_max_a=1230.0, effic_max_pct=98.6, effic_euro_pct=98.2,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "Ram_225W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "ABB_630kW.OND", ond)
    write_utf8_crlf(
        ws / "Sites" / "Ram.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=Ram\n  Country=IN\n  Latitude=18.75\n  Longitude=79.46\n  Altitude=169.0\n  TimeZone=5.5\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "Ram.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Ram\n  Year=2014\n"
        + "\n".join(f"2014/{m:02d}/01 00:00,0,25" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    store = VariantStore(ws, ComponentStore(ws))
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, store, cli


class V058FieldFixesTests(unittest.TestCase):
    def test_1_build_sfi_deduplicates_variables_while_annual_summary_rejects_dup_csv(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name)
        sfi_path = build_sfi(
            tmp / "dedup.SFI",
            ["viGlobHor", "viGlobInc", "viE_Grid", "viGlobHor", "viDiffHor", "viE_Grid"],
        )
        text = sfi_path.read_text(encoding="utf-8")
        self.assertIn("VarIdentWr=viGlobHor,viGlobInc,viE_Grid,viDiffHor,", text)
        self.assertEqual(text.count("viGlobHor"), 1)

        dup_csv = tmp / "dup_headers.csv"
        dup_csv.write_text(
            "PVsyst test\n\n\n\n\n\n\n\n\n\n"
            "date;GlobHor;GlobHor;E_Grid\n"
            ";W/m2;W/m2;kW\n"
            "01/01/24 00:00;0;0;0\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            annual_summary(dup_csv, 2024, 100.0)

    def test_2_btr_block_factoring_and_compatibility_and_soc_warnings(self):
        # 40S NMC (148 V) -> factors into 20x2 (74.0 V/block)
        txt40, meta40 = synthesize_btr_from_datasheet(
            manufacturer="Tesla", model="PP40S", chemistry="NMC",
            n_cells_s=40, nominal_voltage_v=148.0, capacity_ah=287.5,
        )
        self.assertEqual((meta40["n_cells_per_block"], meta40["n_blocks_s"]), (20, 2))
        self.assertIn("NCellSerie=20", txt40)
        self.assertIn("NBlockSerie=2", txt40)
        info40 = parse_btr_electrical(txt40)
        self.assertEqual(assess_btr_compatibility(info40, battery_name="PP40S.BTR", soc_min=0.10, soc_max=0.95), [])
        # Variant SOC window wider than BTR SOCLD..SOCLG emits advisory warning without raising
        soc_warns = assess_btr_compatibility(info40, battery_name="PP40S.BTR", soc_min=0.05, soc_max=0.95)
        self.assertEqual(len(soc_warns), 1)
        self.assertIn("SOCLD..SOCLG", soc_warns[0])

        # 203S NMC (751.1 V) -> exact factorization 7x29 (25.9 V/block), zero voltage distortion
        txt203, meta203 = synthesize_btr_from_datasheet(
            manufacturer="Tesla", model="PP203S", chemistry="NMC",
            n_cells_s=203, nominal_voltage_v=751.1, capacity_ah=287.5,
        )
        self.assertEqual((meta203["n_cells_per_block"], meta203["n_blocks_s"]), (7, 29))
        self.assertIn("NCellSerie=7", txt203)
        self.assertIn("NBlockSerie=29", txt203)

        # Voltage-only request rounding to prime 199S snaps cleanly to nearest factorable topology
        _, meta_snap = synthesize_btr_from_datasheet(
            manufacturer="Test", model="PrimeSnap", chemistry="NMC",
            nominal_voltage_v=199 * 3.65, capacity_ah=200.0,
        )
        self.assertIn("voltage_snap_note", meta_snap)
        self.assertLessEqual(meta_snap["n_cells_per_block"], 21)
        self.assertGreaterEqual(meta_snap["n_cells_per_block"], 2)

        # Explicit prime cell count fails fast with nearby factorable suggestions
        with self.assertRaisesRegex(ValueError, "Nearby factorable"):
            synthesize_btr_from_datasheet(
                manufacturer="Test", model="BadPrime", chemistry="NMC",
                n_cells_s=199, capacity_ah=200.0,
            )

        # Existing high-voltage single-block workspace .BTR emits strong advisory warning; 1x203 rejected
        bad_info = {
            "category": "BatteryModule", "n_cell_serie": 40, "n_block_serie": 1, "v_nom_cell": 3.7, "v_max_charge_cell": 4.15,
        }
        hi_warns = assess_btr_compatibility(bad_info, battery_name="Legacy40S.BTR")
        self.assertEqual(len(hi_warns), 1)
        self.assertIn("80 V", hi_warns[0])
        # NCellSerie=1 x NBlockSerie=203 rejected
        bad_prime_info = {
            "category": "BatteryModule", "n_cell_serie": 1, "n_block_serie": 203, "v_nom_cell": 3.7,
        }
        with self.assertRaisesRegex(ValueError, "NCellSerie=1"):
            assess_btr_compatibility(bad_prime_info, battery_name="Legacy1x203.BTR")

        # Nearest factorable voltage snap ranks by actual voltage distance (197.58 V NMC -> 54S=197.1 V, NOT 52S=189.8 V)
        _, meta_near = synthesize_btr_from_datasheet(
            manufacturer="Test", model="Near54S", chemistry="NMC",
            nominal_voltage_v=53 * 3.65 + 1.5, capacity_ah=200.0,
        )
        self.assertEqual(meta_near["n_cells_s"], 54)

    def test_3_central_single_mppt_multi_inverter_uneven_split(self):
        allocs, note = allocate_uneven_mppt_subarrays(
            n_mod_serie=24, n_string_ch=1852, n_inverter=16, mppt_per_inverter=1,
            ac_kw_per_inverter=630.0, orientation_id=1,
            max_parallel_per_mppt=120, mppt_op_limit_a=1230.0, mod_op_a=7.58,
        )
        self.assertEqual(len(allocs), 2)
        self.assertEqual(sum(a["n_string_ch"] for a in allocs), 1852)
        self.assertEqual(sum(a["n_inverter"] for a in allocs), 16)
        self.assertTrue(all(a["power_sharing_inverter_id"] == -1 for a in allocs))
        self.assertIn("4 inv x 1 MPPT @ 115 str", note)
        self.assertIn("12 inv x 1 MPPT @ 116 str", note)

        # Strings < total_mppt must fail cleanly (no zero-string subarray)
        with self.assertRaisesRegex(ValueError, "smaller than total MPPTs"):
            allocate_uneven_mppt_subarrays(
                n_mod_serie=24, n_string_ch=10, n_inverter=16, mppt_per_inverter=1,
                ac_kw_per_inverter=630.0, orientation_id=1,
            )

        # End-to-end simulate_design dry_run with single unsplit 1852-string central inverter entry
        _, store, cli = _seed_central_ws(self)
        spec = {
            "scope": "ground_sheds",
            "new_project": "RamCentral1852.PRJ",
            "year": 2014,
            "target_dc_kw": 10000.8,
            "tilt": 18.75,
            "azimuth": 0.0,
            "sizing_mode": "strict",
            "subarrays": [{"orientation_id": 1, "n_mod_serie": 24, "n_string_ch": 1852, "n_inverter": 16, "n_inv_mppt": 16}],
            "module": {"file_name": "Ram_225W.PAN"},
            "inverter": {"file_name": "ABB_630kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ram.SIT", "met_name": "Ram.MET"},
            "ground_layout": {"model_mode": "unlimited", "pitch_m": 4.0},
        }
        dry = simulate_design(cli, store, spec=spec, dry_run=True)
        self.assertEqual(dry["status"], "ready", dry)
        self.assertEqual(dry["design_summary"]["wired_modules"], 44448)
        self.assertEqual(dry["design_summary"]["physical_inverter_count"], 16)

    def test_4_bess_auto_sp_explicit_voltage_first_and_deviation_warning(self):
        btr = lookup_builtin_btr("Generic_LI_Module_180Ah.BTR")
        # Kapaia explicit target_pack_voltage_v=742.4 V -> must pick 29S x 458P (742.4 V, 0.0% voltage error)
        s, p, summary = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=52000.0, target_pack_voltage_v=742.4,
            soc_min=0.10, soc_max=0.95,
            max_charge_ac_kw=11000.0, max_discharge_ac_kw=11000.0,
        )
        self.assertEqual((s, p), (29, 458))
        self.assertAlmostEqual(summary["actual_pack_voltage_v"], 742.4, places=1)
        self.assertAlmostEqual(summary["voltage_deviation_pct"], 0.0, places=2)
        self.assertNotIn("voltage_warning", summary)
        self.assertLess(abs(summary["capacity_deviation_pct"]), 0.2)

        # Default anchor stays within +/-15% tight voltage band (750 V -> 25..34S -> 640..870 V)
        s_def, p_def, sum_def = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=52000.0, target_pack_voltage_v=None,
            soc_min=0.10, soc_max=0.95,
            max_charge_ac_kw=11000.0, max_discharge_ac_kw=11000.0,
        )
        self.assertLessEqual(abs(sum_def["voltage_deviation_pct"]), 15.0, (s_def, p_def, sum_def))

        # Explicit target_pack_voltage_v with no feasible pack inside +/-15% fails with closest alternative
        mod_240v = {"module_voltage_v": 240.0, "nominal_energy_kwh": 24.0, "power_limit_verified": False}
        with self.assertRaisesRegex(ValueError, "closest feasible alternative is 2S"):
            resolve_bess_pack_counts(
                mod_240v, file_name="Mod240V.BTR",
                target_usable_kwh=200.0, target_pack_voltage_v=400.0,
                soc_min=0.10, soc_max=0.95,
            )

    def test_5_powershift_storage_pr_no_false_alarm_but_catches_low_earray(self):
        from pvsyst_auto.energy.system import create_grid_storage_system
        from pvsyst_auto.project.synthesize import synthesize_project_and_variant

        ws, store, _ = _seed_central_ws(self)
        tmp = ws.parent
        pan_500 = synthesize_pan_from_datasheet(
            manufacturer="Test", model="Mod500W", pnom_w=500.0,
            isc_a=13.5, voc_v=49.5, imp_a=12.6, vmp_v=39.7,
            width_m=1.134, height_m=2.10,
        )[0]
        write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "Test_500W.PAN", pan_500)
        synth = synthesize_project_and_variant(
            store, project_comment="ShiftTest", variant_comment="ShiftVC0",
            site_name="Ram.SIT", met_name="Ram.MET",
            orientations=[{"id": 1, "tilt_deg": 15.0, "azimuth_deg": 0.0}],
            subarrays=[{
                "subarray_id": 1, "orientation_id": 1, "pan_name": "Test_500W.PAN", "ond_name": "ABB_630kW.OND",
                "n_mod_serie": 20, "n_string_ch": 10, "n_inverter": 1, "n_inv_mppt": 1,
            }],
        )
        (ws / "Projects" / "Shift.PRJ").write_bytes(synth["prj_text"].encode("utf-8"))
        (ws / "Projects" / "Shift.VC0").write_bytes(synth["vc0_text"].encode("utf-8"))
        cr = create_grid_storage_system(
            store, project="Shift.PRJ", source_variant="VC0", new_variant="VC1",
            battery={
                "file_name": "Generic_LI_Module_180Ah.BTR", "library": "builtin",
                "series_count": 16, "parallel_count": 10,
                "monthly_temperature_c": [25.0] * 12, "cycle_sow": 1.0, "static_sow": 1.0,
            },
            storage={
                "strategy": "power_shift", "charging_strategy": "pv_prod_fraction", "discharging_strategy": "hour_window",
                "charging_pv_fraction": 0.9, "discharging_power_kw": 80.0, "discharge_start_hour": 18, "discharge_end_hour": 22,
                "grid_limit_kw": 100.0, "soc_min": 0.10, "soc_max": 0.95, "initial_soc": 0.10, "reserve_soc": 0.10,
                "max_charge_ac_kw": 80.0, "max_discharge_ac_kw": 80.0,
                "charger_max_efficiency_pct": 97.0, "charger_euro_efficiency_pct": 96.0,
                "battery_inverter_max_efficiency_pct": 97.0, "battery_inverter_euro_efficiency_pct": 96.0,
            },
            dry_run=False,
        )
        self.assertEqual(cr["status"], "created", cr)

        def _write_csv(name: str, *, day_earray: float, day_egrid: float, night_dis: float, day_pr: float) -> Path:
            lines = [
                "PVsyst simulated hourly values", "", "", "", "", "", "", "", "", "",
                "date;GlobInc;EArray;E_Grid;EBatCh;EBatDis;PR",
                ";W/m2;kW;kW;kW;kW;ratio",
            ]
            t = datetime(2023, 6, 1, 0, 0)
            for _ in range(48):
                h = t.hour
                if 10 <= h < 15:
                    # 5 daytime hours @ 1000 W/m2 -> 5 kWh/m2/day, 100 kWp -> E_ref = 500 kWh/day
                    lines.append(f"{t.strftime('%d/%m/%y %H:%M')};1000.0;{day_earray:.3f};{day_egrid:.3f};{day_earray - day_egrid:.3f};0.0;{day_pr:.4f}")
                elif 18 <= h < 22:
                    lines.append(f"{t.strftime('%d/%m/%y %H:%M')};0.0;0.0;{night_dis:.3f};0.0;{night_dis:.3f};0.0")
                else:
                    lines.append(f"{t.strftime('%d/%m/%y %H:%M')};0.0;0.0;0.0;0.0;0.0;0.0")
                t += timedelta(hours=1)
            p = tmp / name
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return p

        # Healthy evening shift: EArray=88 kW x 5h=440 kWh (DC PR=0.88), E_Grid=40*5 + 50*4=400 kWh (Export PR=0.80), daytime PR=0.40
        csv_ok = _write_csv("healthy_shift.csv", day_earray=88.0, day_egrid=40.0, night_dis=50.0, day_pr=0.40)
        d_ok = diagnose_simulation_csv(csv_ok, store=store, project="Shift.PRJ", variant="VC1")
        pr_ok = [f for f in d_ok["findings"] if f["code"] == "PR_TOO_LOW"]
        self.assertEqual(len(pr_ok), 1)
        self.assertEqual(pr_ok[0]["severity"], "info")
        self.assertFalse(d_ok["needs_review"], d_ok["findings"])
        self.assertAlmostEqual(d_ok["storage_pr_metrics"]["annual_grid_export_pr"], 0.80, places=2)
        self.assertAlmostEqual(d_ok["storage_pr_metrics"]["array_dc_pr"], 0.88, places=2)

        # Broken PV array with active storage discharge: EArray=40 kW x 5h=200 kWh (DC PR=0.40 < 0.65) -> must still alarm critical!
        csv_bad = _write_csv("broken_pv_shift.csv", day_earray=40.0, day_egrid=20.0, night_dis=20.0, day_pr=0.20)
        d_bad = diagnose_simulation_csv(csv_bad, store=store, project="Shift.PRJ", variant="VC1")
        pr_bad = [f for f in d_bad["findings"] if f["code"] == "PR_TOO_LOW"]
        self.assertEqual(len(pr_bad), 1)
        self.assertEqual(pr_bad[0]["severity"], "critical")
        self.assertTrue(d_bad["needs_review"])

    def test_6_explicit_subarrays_temp_only_auto_sizing_and_7_zero_cli_stale_digest(self):
        # Item 6: Pydantic model_dump(exclude_unset=True) for nested auto_sizing with explicit subarrays
        req_ok = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "TempOnly.PRJ",
            "year": 2014,
            "target_dc_kw": 10000.8,
            "tilt": 18.75,
            "azimuth": 0.0,
            "sizing_mode": "strict",
            "subarrays": [{"orientation_id": 1, "n_mod_serie": 24, "n_string_ch": 1852, "n_inverter": 16, "n_inv_mppt": 16}],
            "auto_sizing": {"min_ambient_c": 10.0, "min_operating_c": 15.0, "max_operating_c": 65.0},
            "module": {"file_name": "Ram_225W.PAN"},
            "inverter": {"file_name": "ABB_630kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ram.SIT", "met_name": "Ram.MET"},
            "ground_layout": {"model_mode": "unlimited", "pitch_m": 4.0},
        })
        dumped_ok = req_ok.model_dump(exclude_none=True)
        dumped_ok["auto_sizing"] = req_ok.auto_sizing.model_dump(exclude_unset=True, exclude_none=True)
        self.assertEqual(set(dumped_ok["auto_sizing"].keys()), {"min_ambient_c", "min_operating_c", "max_operating_c"})

        _, store, cli = _seed_central_ws(self)
        dry_ok = simulate_design(cli, store, spec=dumped_ok, dry_run=True)
        self.assertEqual(dry_ok["status"], "ready", dry_ok)
        real_digest = dry_ok["design_digest"]

        # Explicitly supplying a forbidden key (even equal to default 0.85) MUST still fail!
        req_bad = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "TempBad.PRJ",
            "year": 2014,
            "target_dc_kw": 10000.8,
            "tilt": 18.75,
            "azimuth": 0.0,
            "sizing_mode": "strict",
            "subarrays": [{"orientation_id": 1, "n_mod_serie": 24, "n_string_ch": 1852, "n_inverter": 16, "n_inv_mppt": 16}],
            "auto_sizing": {"min_ambient_c": 10.0, "min_dc_ac_ratio": 0.85},
            "module": {"file_name": "Ram_225W.PAN"},
            "inverter": {"file_name": "ABB_630kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ram.SIT", "met_name": "Ram.MET"},
            "ground_layout": {"model_mode": "unlimited", "pitch_m": 4.0},
        })
        dumped_bad = req_bad.model_dump(exclude_none=True)
        dumped_bad["auto_sizing"] = req_bad.auto_sizing.model_dump(exclude_unset=True, exclude_none=True)
        dry_bad = simulate_design(cli, store, spec=dumped_bad, dry_run=True)
        self.assertEqual(dry_bad["status"], "blocked")
        self.assertIn("min_dc_ac_ratio", str(dry_bad["issues"]))

        # Item 7: Stale expected_design_digest blocks with ZERO CLI calls even when CLI is broken!
        broken_cli = _CountingBrokenCli(store.workspace)
        stale_spec = {**dumped_ok, "expected_design_digest": "0" * 64}
        blk_stale = simulate_design(broken_cli, store, spec=stale_spec, dry_run=True)
        self.assertEqual(blk_stale["status"], "blocked", blk_stale)
        self.assertEqual(blk_stale["stage"], "design_envelope")
        self.assertEqual(broken_cli.cli_calls, 0, "Stale digest must NOT launch CLI")

        # Matching digest + broken CLI still hits native_preflight as expected
        match_spec = {**dumped_ok, "expected_design_digest": real_digest}
        blk_match = simulate_design(broken_cli, store, spec=match_spec, dry_run=True)
        self.assertEqual(blk_match["stage"], "native_preflight")
        self.assertGreater(broken_cli.cli_calls, 0)

        # Unguarded request + broken CLI keeps existing error precedence (native_preflight)
        broken_cli2 = _CountingBrokenCli(store.workspace)
        blk_unguarded = simulate_design(broken_cli2, store, spec=dumped_ok, dry_run=True)
        self.assertEqual(blk_unguarded["stage"], "native_preflight")
        self.assertGreater(broken_cli2.cli_calls, 0)


if __name__ == "__main__":
    unittest.main()

"""Offline unit tests for v0.57.0 fractional-timezone weather, uneven MPPT allocation, and string-aligned roofs."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling._mppt_allocation import allocate_uneven_mppt_subarrays
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.weather._hourly_clock import classify_utc_offset, rebin_half_hour_cyclic, rebin_half_hour_linear
from pvsyst_auto.weather.acquisition import resolve_standard_clock
from pvsyst_auto.workflows.design import simulate_design
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _seed_workspace() -> tuple[Path, VariantStore, FakeCliBase]:
    root = Path(tempfile.mkdtemp(prefix="pvsyst_v057_"))
    ws = init_workspace(root / "PVsyst8.1_Data")
    pan = synthesize_pan_from_datasheet(
        manufacturer="JASolar", model="JAM72D40-595", pnom_w=595.0,
        isc_a=14.42, voc_v=52.2, imp_a=13.65, vmp_v=43.59,
        width_m=1.134, height_m=2.333, bifaciality_factor=0.80,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="Sungrow", model="SG350HX-20", pnom_ac_kw=320.0, pmax_ac_kw=352.0,
        vmpp_min_v=500.0, vmpp_max_v=1500.0, vabs_max_v=1500.0,
        nb_mppt=6, nb_inputs=30, idc_max_a=450.0, effic_max_pct=99.0, effic_euro_pct=98.8,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "Ejea_595W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "SG350HX.OND", ond)
    write_utf8_crlf(
        ws / "Sites" / "Ejea.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=Ejea\n  Country=ES\n  Latitude=42.12\n  Longitude=-1.18\n  Altitude=300.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "Ejea.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Ejea\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    comps = ComponentStore(ws)
    store = VariantStore(ws, comps)
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, comps, store, cli


class V057ClockAndMpptTests(unittest.TestCase):
    def test_fractional_clock_policies_and_energy_conservation_and_solar_noon(self):
        kabul = resolve_standard_clock("Asia/Kabul", 2021)
        self.assertEqual(kabul.mode, "half_hour_rebin")
        self.assertEqual(kabul.sim_offset_hours, 4.5)
        self.assertIsNotNone(kabul.warning)

        st_johns = resolve_standard_clock("America/St_Johns", 2024)
        self.assertEqual(st_johns.mode, "half_hour_rebin")
        self.assertEqual(st_johns.sim_offset_hours, -3.5)

        kathmandu = resolve_standard_clock("Asia/Kathmandu", 2024)
        self.assertEqual(kathmandu.mode, "utc_clock_quarter_hour")
        self.assertEqual(kathmandu.civil_offset_hours, 5.75)
        self.assertEqual(kathmandu.sim_offset_hours, 0)

        chatham = resolve_standard_clock("Pacific/Chatham", 2024)
        self.assertEqual(chatham.mode, "utc_clock_quarter_hour")
        self.assertEqual(chatham.civil_offset_hours, 12.75)
        self.assertEqual(chatham.sim_offset_hours, 0)

        with self.assertRaises(ValueError):
            classify_utc_offset("Pacific/Tongatapu", 13 * 3600)
        with self.assertRaises(ValueError):
            classify_utc_offset("Pacific/Kiritimati", 14 * 3600)

        # Synthetic diurnal curve peaking at 07:30 UTC (= 12:00 local Kabul UTC+4:30)
        utc_by_idx = {}
        for h in range(8760):
            hod = h % 24
            g = max(0.0, 1000.0 * math.cos(math.pi * (hod + 0.5 - 7.5) / 12.0)) if 1 <= hod <= 13 else 0.0
            utc_by_idx[h] = (g, g * 0.25, 20.0 + 5.0 * (g / 1000.0))
        rebinned = rebin_half_hour_cyclic(utc_by_idx, offset_hours=4.5, period=8760)
        raw_total = sum(v[0] for v in utc_by_idx.values())
        reb_total = sum(v[0] for v in rebinned)
        self.assertAlmostEqual(raw_total, reb_total, places=6)
        # Solar noon in local Kabul time must occur around 11:00..12:00
        day0 = [rebinned[h][0] for h in range(24)]
        peak_local_hour = max(range(24), key=lambda h: day0[h])
        self.assertIn(peak_local_hour, (11, 12))

        # Linear padded rebinning matches cyclic interior hours identically
        padded = [utc_by_idx[(h - 5) % 8760] for h in range(25)]
        lin = rebin_half_hour_linear(padded)
        for h in range(24):
            self.assertAlmostEqual(lin[h][0], rebinned[h][0], places=9)

        with self.assertRaises(ValueError):
            classify_utc_offset("Test/Weird", 3600 + 600)

    def test_ejea_388_strings_auto_mppt_allocation_and_safety_guards(self):
        allocs, note = allocate_uneven_mppt_subarrays(
            n_mod_serie=26, n_string_ch=388, n_inverter=16, mppt_per_inverter=6,
            ac_kw_per_inverter=320.0, orientation_id=1, next_ps_id=0,
            max_parallel_per_mppt=5, mppt_op_limit_a=75.0, mod_op_a=13.65,
        )
        self.assertEqual(len(allocs), 3)
        self.assertEqual(sum(a["n_string_ch"] for a in allocs), 388)
        self.assertIn("15 inv x 6 MPPT @ 4 str", note)
        self.assertIn("1 shared inv (4 MPPT @ 5 str + 2 MPPT @ 4 str)", note)
        # End-to-end simulate_design dry_run with single unsplit 388-string entry succeeds!
        _, _, store, cli = _seed_workspace()
        spec = {
            "scope": "ground_tracker",
            "new_project": "EjeaAuto388.PRJ",
            "year": 2024,
            "target_dc_kw": 6002.36,
            "sizing_mode": "strict",
            "subarrays": [{"orientation_id": 1, "n_mod_serie": 26, "n_string_ch": 388, "n_inverter": 16, "n_inv_mppt": 96}],
            "module": {"file_name": "Ejea_595W.PAN"},
            "inverter": {"file_name": "SG350HX.OND"},
            "weather": {"mode": "existing", "sit_name": "Ejea.SIT", "met_name": "Ejea.MET"},
            "ground_layout": {"model_mode": "3d", "pitch_m": 6.0, "shed_count": 194, "module_rows": 1, "module_columns": 52},
            "bifacial": {"enabled": True, "ground_albedo": 0.19, "height_above_ground_m": 2.1},
        }
        dry = simulate_design(cli, store, spec=spec, dry_run=True)
        self.assertEqual(dry["status"], "ready", dry)
        self.assertEqual(dry["design_summary"]["wired_modules"], 10088)
        self.assertEqual(dry["design_summary"]["physical_inverter_count"], 16)
        self.assertAlmostEqual(dry["design_summary"]["installed_ac_kw"], 5120.0, places=2)

        # Non-uniform NbInputs (not divisible by NbMPPT) must refuse auto-splitting!
        ws_nu, _, store_nu, cli_nu = _seed_workspace()
        ond_nu = synthesize_ond_from_datasheet(
            manufacturer="Test", model="NonUniformInputs", pnom_ac_kw=320.0, pmax_ac_kw=352.0,
            vmpp_min_v=500.0, vmpp_max_v=1500.0, vabs_max_v=1500.0,
            nb_mppt=6, nb_inputs=11, idc_max_a=450.0, effic_max_pct=99.0, effic_euro_pct=98.8,
        )[0]
        write_utf8_crlf(ws_nu / "ComposPV" / "Inverters" / "NonUniform.OND", ond_nu)
        spec_nu = {**spec, "inverter": {"file_name": "NonUniform.OND"}}
        blocked_nu = simulate_design(cli_nu, store_nu, spec=spec_nu, dry_run=True)
        self.assertEqual(blocked_nu["status"], "failed", blocked_nu)
        self.assertIn("NbInputs", str(blocked_nu["issues"]))

        # Current limit violation must still be rejected strictly!
        with self.assertRaises(ValueError):
            allocate_uneven_mppt_subarrays(
                n_mod_serie=26, n_string_ch=388, n_inverter=16, mppt_per_inverter=6,
                ac_kw_per_inverter=320.0, orientation_id=1, mppt_op_limit_a=60.0, mod_op_a=13.65,
            )

    def test_string_aligned_roof_tables_work_with_shade_aware_native(self):
        ws, comps, store, cli = _seed_workspace()
        plan = plan_roof_auto_layout(
            workspace=ws,
            auto_layout={
                "mode": "roof_flat_tilted",
                "orientation": "landscape",
                "tilt_deg": 15.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.2,
                "string_aligned_tables": True,
                "roof": {"length_m": 45.0, "width_m": 24.0, "eave_height_m": 8.0, "parapet_height_m": 0.6},
            },
            module_geometry={"width_m": 1.134, "length_m": 2.333, "nom_power": 595.0},
            modules_per_string=10,
            existing_obstacles=[{"kind": "building", "name": "HVAC", "origin_m": [18.0, 8.0, 8.0], "length_m": 4.0, "width_m": 4.0, "height_m": 2.0}],
        )
        self.assertTrue(plan["summary"]["string_aligned_tables"])
        self.assertGreaterEqual(plan["summary"]["modules_removed_for_string_alignment"], 0)
        for tbl in plan["layout"]["tables"]:
            self.assertEqual((tbl["module_rows"] * tbl["module_columns"]) % 10, 0, tbl)

        # Full run_house_task preflight with wiring_mode='shade_aware_native' succeeds cleanly on matched 60 kW rooftop OND!
        (ws / "ComposPV" / "Inverters" / "Roof60K.OND").write_text(
            synthesize_ond_from_datasheet(
                manufacturer="RoofInv", model="R60K", pnom_ac_kw=60.0, pmax_ac_kw=66.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                nb_mppt=6, nb_inputs=12, idc_max_a=150.0, effic_max_pct=98.6, effic_euro_pct=98.2,
            )[0],
            encoding="utf-8",
        )
        req = {
            "site_name": "Ejea.SIT",
            "met_name": "Ejea.MET",
            "year": 2024,
            "pan_name": "Ejea_595W.PAN",
            "ond_name": "Roof60K.OND",
            "new_project": "AlignedRoof.PRJ",
            "variant_name": "AlignedRoof.VC0",
            "shading_mode": "module_layout",
            "wiring_mode": "shade_aware_native",
            "auto_layout": {
                "mode": "roof_flat_tilted",
                "orientation": "landscape",
                "tilt_deg": 15.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.2,
                "modules_per_string": 16,
                "string_aligned_tables": True,
                "roof": {"length_m": 45.0, "width_m": 24.0, "eave_height_m": 8.0, "parapet_height_m": 0.6},
            },
            "obstacles": [{"kind": "building", "name": "HVAC", "origin_m": [18.0, 8.0, 8.0], "length_m": 4.0, "width_m": 4.0, "height_m": 2.0}],
        }
        dry = run_house_task(store, comps, cli, request=req, dry_run=True)
        self.assertEqual(dry["status"], "ready", dry)
        self.assertEqual(dry["wiring_fidelity"], "exact_module_layout")

        # Exact DP selection solves cases where greedy fails (35 + [15, 15, 10] -> target 40) & updates width_m on trim
        from pvsyst_auto.scene.roof_layout import _select_string_aligned_blocks
        blocks = [
            {"rows": 7, "cols": 5, "modules": 35, "u0": 0.0, "v0": 0.0, "width_m": 10.0},
            {"rows": 3, "cols": 5, "modules": 15, "u0": 0.0, "v0": 5.0, "width_m": 10.0},
            {"rows": 3, "cols": 5, "modules": 15, "u0": 0.0, "v0": 10.0, "width_m": 10.0},
            {"rows": 2, "cols": 5, "modules": 10, "u0": 0.0, "v0": 15.0, "width_m": 10.0},
        ]
        picked = _select_string_aligned_blocks(
            blocks, target_mods=40, n_mod_serie=5, col_step_u=2.0, max_tables=10, orient_label="Test"
        )
        self.assertEqual(sum(b["modules"] for b in picked), 40)
        self.assertEqual(sorted(b["modules"] for b in picked), [10, 15, 15])
        # Partial block trim must update width_m accurately
        trimmed_one = _select_string_aligned_blocks(
            [{"rows": 1, "cols": 20, "modules": 20, "u0": 0.0, "v0": 0.0, "width_m": 40.0}],
            target_mods=10, n_mod_serie=5, col_step_u=2.0, max_tables=10, orient_label="Test",
        )
        self.assertEqual(trimmed_one[0]["cols"], 10)
        self.assertAlmostEqual(trimmed_one[0]["width_m"], 20.0, places=4)


if __name__ == "__main__":
    unittest.main()

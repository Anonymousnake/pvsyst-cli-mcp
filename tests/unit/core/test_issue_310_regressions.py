"""Regression tests for GitHub Issue #310."""
from __future__ import annotations

import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api.projects import OrientationConvertParams, pvsyst_convert_orientation

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy.dc import create_dc_cabling_variant, dc_cabling_state
from pvsyst_auto.energy.transformers import configure_transformers
from pvsyst_auto.engineering.asymmetric_sizing import build_asymmetric_subarrays
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.template import synthesize_utility_project
from pvsyst_auto.project.tracking import convert_orientation
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.partition import compute_table_partition_dims
from pvsyst_auto.workflows.design import prepare_design_project
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_MONO_PAN, UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI, _capacity_spec
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT


class Issue310RegressionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = init_full_workspace(Path(self._tmp.name))
        (self.ws / "Sites" / "Geneva_MN90.SIT").write_text(SITE_TEXT, encoding="utf-8")
        (self.ws / "Meteo" / "Geneva_MN90_SYN.MET").write_text(MET_TEXT, encoding="utf-8")
        (self.ws / "ComposPV" / "PVmodules" / "Mono440.PAN").write_text(UTILITY_MONO_PAN, encoding="utf-8")
        (self.ws / "ComposPV" / "PVmodules" / "Bifi440.PAN").write_text(UTILITY_PAN, encoding="utf-8")
        (self.ws / "ComposPV" / "PVmodules" / "HalfCut440.PAN").write_text(
            UTILITY_PAN.replace("  Technol=mtSiMono\n", "  Technol=mtSiMono\n  SubModuleLayout=slTwinHalfCells\n", 1),
            encoding="utf-8",
        )
        (self.ws / "ComposPV" / "Inverters" / "Inv50_2MPPT.OND").write_text(UTILITY_OND, encoding="utf-8")
        (self.ws / "ComposPV" / "Inverters" / "Inv50_1MPPT.OND").write_text(
            UTILITY_OND.replace("NbMPPT=2", "NbMPPT=1"), encoding="utf-8",
        )
        (self.ws / "ComposPV" / "Inverters" / "Inv100_3MPPT.OND").write_text(
            UTILITY_OND.replace("Model=50kW", "Model=100kW")
            .replace("PNomConv=50", "PNomConv=100")
            .replace("PMaxOUT=50", "PMaxOUT=100")
            .replace("NbMPPT=2", "NbMPPT=3"),
            encoding="utf-8",
        )
        self.comp = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.comp)
        self.cli = _FakeUtilityCLI(self.ws, year=2024, nominal_dc_kw=52.8, use_sfi_writer=False)

    def test_convert_orientation_shading_and_dome_mppt_and_dual_balance(self) -> None:
        # 1. Unshaded fixed -> sheds preserves empty pvShading, reports stripped_3d_shading=False, allows update_parameters
        unshaded = synthesize_project_and_variant(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            pan_name="Mono440.PAN", ond_name="Inv50_2MPPT.OND",
            n_mod_serie=20, n_string_ch=12, n_inverter=2, n_inv_mppt=4,
            independent_mppt=True, pnom_ac_in_mppt=25.0,
        )
        self.store.create_project("Unsh.PRJ", unshaded["prj_text"], {"VC0": unshaded["vc0_text"]})
        to_sheds = convert_orientation(self.store, project="Unsh.PRJ", source_variant="VC0", new_variant="VC1", target_type="sheds", dry_run=False)
        self.assertFalse(to_sheds["orientation_conversion"]["stripped_3d_shading"])
        vc1 = (self.ws / "Projects" / "Unsh.VC1").read_text(encoding="latin-1")
        self.assertIn("PVObject_Ombrage=pvShading", vc1)
        self.assertIn("Flags=$00080000", vc1)
        edit = self.store.update_parameters("Unsh.PRJ", "VC1", subarray_updates={"NStringCh": 16}, dry_run=False)
        self.assertTrue(edit["changed"])

        # 2. Multi-MPPT independent fixed -> mixed dome collapses MPPTNode -> StringNode, clears $400, scales PNomAC_InMPPT,
        # and synthesizes a runnable pvShdArrayDome 3D scene without missing-scene warning
        to_dome = convert_orientation(
            self.store, project="Unsh.PRJ", source_variant="VC0", new_variant="VC2",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(to_dome["status"], "created", to_dome)
        self.assertEqual(to_dome.get("warnings", []), [])
        self.assertTrue(self.store.validate_structure("Unsh.PRJ", "VC2")["valid"])
        vc2 = (self.ws / "Projects" / "Unsh.VC2").read_text(encoding="latin-1")
        self.assertIn("PVObject_1=pvShdArrayDome", vc2)
        self.assertIn("PVObject_2=pvShdArrayDome", vc2)
        self.assertIn("Flags=$001E0042", vc2)
        self.assertIn("NInvMPPT=1", vc2)
        self.assertIn("PNomAC_InMPPT=50.00", vc2)
        self.assertNotIn("MPPTNode", vc2)

        # 2b. Preserve identical CableDefinition (12.00 mOhm) on collapse; reject differing leaves cleanly
        dc_set = create_dc_cabling_variant(
            self.store, project="Unsh.PRJ", source_variant="VC0", new_variant="VC4",
            dc={"mode": "resistance", "value": 12.0}, dry_run=False,
        )
        self.assertEqual(dc_set["status"], "created", dc_set)
        dome_dc = convert_orientation(
            self.store, project="Unsh.PRJ", source_variant="VC4", new_variant="VC5",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(dome_dc["status"], "created", dome_dc)
        _, vc5_lines = self.store._text((self.ws / "Projects" / "Unsh.VC5").read_bytes())
        st_dc = dc_cabling_state(vc5_lines)
        self.assertTrue(st_dc["cable_definition_present"], st_dc)
        self.assertEqual(st_dc["circuit_resistance_mohm"], "12")
        self.assertNotIn("issues", st_dc)

        import re
        vc4_txt = (self.ws / "Projects" / "Unsh.VC4").read_text(encoding="utf-8-sig")
        m_mppt = re.search(r"([ \t]*MPPTNode Start;.*?[ \t]*MPPTNode End;\r?\n)", vc4_txt, re.S)
        self.assertIsNotNone(m_mppt)
        mppt_one = m_mppt.group(1).replace("NElements=2", "NElements=1", 1)
        mppt_two = mppt_one.replace("Resistance=12", "Resistance=8", 1)
        self.assertNotEqual(mppt_one, mppt_two)
        diff_leaf = vc4_txt[:m_mppt.start(1)] + mppt_one + mppt_two + vc4_txt[m_mppt.end(1):]
        (self.ws / "Projects" / "Unsh.VC6").write_text(diff_leaf, encoding="utf-8-sig")
        blk_diff = convert_orientation(
            self.store, project="Unsh.PRJ", source_variant="VC6", new_variant="VC7",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(blk_diff["status"], "blocked")
        self.assertFalse((self.ws / "Projects" / "Unsh.VC7").exists())

        # 2c. Unresolvable PAN module geometry & invalid pitch block cleanly before creating VC8
        bad_pitch = convert_orientation(
            self.store, project="Unsh.PRJ", source_variant="VC0", new_variant="VC8",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0, "pitch_m": 2.0}, dry_run=False,
        )
        self.assertEqual(bad_pitch["status"], "blocked")
        self.assertFalse((self.ws / "Projects" / "Unsh.VC8").exists())

        unres_txt = (self.ws / "Projects" / "Unsh.VC0").read_text(encoding="utf-8-sig").replace("Mono440.PAN", "NoSuchMod.PAN")
        (self.ws / "Projects" / "Unsh.VC9").write_text(unres_txt, encoding="utf-8-sig")
        blk_geom = convert_orientation(
            self.store, project="Unsh.PRJ", source_variant="VC9", new_variant="VCA",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(blk_geom["status"], "blocked")
        self.assertFalse((self.ws / "Projects" / "Unsh.VCA").exists())

        # 3. Validate NoOrientation2 + Flags $400 rejected cleanly
        vc2_raw = (self.ws / "Projects" / "Unsh.VC2").read_bytes()
        bad_flags = vc2_raw.replace(b"Flags=$001E0042", b"Flags=$001E0442")
        (self.ws / "Projects" / "Unsh.VC3").write_bytes(bad_flags)
        val = self.store.validate_structure("Unsh.PRJ", "VC3")
        self.assertIs(val["valid"], False)
        self.assertTrue(any("$400" in msg for msg in val["issues"]))

        # 4. 3D scene -> fixed replaces 3D pvShading with empty pvShading and reports stripped_3d_shading=True
        shaded = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="RegularSheds", pan_name="Mono440.PAN", ond_name="Inv50_2MPPT.OND",
            n_mod_serie=20, n_string_ch=6, n_inverter=1, n_inv_mppt=1,
            independent_mppt=False, pnom_ac_in_mppt=50.0,
            shed_count=3, module_rows=2, module_columns=20,
        )
        self.store.create_project("Shaded.PRJ", shaded["prj_text"], {"VC0": shaded["vc0_text"]})
        stripped = convert_orientation(self.store, project="Shaded.PRJ", source_variant="VC0", new_variant="VC1", target_type="fixed", dry_run=False)
        self.assertTrue(stripped["orientation_conversion"]["stripped_3d_shading"])
        sh_vc1 = (self.ws / "Projects" / "Shaded.VC1").read_text(encoding="latin-1")
        self.assertIn("PVObject_Ombrage=pvShading", sh_vc1)
        self.assertIn("Flags=$00080000", sh_vc1)
        self.assertNotIn("pvShdArrayTable", sh_vc1)
        self.assertTrue(self.store.update_parameters("Shaded.PRJ", "VC1", subarray_updates={"NStringCh": 8}, dry_run=False)["changed"])

        # 5. Unbalanced 2-subarray -> dome blocked without writing VC1
        unbal = synthesize_project_and_variant(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            pan_name="Mono440.PAN", ond_name="Inv50_1MPPT.OND",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 3, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
                {"subarray_id": 2, "orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
            ],
        )
        self.store.create_project("Unbal.PRJ", unbal["prj_text"], {"VC0": unbal["vc0_text"]})
        blocked = convert_orientation(self.store, project="Unbal.PRJ", source_variant="VC0", new_variant="VC1", target_type="dome", dry_run=False)
        self.assertEqual(blocked["status"], "blocked")
        self.assertFalse((self.ws / "Projects" / "Unbal.VC1").exists())

    def test_2p_tracker_partition_dims_folded_strings(self) -> None:
        _, _, px1, py1 = compute_table_partition_dims(
            long_shed_m=4.0, larg_shed_m=14.0, module_rows=2, module_columns=14,
            module_orient="moPortrait", is_tracker=True, electrical_shading="partition",
            series_modules=28, is_half_cut=True,
        )
        self.assertEqual((px1, py1), (1, 2))

        _, _, px3, py3 = compute_table_partition_dims(
            long_shed_m=4.0, larg_shed_m=42.0, module_rows=2, module_columns=42,
            module_orient="moPortrait", is_tracker=True, electrical_shading="partition",
            series_modules=28, is_half_cut=True,
        )
        self.assertEqual((px3, py3), (3, 2))

        # End-to-end 2P tracker polygon with series_modules=20 -> 2x10 clipped folded string!
        cap20 = _capacity_spec(target_dc_kw=52.8)
        cap20.update(capacity_tolerance_pct=10.0)
        prep_2p = prepare_design_project(
            self.cli, self.store, dry_run=False,
            spec={
                "scope": "ground_tracker",
                "new_project": "Trk2P.PRJ",
                "year": 2024,
                "target_dc_kw": 52.8,
                "azimuth": 0.0,
                "module": {"file_name": "HalfCut440.PAN"},
                "inverter": {"file_name": "Inv50_2MPPT.OND"},
                "capacity": cap20,
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {
                    "model_mode": "3d", "pitch_m": 10.0, "module_rows": 2,
                    "site_polygon": [[0.0, 0.0], [56.0, 0.0], [56.0, 11.5], [0.0, 11.5]],
                    "setback_m": 0.0, "max_table_columns": 10,
                    "electrical_shading": "partition",
                },
            },
        )
        self.assertIn(prep_2p["status"], ("prepared", "needs_review"), prep_2p)
        vc_2p = (self.ws / "Projects" / "Trk2P.VC0").read_text(encoding="latin-1")
        self.assertIn("NModSerie=20", vc_2p)
        self.assertIn("NModInHeight=2", vc_2p)
        self.assertIn("Flags=$000A0300", vc_2p)

    def test_ground_dome_even_strings_and_pre_weather_utility_preflight(self) -> None:
        # 1) 1-MPPT inverter on ground_dome with odd target (~14 strings -> let's pick 3 strings = 158.4 kW -> must not pick odd 3)
        dome_auto = prepare_design_project(
            self.cli, self.store, dry_run=True,
            spec={
                "scope": "ground_dome",
                "new_project": "DomeEven.PRJ",
                "year": 2024,
                "sizing_mode": "auto_from_components",
                "auto_sizing": {"capacity_tolerance_pct": 12.0, "min_dc_ac_ratio": 0.5, "max_dc_ac_ratio": 1.2},
                "target_dc_kw": 79.2,  # 1-MPPT with odd 9 strings ideal -> must find even strings
                "tilt": 10.0,
                "azimuth": 90.0,
                "module": {"file_name": "Mono440.PAN"},
                "inverter": {"file_name": "Inv50_1MPPT.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {"pitch_m": 6.0, "shed_count": 2, "module_rows": 1, "module_columns": 45},
            },
        )
        self.assertEqual(dome_auto["status"], "ready", dome_auto)
        self.assertEqual(dome_auto["preview"]["utility_capacity"]["string_count"] % 2, 0)

        # Exact 9-inverter target with parallel=1 (IDCMax=15A) and series=20 (VMppMin=700V..VMPPMax=950V):
        # only feasible per-inverter is 8.8 kW -> ideal=9.0 -> picks 8 or 10 even inverters instead of empty {9}
        (self.ws / "ComposPV" / "Inverters" / "Inv15_1MPPT.OND").write_text(
            UTILITY_OND.replace("Model=50kW", "Model=15kW")
            .replace("PNomConv=50", "PNomConv=15")
            .replace("PMaxOUT=50", "PMaxOUT=15")
            .replace("VMppMin=200", "VMppMin=700")
            .replace("VMPPMax=1000", "VMPPMax=950\n    IDCMax=15")
            .replace("NbMPPT=2", "NbMPPT=1"),
            encoding="utf-8",
        )
        nine_inv = prepare_design_project(
            self.cli, self.store, dry_run=True,
            spec={
                "scope": "ground_dome",
                "new_project": "Dome9Even.PRJ",
                "year": 2024,
                "sizing_mode": "auto_from_components",
                "auto_sizing": {"capacity_tolerance_pct": 12.0, "min_dc_ac_ratio": 0.5, "max_dc_ac_ratio": 1.2},
                "target_dc_kw": 79.2,  # 9 * (20 * 0.44 = 8.8 kW) -> ideal=9.0 -> picks 8 or 10 inverters (8/10 strings)
                "tilt": 10.0,
                "azimuth": 90.0,
                "module": {"file_name": "Mono440.PAN"},
                "inverter": {"file_name": "Inv15_1MPPT.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {"pitch_m": 6.0, "shed_count": 2, "module_rows": 1, "module_columns": 40},
            },
        )
        self.assertEqual(nine_inv["status"], "ready", nine_inv)
        self.assertEqual(nine_inv["preview"]["utility_capacity"]["inverter_count"] % 2, 0)
        self.assertEqual(nine_inv["preview"]["utility_capacity"]["string_count"] % 2, 0)

        # 2) Remote weather mode with invalid pitch <= dome_footprint stops at utility_preflight BEFORE download_weather or ready_for_weather
        with patch("pvsyst_auto.workflows.design.download_weather") as dl_mock:
            bad_dome = prepare_design_project(
                self.cli, self.store, dry_run=True,
                spec={
                    "scope": "ground_dome",
                    "new_project": "BadDomePitch.PRJ",
                    "year": 2024,
                    "sizing_mode": "auto_from_components",
                    "auto_sizing": {"capacity_tolerance_pct": 10.0},
                    "target_dc_kw": 88.0,
                    "tilt": 10.0,
                    "azimuth": 90.0,
                    "module": {"file_name": "Mono440.PAN"},
                    "inverter": {"file_name": "Inv50_2MPPT.OND"},
                    "weather": {
                        "mode": "open_meteo",
                        "latitude": 46.24,
                        "longitude": 6.11,
                        "site_label": "Geneva",
                        "altitude": 400.0,
                        "timezone_name": "Europe/Zurich",
                    },
                    "ground_layout": {"pitch_m": 4.1, "shed_count": 5, "module_rows": 1, "module_columns": 20},
                },
            )
            dl_mock.assert_not_called()
        self.assertEqual(bad_dome["status"], "blocked", bad_dome)
        self.assertEqual(bad_dome["stage"], "utility_preflight")

    def test_asymmetric_mppt_3mppt_100kw_exact_ac_at_transformer_bounds(self) -> None:
        # 20 x 100kW 3-MPPT inverters: 19 uniform (p_uni=33.33 -> 1899.81 instead of 1900) + 1 shared (33.33+33.33+33.34=100)
        allocs = build_asymmetric_subarrays(series=20, ports=3, ac_kw=100.0, count=20, s_full=4, s_high=5, s_low=4, k=1)
        total_str = sum(a["n_string_ch"] for a in allocs)
        synth = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="Sheds", pan_name="Bifi440.PAN", ond_name="Inv100_3MPPT.OND",
            n_mod_serie=20, n_string_ch=total_str, n_inverter=20, n_inv_mppt=60,
            independent_mppt=True, pnom_ac_in_mppt=33.33,
            subarray_allocations=allocs, pitch_m=10.0,
        )
        self.store.create_project("Asym20x100.PRJ", synth["prj_text"], {"VC0": synth["vc0_text"]})
        # Exact 80% (1600 kVA) and exact 200% (4000 kVA) of true 2000 kW AC must BOTH pass!
        for kva, vc_new in ((1600.0, "VC1"), (4000.0, "VC2")):
            with self.subTest(kva=kva):
                res = configure_transformers(
                    self.store, project="Asym20x100.PRJ", source_variant="VC0", new_variant=vc_new,
                    mv={"count": 1, "output_voltage_kv": 35.0, "nominal_power_kva": kva, "iron_loss_kw": 2.0, "copper_loss_kw": 12.0},
                    dry_run=True,
                )
                self.assertEqual(res["status"], "ready", res["issues"])
                self.assertAlmostEqual(res["transformers"]["inverter_ac_power_kw"], 2000.0, places=3)

        # Deliberate 33.34 kW per MPPT on a 3-MPPT 100 kW OND must NOT snap down to 100.00 kW (serialized total = 100.02 kW)
        distinct_unshared = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="Sheds", pan_name="Bifi440.PAN", ond_name="Inv100_3MPPT.OND",
            n_mod_serie=20, n_string_ch=12, n_inverter=1, n_inv_mppt=3,
            independent_mppt=True, pnom_ac_in_mppt=33.34, pitch_m=10.0,
        )
        self.store.create_project("Dist100.PRJ", distinct_unshared["prj_text"], {"VC0": distinct_unshared["vc0_text"]})
        ok_bound = configure_transformers(
            self.store, project="Dist100.PRJ", source_variant="VC0", new_variant="VC1",
            mv={"count": 1, "output_voltage_kv": 35.0, "nominal_power_kva": 85.0, "iron_loss_kw": 1.0, "copper_loss_kw": 2.0},
            dry_run=True,
        )
        self.assertEqual(ok_bound["status"], "ready", ok_bound["issues"])
        self.assertAlmostEqual(ok_bound["transformers"]["inverter_ac_power_kw"], 100.02, places=3)

        blk_bound = configure_transformers(
            self.store, project="Dist100.PRJ", source_variant="VC0", new_variant="VC2",
            mv={"count": 1, "output_voltage_kv": 35.0, "nominal_power_kva": 80.0, "iron_loss_kw": 1.0, "copper_loss_kw": 2.0},
            dry_run=True,
        )
        self.assertEqual(blk_bound["status"], "blocked")

        # Shared 3-MPPT 100 kW inverter with 33.34 across all subarrays preserves 100.02 kW too
        shared_34 = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="Sheds", pan_name="Bifi440.PAN", ond_name="Inv100_3MPPT.OND",
            n_mod_serie=20, n_string_ch=12, n_inverter=1, n_inv_mppt=3,
            independent_mppt=True, pnom_ac_in_mppt=33.34, pitch_m=10.0,
            subarray_allocations=[
                {"subarray_id": 1, "n_mod_serie": 20, "n_string_ch": 8, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 33.34},
                {"subarray_id": 2, "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 1, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 33.34},
            ],
        )
        self.store.create_project("Shared34.PRJ", shared_34["prj_text"], {"VC0": shared_34["vc0_text"]})
        sh_res = configure_transformers(
            self.store, project="Shared34.PRJ", source_variant="VC0", new_variant="VC1",
            mv={"count": 1, "output_voltage_kv": 35.0, "nominal_power_kva": 85.0, "iron_loss_kw": 1.0, "copper_loss_kw": 2.0},
            dry_run=True,
        )
        self.assertEqual(sh_res["status"], "ready", sh_res["issues"])
        self.assertAlmostEqual(sh_res["transformers"]["inverter_ac_power_kw"], 100.02, places=3)

        # Round-2 Medium #6: shared 100 kW inverter with 30.00 + 30.00 + 39.99 kW (sum=99.99 == 3*33.33) MUST NOT snap to 100.00 kW
        delib_99 = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="Sheds", pan_name="Bifi440.PAN", ond_name="Inv100_3MPPT.OND",
            n_mod_serie=20, n_string_ch=12, n_inverter=1, n_inv_mppt=3,
            independent_mppt=True, pnom_ac_in_mppt=30.0, pitch_m=10.0,
            subarray_allocations=[
                {"subarray_id": 1, "n_mod_serie": 20, "n_string_ch": 8, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 30.00},
                {"subarray_id": 2, "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 1, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 39.99},
            ],
        )
        self.store.create_project("Delib99.PRJ", delib_99["prj_text"], {"VC0": delib_99["vc0_text"]})
        delib_res = configure_transformers(
            self.store, project="Delib99.PRJ", source_variant="VC0", new_variant="VC1",
            mv={"count": 1, "output_voltage_kv": 35.0, "nominal_power_kva": 85.0, "iron_loss_kw": 1.0, "copper_loss_kw": 2.0},
            dry_run=True,
        )
        self.assertEqual(delib_res["status"], "ready", delib_res["issues"])
        self.assertAlmostEqual(delib_res["transformers"]["inverter_ac_power_kw"], 99.99, places=3)

    def test_dome_round2_preservation_exact_grid_cabling_and_mcp_schema(self) -> None:
        base = synthesize_project_and_variant(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            pan_name="Mono440.PAN", ond_name="Inv50_2MPPT.OND",
            n_mod_serie=20, n_string_ch=12, n_inverter=2, n_inv_mppt=4,
            independent_mppt=True, pnom_ac_in_mppt=25.0,
        )
        self.store.create_project("DomeR2.PRJ", base["prj_text"], {"VC0": base["vc0_text"]})
        res_base = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VC1",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(res_base["status"], "created", res_base)

        # High #1: Single-pair custom origin + ModuleOrient + ModSpacing + tree preserved on matching reconversion;
        # positioned/incompatible scenes rejected cleanly when target angles or geometry cannot retain scene
        vc1_txt = (self.ws / "Projects" / "DomeR2.VC1").read_text(encoding="utf-8-sig")
        custom_txt = (
            vc1_txt.replace("DOrigine=0.000000,0.000000,0.500000", "DOrigine=25.000000,12.000000,3.000000")
            .replace("ModuleOrient=moPortrait", "ModuleOrient=moLandscape")
            .replace("ModSpacingX=0.020", "ModSpacingX=0.050")
            .replace("DXModule=1.052", "DXModule=2.046")
            .replace("DYModule=2.016", "DYModule=1.052")
            .replace("LongShed=21.020000", "LongShed=40.870000")
            .replace("LargShed=1.996000", "LargShed=1.032000")
            .replace("ListeObjets, list of=2 TShdObject", "ListeObjets, list of=3 TShdObject")
            .replace(
                "    End of ListeObjets",
                "      PVObject_3=pvShdElemObject\n        Comment=Oak\n        NoObjCreated=3\n"
                "        DOrigine=5.000,5.000,0.000\n        ObjetElemType=oeTree\n      End of PVObject pvShdElemObject\n    End of ListeObjets",
            )
        )
        (self.ws / "Projects" / "DomeR2.VC2").write_text(custom_txt, encoding="utf-8-sig")
        kept = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC2", new_variant="VC3",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(kept["status"], "created", kept)
        vc3_txt = (self.ws / "Projects" / "DomeR2.VC3").read_text(encoding="utf-8-sig")
        self.assertIn("DOrigine=25.000000,12.000000,3.000000", vc3_txt)
        self.assertIn("ModuleOrient=moLandscape", vc3_txt)
        self.assertIn("ModSpacingX=0.050", vc3_txt)
        self.assertIn("LongShed=40.870000", vc3_txt)
        self.assertIn("LargShed=1.032000", vc3_txt)
        self.assertIn("PVObject_3=pvShdElemObject", vc3_txt)

        # Reject angle change when custom origin + obstacle cannot be retained; reject malformed pair / multi-pair az mismatch
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC2", new_variant="VCA", target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=False)["status"], "blocked")
        bad_pair = re.sub(r"(PVObject_2=pvShdArrayDome.*?)NoOrient=2", r"\1NoOrient=1", vc1_txt, flags=re.S)
        (self.ws / "Projects" / "DomeR2.VC4").write_text(bad_pair, encoding="utf-8-sig")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC4", new_variant="VCB", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False)["status"], "blocked")
        # Multi-pair dome where later pair has mismatched DAzimut=12° MUST block on azimuth=90° conversion
        pair1_re = re.search(r"([ \t]*PVObject_1=pvShdArrayDome.*?End of PVObject pvShdArrayDome\r?\n[ \t]*PVObject_2=pvShdArrayDome.*?End of PVObject pvShdArrayDome\r?\n)", vc1_txt, re.S)
        self.assertIsNotNone(pair1_re)
        p2_blk = pair1_re.group(1).replace("NElemChamps=6", "NElemChamps=3")
        p2_mis = p2_blk.replace("PVObject_1", "PVObject_3").replace("NoObjCreated=1", "NoObjCreated=3").replace("NoPairField=2", "NoPairField=4").replace("PVObject_2", "PVObject_4").replace("NoObjCreated=2", "NoObjCreated=4").replace("NoPairField=1", "NoPairField=3").replace("DAzimut=90.000000", "DAzimut=12.000000")
        multi_mis = vc1_txt.replace("ListeObjets, list of=2 TShdObject", "ListeObjets, list of=4 TShdObject").replace(pair1_re.group(1), p2_blk + p2_mis, 1)
        (self.ws / "Projects" / "DomeR2.VCG").write_text(multi_mis, encoding="utf-8-sig")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VCG", new_variant="VCH", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False)["status"], "blocked")

        # High #2 & Low #1: Inexact grid (shed_count=7 or shed_count=1,cols=1) blocked; module_columns=4 alone honored; MCP schema bounds
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCC", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0, "shed_count": 7}, dry_run=False)["status"], "blocked")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCD", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0, "shed_count": 1, "module_columns": 1}, dry_run=False)["status"], "blocked")
        ok_cols = convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VC5", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0, "module_columns": 4}, dry_run=False)
        self.assertEqual(ok_cols["status"], "created", ok_cols)
        vc5_txt = (self.ws / "Projects" / "DomeR2.VC5").read_text(encoding="utf-8-sig")
        self.assertIn("NElemChamps=30", vc5_txt)
        self.assertIn("NModInWidth=4", vc5_txt)

        # Dual-subarray mismatched PANs blocked, explicit MCP geometry dims succeed
        (self.ws / "ComposPV" / "PVmodules" / "Wide440.PAN").write_text(UTILITY_MONO_PAN.replace("LargApp=1.032", "LargApp=1.200").replace("LongApp=1.996", "LongApp=2.300"), encoding="utf-8")
        dual_diff = synthesize_project_and_variant(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            pan_name="Mono440.PAN", ond_name="Inv50_1MPPT.OND",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "pan_name": "Mono440.PAN", "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
                {"subarray_id": 2, "orientation_id": 1, "pan_name": "Wide440.PAN", "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
            ],
        )
        self.store.create_project("DualDiff.PRJ", dual_diff["prj_text"], {"VC0": dual_diff["vc0_text"]})
        self.assertEqual(convert_orientation(self.store, project="DualDiff.PRJ", source_variant="VC0", new_variant="VCE", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False)["status"], "blocked")
        with patch("pvsyst_auto.api.projects.variant_store", return_value=self.store):
            mcp_res = pvsyst_convert_orientation(
                "DualDiff.PRJ", "VC0", "VC1", target_type="dome",
                params=OrientationConvertParams(tilt_deg=10.0, azimuth_deg=90.0, module_width_m=1.0, module_length_m=2.0, module_columns=10),
                dry_run=False,
            )
        self.assertEqual(mcp_res["status"], "created", mcp_res)

        # Medium #1: 20 blank lines before root Flags still updates root shading bit ($1)
        vc0_txt = (self.ws / "Projects" / "DomeR2.VC0").read_text(encoding="utf-8-sig")
        spaced_root = vc0_txt.replace("  Flags=$", ("\n" * 20) + "  Flags=$", 1)
        (self.ws / "Projects" / "DomeR2.VC6").write_text(spaced_root, encoding="utf-8-sig")
        res_rflags = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC6", new_variant="VC7",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(res_rflags["status"], "created", res_rflags)
        _, vc7_lines = self.store._text((self.ws / "Projects" / "DomeR2.VC7").read_bytes())
        from pvsyst_auto.components.editor import root_block
        r_fl = root_block(vc7_lines).one("Flags")[1]
        self.assertTrue(int(r_fl[1:], 16) & 0x1, r_fl)

        # Medium #2: Spaced native leaf fields (SubArrayId = 1, NElements = ..., Resistance = 12 mΩ) collapse cleanly without duplicate keys
        dc_res = create_dc_cabling_variant(self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VC8", dc={"mode": "resistance", "value": 12.0}, dry_run=False)
        self.assertEqual(dc_res["status"], "created", dc_res)
        vc8_txt = (self.ws / "Projects" / "DomeR2.VC8").read_text(encoding="utf-8-sig")
        vc8_spaced = re.sub(r"SubArrayId=1", "SubArrayId = 1", vc8_txt).replace("NElements=3", "NElements = 3").replace("NElements=2", "NElements = 2")
        (self.ws / "Projects" / "DomeR2.VC9").write_text(vc8_spaced, encoding="utf-8-sig")
        spaced_conv = convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VC9", new_variant="VCF", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False)
        self.assertEqual(spaced_conv["status"], "created", spaced_conv)
        self.assertIs(self.store.validate_structure("DomeR2.PRJ", "VCF")["valid"], True)
        _, vcf_lines = self.store._text((self.ws / "Projects" / "DomeR2.VCF").read_bytes())
        self.assertEqual(dc_cabling_state(vcf_lines)["circuit_resistance_mohm"], "12")

        # Round-3 H1: Angle-only reconversion preserves existing default-single shed/column grid & PitchNS,
        # and rejects pitch conflicts when lowered tilt increases footprint past PitchNS without explicit pitch_m
        ang_keep = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC5", new_variant="VCJ",
            target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(ang_keep["status"], "created", ang_keep)
        vcj_txt = (self.ws / "Projects" / "DomeR2.VCJ").read_text(encoding="utf-8-sig")
        self.assertIn("NElemChamps=30", vcj_txt)
        self.assertIn("NModInWidth=4", vcj_txt)
        self.assertIn("LongShed=4.188000", vcj_txt)
        self.assertIn("PitchNS=5.160", vcj_txt)
        self.assertIn("DInclin=15.000000", vcj_txt)

        tight_dome = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCK",
            target_type="dome", params={"tilt_deg": 45.0, "azimuth_deg": 90.0, "pitch_m": 3.8}, dry_run=False,
        )
        self.assertEqual(tight_dome["status"], "created", tight_dome)
        tight_blk = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VCK", new_variant="VCL",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=True,
        )
        self.assertEqual(tight_blk["status"], "blocked", tight_blk)
        self.assertTrue(any("PitchNS" in msg for msg in tight_blk["issues"]), tight_blk)

        # Round-3/4 H2: Physically invalid dome pair geometry (negative dimensions/spacing, zero pitch with NElemChamps>1,
        # unsupported ModuleOrient, grid/dimension mismatch, invalid 2nd pair, or single-axis Cadre overflow) must reach
        # geometry validation and block, while valid scenes (default & valid multi-margin Cadre) succeed
        p2_good = pair1_re.group(1).replace("NElemChamps=6", "NElemChamps=3")
        p2_bad_dim = p2_good.replace("PVObject_1", "PVObject_3").replace("NoObjCreated=1", "NoObjCreated=3").replace("NoPairField=2", "NoPairField=4").replace("PVObject_2", "PVObject_4").replace("NoObjCreated=2", "NoObjCreated=4").replace("NoPairField=1", "NoPairField=3").replace("LongShed=21.020000", "LongShed=-5.000000")
        multi_bad_dim = vc1_txt.replace("ListeObjets, list of=2 TShdObject", "ListeObjets, list of=4 TShdObject").replace(pair1_re.group(1), p2_good + p2_bad_dim, 1)
        cadre_bad_axis = (
            vc1_txt.replace("Cadre=0.000,0.000,0.000,0.000,", "Cadre=1.000,1.000,1.000,1.000,")
            .replace("LongShed=21.020000", "LongShed=25.020000")
            .replace("PitchNS=5.160", "PitchNS=9.000")
        )
        for idx_b, mut_txt in enumerate((
            vc1_txt.replace("LongShed=21.020000", "LongShed=-5.000000"),
            vc1_txt.replace("ModSpacingX=0.020", "ModSpacingX=-1.000"),
            vc1_txt.replace("PitchNS=5.160", "PitchNS=0.000"),
            vc1_txt.replace("ModuleOrient=moPortrait", "ModuleOrient=garbage"),
            vc1_txt.replace("ModuleOrient=moPortrait", "ModuleOrient=moLandscape"),
            multi_bad_dim,
            cadre_bad_axis,
        )):
            v_bad = f"VD{idx_b}"
            (self.ws / "Projects" / f"DomeR2.{v_bad}").write_text(mut_txt, encoding="utf-8-sig")
            blk_h2 = convert_orientation(
                self.store, project="DomeR2.PRJ", source_variant=v_bad, new_variant="VDY",
                target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=True,
            )
            self.assertEqual(blk_h2["status"], "blocked", (idx_b, blk_h2))
            self.assertIn("pvShdArrayDome", " ".join(blk_h2["issues"]), (idx_b, blk_h2))

        cadre_valid = (
            vc1_txt.replace("Cadre=0.000,0.000,0.000,0.000,", "Cadre=1.000,1.000,1.000,1.000,")
            .replace("LongShed=21.020000", "LongShed=23.020000")
            .replace("LargShed=1.996000", "LargShed=3.996000")
            .replace("PitchNS=5.160", "PitchNS=9.000")
        )
        for v_ok, ok_txt in (("VD8", cadre_valid), ("VD9", vc1_txt)):
            (self.ws / "Projects" / f"DomeR2.{v_ok}").write_text(ok_txt, encoding="utf-8-sig")
            ok_h2 = convert_orientation(
                self.store, project="DomeR2.PRJ", source_variant=v_ok, new_variant="VDZ",
                target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=True,
            )
            self.assertEqual(ok_h2["status"], "ready", (v_ok, ok_h2))

        # Round-4 H1: Angle-only reconversion blocks when stored spacing or shed dimensions would drift on rebuild
        ve0_txt = vc1_txt.replace("ModSpacingX=0.020", "ModSpacingX=0.0208").replace("DXModule=1.052", "DXModule=1.0528").replace("LongShed=21.020000", "LongShed=21.035200")
        ve1_txt = vc1_txt.replace("LongShed=21.020000", "LongShed=21.040000")
        for v_drift, d_txt in (("VE0", ve0_txt), ("VE1", ve1_txt)):
            (self.ws / "Projects" / f"DomeR2.{v_drift}").write_text(d_txt, encoding="utf-8-sig")
            self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant=v_drift, new_variant="VEY", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=True)["status"], "ready")
            self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant=v_drift, new_variant="VEY", target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=True)["status"], "blocked")

        # Round-3 M1: Unresolved PAN blocks angle-changing dome rebuild unless explicit dimensions are supplied,
        # while unchanged validated geometry preserves the scene
        (self.ws / "Projects" / "DomeR2.VCM").write_text(vc1_txt.replace("Mono440.PAN", "NoSuchMod.PAN"), encoding="utf-8-sig")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VCM", new_variant="VCN", target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=True)["status"], "ready")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VCM", new_variant="VCN", target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=True)["status"], "blocked")
        self.assertEqual(convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VCM", new_variant="VCN", target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0, "module_width_m": 1.032, "module_length_m": 1.996}, dry_run=True)["status"], "ready")

        # Round-3 M2: Non-dome conversion clears $00000C41 even with delayed/spaced root Flags = $00100C41
        delayed_root = re.sub(r"  Flags=\$[0-9A-Fa-f]{1,8}", ("\n" * 20) + "  Flags = $00100C41", vc1_txt, count=1)
        (self.ws / "Projects" / "DomeR2.VCP").write_text(delayed_root, encoding="utf-8-sig")
        non_dome_m2 = convert_orientation(self.store, project="DomeR2.PRJ", source_variant="VCP", new_variant="VCQ", target_type="fixed", params={"tilt_deg": 25.0, "azimuth_deg": 0.0}, dry_run=False)
        self.assertEqual(non_dome_m2["status"], "created", non_dome_m2)
        _, vcq_lines = self.store._text((self.ws / "Projects" / "DomeR2.VCQ").read_bytes())
        self.assertEqual(root_block(vcq_lines).one("Flags")[1], "$00100000")

        # Round-3 M3: Fractional target angles share canonical 3-decimal precision across pvDomeOrient & pvShdArrayDome
        frac_res = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCR",
            target_type="dome", params={"tilt_deg": 10.04, "azimuth_deg": 90.04, "base_slope_deg": 0.04}, dry_run=False,
        )
        self.assertEqual(frac_res["status"], "created", frac_res)
        vcr_txt = (self.ws / "Projects" / "DomeR2.VCR").read_text(encoding="utf-8-sig")
        for expected_tok in ("FieldTilt=10.04", "FieldAzim=90.04", "FieldAzim=-89.96", "BaseSlope=0.04",
                             "DInclin=10.040000", "DAzimut=90.040000", "BaseSlope=0.040000"):
            self.assertIn(expected_tok, vcr_txt)
        tiny_tilt = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCS",
            target_type="dome", params={"tilt_deg": 0.0004, "azimuth_deg": 90.0}, dry_run=True,
        )
        self.assertEqual(tiny_tilt["status"], "blocked", tiny_tilt)

        # Round-4 Low: Raw two-axis tilt separation validated before quantization, then rechecked after quantization
        t2_ok = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCT",
            target_type="tracker_2axis", params={"min_tilt_deg": 10.0006, "max_tilt_deg": 11.0006}, dry_run=False,
        )
        self.assertEqual(t2_ok["status"], "created", t2_ok)
        vct_txt = (self.ws / "Projects" / "DomeR2.VCT").read_text(encoding="utf-8-sig")
        self.assertIn("MinTilt=10.001", vct_txt)
        self.assertIn("MaxTilt=11.001", vct_txt)
        t2_bad = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCU",
            target_type="tracker_2axis", params={"min_tilt_deg": 10.0, "max_tilt_deg": 10.9999}, dry_run=True,
        )
        self.assertEqual(t2_bad["status"], "blocked", t2_bad)

        # Round-5 M2: Front/back TopSpacing or PitchNS mismatch preserves on matching angles, blocks angle-only rebuild
        vf0_txt = vc1_txt.replace("TopSpacing=0.200", "TopSpacing=0.203", 1)
        vf0_txt = re.sub(r"(IsMainField=False\s+)TopSpacing=0\.200", r"\g<1>TopSpacing=0.204", vf0_txt, count=1)
        vf1_txt = re.sub(r"(NoOrient=2.*?)PitchNS=5\.160", r"\g<1>PitchNS=5.161", vc1_txt, count=1, flags=re.S)
        self.assertNotEqual(vf0_txt, vc1_txt)
        self.assertNotEqual(vf1_txt, vc1_txt)
        for v_src, v_keep, tok_f, tok_b in (
            ("VF0", "VF3", "TopSpacing=0.203", "TopSpacing=0.204"),
            ("VF1", "VF4", "PitchNS=5.160", "PitchNS=5.161"),
        ):
            src_txt = vf0_txt if v_src == "VF0" else vf1_txt
            (self.ws / "Projects" / f"DomeR2.{v_src}").write_text(src_txt, encoding="utf-8-sig")
            keep_r5 = convert_orientation(
                self.store, project="DomeR2.PRJ", source_variant=v_src, new_variant=v_keep,
                target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
            )
            self.assertEqual(keep_r5["status"], "created", (v_src, keep_r5))
            kept_txt = (self.ws / "Projects" / f"DomeR2.{v_keep}").read_text(encoding="utf-8-sig")
            self.assertIn(tok_f, kept_txt)
            self.assertIn(tok_b, kept_txt)
            blk_r5 = convert_orientation(
                self.store, project="DomeR2.PRJ", source_variant=v_src, new_variant="VFY",
                target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=True,
            )
            self.assertEqual(blk_r5["status"], "blocked", (v_src, blk_r5))

        # Round-5 L1: Stored PanneauPVName module identity preserved on matching angles, blocked if rebuild would change it
        vf2_txt = re.sub(r"PanneauPVName=[^;\r\n]+;", "PanneauPVName=SiteCustom;", vc1_txt)
        self.assertIn("PanneauPVName=SiteCustom;1.032;1.996", vf2_txt)
        (self.ws / "Projects" / "DomeR2.VF2").write_text(vf2_txt, encoding="utf-8-sig")
        keep_pan = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VF2", new_variant="VF5",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0}, dry_run=False,
        )
        self.assertEqual(keep_pan["status"], "created", keep_pan)
        self.assertIn("PanneauPVName=SiteCustom;1.032;1.996", (self.ws / "Projects" / "DomeR2.VF5").read_text(encoding="utf-8-sig"))
        blk_pan = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VF2", new_variant="VFZ",
            target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0}, dry_run=True,
        )
        self.assertEqual(blk_pan["status"], "blocked", blk_pan)
        exp_same = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VF2", new_variant="VF6",
            target_type="dome", params={"tilt_deg": 10.0, "azimuth_deg": 90.0, "module_width_m": 1.032, "module_length_m": 1.996}, dry_run=False,
        )
        self.assertEqual(exp_same["status"], "created", exp_same)
        vf6_txt = (self.ws / "Projects" / "DomeR2.VF6").read_text(encoding="utf-8-sig")
        self.assertIn("PanneauPVName=SiteCustom;1.032;1.996", vf6_txt)
        self.assertNotIn("Mono440;1.032;1.996", vf6_txt)
        exp_upd = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VF2", new_variant="VF7",
            target_type="dome", params={"tilt_deg": 15.0, "azimuth_deg": 90.0, "module_width_m": 1.1, "module_length_m": 2.0}, dry_run=False,
        )
        self.assertEqual(exp_upd["status"], "created", exp_upd)
        self.assertIn("PanneauPVName=SiteCustom;1.100;2.000", (self.ws / "Projects" / "DomeR2.VF7").read_text(encoding="utf-8-sig"))

        # Round-5 L2: Two-axis tracker azimuth limits enforce raw and quantized min_phi_deg < max_phi_deg
        for v_id, lo, hi in (("VCV", 0.0, 0.0), ("VCW", -0.0004, 0.0004)):
            bad_az = convert_orientation(
                self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant=v_id,
                target_type="tracker_2axis", params={"min_phi_deg": lo, "max_phi_deg": hi}, dry_run=True,
            )
            self.assertEqual(bad_az["status"], "blocked", (lo, hi, bad_az))
            self.assertIn("min_phi_deg", " ".join(bad_az["issues"]), (lo, hi, bad_az))
        ok_az = convert_orientation(
            self.store, project="DomeR2.PRJ", source_variant="VC0", new_variant="VCX",
            target_type="tracker_2axis", params={"min_phi_deg": -0.001, "max_phi_deg": 0.001}, dry_run=True,
        )
        self.assertEqual(ok_az["status"], "ready", ok_az)


if __name__ == "__main__":
    unittest.main()

"""Comprehensive offline unit tests for the 11 production-discovered fixes (Issues 1-11)."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy.dc import create_dc_cabling_variant
from pvsyst_auto.energy.storage import create_grid_storage_variant
from pvsyst_auto.energy.system import create_grid_storage_system
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.cad_import import COLLADA_141_NS, parse_pvc_141
from pvsyst_auto.weather.horizon import HorizonFetchError, fetch_pvgis_horizon, resolve_design_horizon
from pvsyst_auto.workflows.batch import ASYNC_RECOMMENDED_THRESHOLD, run_batch_sweep
from pvsyst_auto.workflows.design import prepare_design_project, simulate_design
from pvsyst_auto.workflows.report import generate_report
from tests._fixtures import init_full_workspace, write_sfi_csv
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT


class ProductionFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = init_full_workspace(Path(self._tmp.name))
        (self.ws / "Sites" / "Geneva_MN90.SIT").write_text(SITE_TEXT, encoding="utf-8")
        (self.ws / "Meteo" / "Geneva_MN90_SYN.MET").write_text(MET_TEXT, encoding="utf-8")
        pan_txt, _ = synthesize_pan_from_datasheet(
            manufacturer="TestSolar", model="TS590", pnom_w=590.0, voc_v=51.8, isc_a=14.45,
            vmp_v=43.5, imp_a=13.57, n_cells_s=72, width_m=1.134, height_m=2.278,
        )
        ond_txt, _ = synthesize_ond_from_datasheet(
            manufacturer="TestInv", model="TI100_10M", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
            vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
            effic_max_pct=98.6, effic_euro_pct=98.2, nb_mppt=10, nb_inputs=20,
        )
        (self.ws / "ComposPV" / "PVmodules" / "TS590.PAN").write_text(pan_txt, encoding="utf-8")
        (self.ws / "ComposPV" / "Inverters" / "TI100.OND").write_text(ond_txt, encoding="utf-8")
        (self.ws / "ComposPV" / "PVmodules" / "Bifi440.PAN").write_text(UTILITY_PAN, encoding="utf-8")
        (self.ws / "ComposPV" / "Inverters" / "Inv50.OND").write_text(UTILITY_OND, encoding="utf-8")
        self.components = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.components)
        self.cli = _FakeUtilityCLI(self.ws, year=1990, nominal_dc_kw=140.42, use_sfi_writer=False)

    def test_issue1_btr_240s_factoring_and_prime_rejection(self) -> None:
        btr_txt, meta = synthesize_btr_from_datasheet(
            manufacturer="KyrgyzLFP", model="HV150", chemistry="LFP",
            nominal_voltage_v=768.0, n_cells_s=240, energy_kwh=150.0,
        )
        self.assertLessEqual(meta["n_cells_per_block"], 25)
        self.assertEqual(meta["n_cells_per_block"] * meta["n_blocks_s"], 240)
        self.assertIn(f"NCellSerie={meta['n_cells_per_block']}", btr_txt)
        self.assertIn(f"NBlockSerie={meta['n_blocks_s']}", btr_txt)
        (self.ws / "ComposPV" / "Batteries" / "Kyrgyz_240S.BTR").write_text(btr_txt, encoding="utf-8")
        listed = self.components.list("BTR", query="Kyrgyz_240S")
        self.assertEqual(listed["total"], 1)
        self.assertAlmostEqual(listed["items"][0]["specs"]["v_nom_v"], 768.0, places=1)
        with self.assertRaisesRegex(ValueError, "NCellSerie <= 25"):
            synthesize_btr_from_datasheet(
                manufacturer="Bad", model="Prime53", chemistry="LFP", n_cells_s=53, energy_kwh=50.0,
            )

    def test_issue2_and_6_auto_rscablage_3d_multi_slope_explicit_subarrays_and_multi_dc(self) -> None:
        prep = prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "Asym3D.PRJ", "year": 1990, "target_dc_kw": 140.42,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {
                "model_mode": "3d", "pitch_m": 8.0, "module_rows": 2,
                "sub_orientations": [
                    {"label": "SouthSlope", "tilt": 25.0, "azimuth": 0.0, "weight": 0.9, "base_slope_deg": 5.0},
                    {"label": "EastSlope", "tilt": 15.0, "azimuth": -90.0, "weight": 0.1},
                ],
            },
            "subarrays": [
                {"label": "Main14S", "n_mod_serie": 14, "n_string_ch": 16, "n_inv_mppt": 8, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
                {"label": "Short7S", "n_mod_serie": 7, "n_string_ch": 2, "n_inv_mppt": 2, "n_inverter": 1, "orientation_id": 2, "power_sharing_inverter_id": 0},
            ],
        })
        self.assertIn(prep["status"], ("prepared", "needs_review"), prep)
        self.assertTrue(self.store.validate_structure("Asym3D.PRJ", "VC0")["valid"])
        vc0 = (self.ws / "Projects" / "Asym3D.VC0").read_text(encoding="utf-8-sig")
        self.assertIn("NoOrient=1", vc0)
        self.assertIn("NoOrient=2", vc0)
        rs_lines = [ln.strip() for ln in vc0.splitlines() if "RSCablageCh=" in ln]
        self.assertEqual(len(rs_lines), 2)
        self.assertTrue(all(float(ln.split("=")[1]) > 10.0 for ln in rs_lines), rs_lines)

        dc_sub2 = create_dc_cabling_variant(
            self.store, project="Asym3D.PRJ", source_variant="VC0", new_variant="VC1",
            dc={"mode": "percent", "value": 1.2, "subarray_id": 2}, dry_run=False,
        )
        self.assertEqual(dc_sub2["status"], "created", dc_sub2)
        self.assertTrue(dc_sub2["dc"]["multi_subarray"])
        sub2_dc = next(s for s in dc_sub2["dc"]["subarrays"] if s["subarray_id"] == 2)
        self.assertEqual(sub2_dc["loss_percent"], "1.20")

        dc_all = create_dc_cabling_variant(
            self.store, project="Asym3D.PRJ", source_variant="VC0", new_variant="VC2",
            dc={"mode": "percent", "value": 1.0}, dry_run=False,
        )
        self.assertEqual(dc_all["status"], "created", dc_all)
        self.assertTrue(all(s["loss_percent"] == "1.00" for s in dc_all["dc"]["subarrays"]))

    def test_issue3_native_economics_sets_and_clears_root_flags(self) -> None:
        prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "EcoFlags.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        self.store.update_parameters(
            "EcoFlags.PRJ", "VC0",
            native_economics_updates={"mode": "set", "currency": "USD", "capex_total": 100000.0, "project_life_years": 25},
        )
        vc_set = (self.ws / "Projects" / "EcoFlags.VC0").read_text(encoding="utf-8-sig")
        self.assertIn("EconomicEval=TEcoEvaluation", vc_set)
        root_flag_set = next(ln.strip().split("=")[1] for ln in vc_set.splitlines()[:10] if ln.strip().startswith("Flags="))
        self.assertEqual(int(root_flag_set[1:], 16) & 0x04020000, 0x04020000)

        self.store.update_parameters("EcoFlags.PRJ", "VC0", native_economics_updates={"mode": "none"})
        vc_clr = (self.ws / "Projects" / "EcoFlags.VC0").read_text(encoding="utf-8-sig")
        self.assertNotIn("EconomicEval=TEcoEvaluation", vc_clr)
        root_flag_clr = next(ln.strip().split("=")[1] for ln in vc_clr.splitlines()[:10] if ln.strip().startswith("Flags="))
        self.assertEqual(int(root_flag_clr[1:], 16) & 0x00020000, 0)

        # No-op on variant with Flags=$05000001 and no TEcoEvaluation block (e.g. _DEMO_Commercial.VC2)
        from pvsyst_auto.project.variant_updates import replace_native_economics
        demo_lines = ["PVObject_=pvVCalcul\n", "  Flags=$05000001\n", "  PVObject_Sys=pvSystem\n", "End of PVObject pvVCalcul\n"]
        before_demo = list(demo_lines)
        res_noop = replace_native_economics(demo_lines, {"mode": "none"})
        self.assertFalse(res_noop["previously_configured"])
        self.assertEqual(demo_lines, before_demo)

    def test_issue4_builtin_btr_discoverable_and_power_ceiling_preflight(self) -> None:
        listed = self.components.list("BTR", library="builtin")
        self.assertGreaterEqual(listed["total"], 2)
        names = {item["name"] for item in listed["items"]}
        self.assertIn("Generic_LI_Module_180Ah.BTR", names)
        detail = self.components.inspect("BTR", "Generic_LI_Module_180Ah.BTR", library="builtin")
        self.assertEqual(detail["format"], "embedded_builtin")
        self.assertAlmostEqual(detail["specs"]["v_nom_v"], 25.6)
        self.assertAlmostEqual(detail["specs"]["module_voltage_v"], 25.6)
        self.assertAlmostEqual(detail["specs"]["nominal_energy_kwh"], 4.608)
        self.assertAlmostEqual(detail["specs"]["max_charge_kw_per_module"], 4.5)

        prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "BtrCeil.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        base_st = {
            "strategy": "peak_shaving", "grid_limit_kw": 80.0, "soc_min": 0.2, "soc_max": 0.9,
            "initial_soc": 0.5, "reserve_soc": 0.2, "max_discharge_ac_kw": 75.0,
            "charger_max_efficiency_pct": 96.0, "charger_euro_efficiency_pct": 95.0,
            "battery_inverter_max_efficiency_pct": 96.0, "battery_inverter_euro_efficiency_pct": 95.0,
        }
        batt = {
            "file_name": "Generic_LI_Module_180Ah.BTR", "library": "builtin",
            "series_count": 16, "parallel_count": 1, "monthly_temperature_c": [20.0] * 12,
            "cycle_sow": 0.8, "static_sow": 0.8,
        }
        blk = create_grid_storage_system(
            self.store, project="BtrCeil.PRJ", source_variant="VC0", new_variant="VC1",
            battery=batt, storage={**base_st, "max_charge_ac_kw": 75.0}, dry_run=True,
        )
        self.assertEqual(blk["status"], "blocked")
        self.assertIn("72.0 kW", str(blk["issues"]))

        ok = create_grid_storage_system(
            self.store, project="BtrCeil.PRJ", source_variant="VC0", new_variant="VC1",
            battery=batt, storage={**base_st, "max_charge_ac_kw": 70.0}, dry_run=False,
        )
        self.assertEqual(ok["status"], "created", ok)
        self.assertLessEqual(len(ok["diff"]), 4000)
        self.assertAlmostEqual(ok["battery_bank"]["module_voltage_v"], 25.6)
        self.assertAlmostEqual(ok["battery_bank"]["pack_voltage_v"], 409.6)
        self.assertAlmostEqual(ok["battery_bank"]["nominal_energy_kwh"], 73.728)
        self.assertAlmostEqual(ok["battery_bank"]["usable_energy_kwh"], round(73.728 * 0.7, 3))

        blk_upd = create_grid_storage_variant(
            self.store, project="BtrCeil.PRJ", source_variant="VC1", new_variant="VC2",
            updates={"max_charge_ac_kw": 75.0}, dry_run=True,
        )
        self.assertEqual(blk_upd["status"], "blocked")
        self.assertIn("72.0 kW", str(blk_upd["issues"]))

    def test_issue5_zero_export_high_curtailment_downgrades_pr_too_low(self) -> None:
        csv_path = self.ws / "UserHourly" / "ZeroExp.CSV"
        t0 = datetime(2024, 6, 1, 0, 0)
        rows = []
        for h in range(48):
            dt = t0 + timedelta(hours=h)
            day = 8 <= dt.hour < 16
            rows.append([
                dt.strftime("%d/%m/%y %H:%M"),
                700.0 if day else 0.0,
                100.0 if day else 0.0,
                20.0 if day else 0.0,
                75.0 if day else 0.0,
                0.20 if day else 0.0,
            ])
        write_sfi_csv(
            csv_path,
            [("GlobInc", "W/m2"), ("EArray", "kW"), ("E_Grid", "kW"), ("EUnused", "kW"), ("PR", "ratio")],
            rows,
        )
        diag = diagnose_simulation_csv(csv_path)
        by_code = {f["code"]: f for f in diag["findings"]}
        self.assertIn("GRID_CURTAILMENT_HIGH", by_code)
        self.assertIn("PR_TOO_LOW", by_code)
        self.assertEqual(by_code["PR_TOO_LOW"]["severity"], "info")
        self.assertIn("curtailment", by_code["PR_TOO_LOW"]["message"].lower())

    def test_issue7_night_auxiliary_consumption_accounting_and_excel(self) -> None:
        csv_path = self.ws / "UserHourly" / "NightAux.CSV"
        t0 = datetime(2024, 1, 1, 0, 0)
        rows = []
        for h in range(48):
            dt = t0 + timedelta(hours=h)
            day = 8 <= dt.hour < 16
            rows.append([
                dt.strftime("%d/%m/%y %H:%M"),
                600.0 if day else 0.0,
                100.0 if day else 0.0,
                95.0 if day else -2.0,
                0.82 if day else 0.0,
            ])
        write_sfi_csv(
            csv_path,
            [("GlobInc", "W/m2"), ("EArray", "kW"), ("E_Grid", "kW"), ("PR", "ratio")],
            rows,
        )
        ev = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "TrfSite", "csv_name": "NightAux.CSV", "installed_dc_kw": 100.0, "capex_total": 80000.0}],
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10, "import_tariff": 0.0},
            financial={"currency": "USD", "project_life_years": 25},
        )
        sc = ev["scenarios"][0]
        self.assertAlmostEqual(sc["gross_export_kwh"], 16 * 95.0, places=2)
        self.assertAlmostEqual(sc["night_auxiliary_import_kwh"], 32 * 2.0, places=2)
        self.assertAlmostEqual(sc["net_grid_energy_kwh"], 16 * 95.0 - 32 * 2.0, places=2)
        self.assertTrue(any("Night auxiliary" in w for w in sc["warnings"]))

        rep = generate_report(
            workspace=self.ws, store=self.store, title="Night Aux Test", output_name="night_aux.html",
            excel_output_name="night_aux.xlsx",
            scenarios=[{"label": "TrfSite", "csv_name": "NightAux.CSV", "installed_dc_kw": 100.0, "capex_total": 80000.0}],
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10, "import_tariff": 0.0},
            financial={"currency": "USD", "project_life_years": 25},
            language="en", plotlyjs="cdn", overwrite=True,
        )
        self.assertEqual(rep["status"], "generated")
        import openpyxl
        wb = openpyxl.load_workbook(self.ws / "Results" / "night_aux.xlsx", data_only=False)
        assump_texts = [str(wb["Assumptions"].cell(row=r, column=1).value or "") for r in range(1, 55)]
        self.assertTrue(any("net_grid_energy_kwh" in s for s in assump_texts))
        self.assertTrue(any("gross_export_kwh" in s for s in assump_texts))
        self.assertTrue(any("night_auxiliary_import_kwh" in s for s in assump_texts))

    def test_issue8_and_9_compact_response_dry_run_ack_and_relaxed_lexer(self) -> None:
        sources = {
            "DS1": {
                "kind": "manufacturer", "title": "Spec CN", "locator": "p1", "model": "CN-100K",
                "text": "CN-100K 额定交流功率 100 千瓦, 最大直流电压 1100 伏, MPPT范围 200 V - 1000 V, 最大效率 98.6 %, 欧洲效率 98.2 %, MPPT数量 10 路, 组串输入 20 串, 尺寸 1050 × 660 × 363 mm, 重量 85 千克",
            },
        }
        decls = [
            {"field": "PNomConv", "value": 100, "unit": "kW", "source_id": "DS1", "excerpt": "100 千瓦", "source_value_text": "100", "source_unit_text": "千瓦"},
            {"field": "VAbsMax", "value": 1100, "unit": "V", "source_id": "DS1", "excerpt": "1100 伏", "source_value_text": "1100", "source_unit_text": "伏"},
            {"field": "VMppMin", "value": 200, "unit": "V", "source_id": "DS1", "excerpt": "200 V", "source_value_text": "200", "source_unit_text": "V"},
            {"field": "VMPPMax", "value": 1000, "unit": "V", "source_id": "DS1", "excerpt": "1000 V", "source_value_text": "1000", "source_unit_text": "V"},
            {"field": "EfficMax", "value": 98.6, "unit": "%", "source_id": "DS1", "excerpt": "98.6 %", "source_value_text": "98.6", "source_unit_text": "%"},
            {"field": "EfficEuro", "value": 98.2, "unit": "%", "source_id": "DS1", "excerpt": "98.2 %", "source_value_text": "98.2", "source_unit_text": "%"},
            {"field": "NbMPPT", "value": 10, "unit": "count", "source_id": "DS1", "excerpt": "10 路", "source_value_text": "10", "source_unit_text": "路"},
            {"field": "NbInputs", "value": 20, "unit": "count", "source_id": "DS1", "excerpt": "20 串", "source_value_text": "20", "source_unit_text": "串"},
            {"field": "Width", "value": 1050, "unit": "mm", "source_id": "DS1", "excerpt": "1050 × 660 × 363 mm", "source_value_text": "1050", "source_unit_text": "mm"},
            {"field": "Height", "value": 660, "unit": "mm", "source_id": "DS1", "excerpt": "1050 × 660 × 363 mm", "source_value_text": "660", "source_unit_text": "mm"},
        ]
        dry_relaxed = build_sourced_component(
            self.components, component_type="OND", new_name="CN100.OND", manufacturer="CNInv", model="CN-100K",
            sources=sources, declarations=decls, dry_run=True, acknowledge_inherited_model=False, strict_lexer=False,
        )
        self.assertEqual(dry_relaxed["status"], "needs_review", dry_relaxed["issues"])
        self.assertTrue(dry_relaxed.get("requires_acknowledgement"))
        self.assertIn("acknowledge_inherited_model=true", dry_relaxed.get("next_step", ""))
        self.assertLessEqual(len(dry_relaxed["diff"]), 4000)

        dry_strict = build_sourced_component(
            self.components, component_type="OND", new_name="CN100S.OND", manufacturer="CNInv", model="CN-100K",
            sources=sources, declarations=decls, dry_run=True, acknowledge_inherited_model=False, strict_lexer=True,
        )
        self.assertEqual(dry_strict["status"], "blocked")

    def test_issue10_batch_threshold_and_horizon_cache_and_fallback(self) -> None:
        self.assertEqual(ASYNC_RECOMMENDED_THRESHOLD, 4)
        prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "Batch4.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        import threading
        self.cli._lock = threading.RLock()
        self.cli.list_projects = lambda: ["Batch4.PRJ"]
        self.cli.list_variants = lambda p: ["VC0"]
        dry_b = run_batch_sweep(
            self.cli, project="Batch4.PRJ", variant="VC0", sweep_name="Sw4",
            grid={"tilt": [15, 20, 25, 30]}, dry_run=True, background=None,
        )
        self.assertEqual(dry_b["status"], "ready")
        self.assertTrue(dry_b["recommended_background"])
        self.assertTrue(any("background=True" in w for w in dry_b["warnings"]))

        # Horizon cache reuse + graceful SSL/network fallback
        cache_dir = self.ws / "UserData" / ".horizon_cache"
        payload = json.dumps({
            "inputs": {"location": {"latitude": 46.2, "longitude": 6.15}},
            "outputs": {"horizon_profile": [{"A": -180, "H_hor": 2.0}, {"A": -90, "H_hor": 5.0}, {"A": 0, "H_hor": 3.0}, {"A": 90, "H_hor": 6.0}, {"A": 180, "H_hor": 2.0}]},
        }).encode("utf-8")
        with patch("pvsyst_auto.weather.horizon._pvgis_horizon_get", return_value=(json.loads(payload), "https://re.jrc.ec.europa.eu/api/v5_3/printhorizon")) as m_get:
            h1 = fetch_pvgis_horizon(46.2, 6.15, cache_dir=cache_dir)
            h2 = fetch_pvgis_horizon(46.2, 6.15, cache_dir=cache_dir)
            self.assertEqual(m_get.call_count, 1)
            self.assertFalse(h1["cache_hit"])
            self.assertTrue(h2["cache_hit"])

        with patch("pvsyst_auto.weather.horizon._pvgis_horizon_get", side_effect=HorizonFetchError("SSL CERTIFICATE_VERIFY_FAILED")):
            hz_val, hz_info = resolve_design_horizon(
                workspace=self.ws, horizon_spec=None,
                weather_spec={"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET", "fetch_horizon": True},
                sit_name="Geneva_MN90.SIT", dry_run=False,
            )
            self.assertEqual(hz_val["mode"], "none")
            self.assertTrue(hz_info["fallback_used"])
            self.assertTrue(any("SSL" in w for w in hz_info["warnings"]))

    def test_issue11_pvc_gis_enu_180_flip_and_pvsyst_opt_out(self) -> None:
        # GIS ENU (+X=East, +Y=North): South-facing table has bottom at y=10, top at y=10+proj;
        # North obstacle at y=+30, East obstacle at x=+40.
        proj = 4.0 * math.cos(math.radians(25.0))
        rise = 4.0 * math.sin(math.radians(25.0))
        top = [(-5.0, 10.0, 1.0), (5.0, 10.0, 1.0), (5.0, 10.0 + proj, 1.0 + rise), (-5.0, 10.0 + proj, 1.0 + rise)]
        bot = [(x, y, z - 0.05) for x, y, z in top]
        flt = " ".join(f"{v:.4f}" for p in (*top, *bot) for v in p)
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="{COLLADA_141_NS}" version="1.4.1">
  <asset><unit meter="1.0" name="meter" /></asset>
  <library_materials><material id="M0" name="PV" /><material id="M1" name="Bldg" /></library_materials>
  <library_geometries>
    <geometry id="T0"><mesh>
      <source id="T0-p"><float_array id="T0-a" count="24">{flt}</float_array></source>
      <vertices id="T0-v"><input semantic="POSITION" source="#T0-p" /></vertices>
      <triangles material="M0" count="2"><input semantic="VERTEX" source="#T0-v" offset="0" /><p>0 1 2 0 2 3</p></triangles>
      <frame_parameters><module_width>1000</module_width><module_height>2000</module_height></frame_parameters>
    </mesh></geometry>
    <geometry id="ObsN"><mesh>
      <source id="ObsN-p"><float_array id="ObsN-a" count="12">40 30 0  45 30 0  45 30 10  40 30 10</float_array></source>
      <vertices id="ObsN-v"><input semantic="POSITION" source="#ObsN-p" /></vertices>
      <triangles material="M1" count="2"><input semantic="VERTEX" source="#ObsN-v" offset="0" /><p>0 1 2 0 2 3</p></triangles>
    </mesh></geometry>
  </library_geometries>
  <library_visual_scenes><visual_scene id="S"><node id="N">
    <instance_geometry url="#T0" /><instance_geometry url="#ObsN" />
  </node></visual_scene></library_visual_scenes>
</COLLADA>"""
        (self.ws / "UserData" / "GisEnu.pvc").write_text(xml, encoding="utf-8")
        p_gis = parse_pvc_141(self.ws, "GisEnu.pvc")
        self.assertTrue(p_gis["xy_rotated_180_to_pvsyst"])
        self.assertAlmostEqual(p_gis["dominant_azimuth_deg"], 0.0, places=2)
        self.assertAlmostEqual(p_gis["tables"][0]["origin_m"][1], -10.0, places=3)
        # GIS North (+30) & East (+40) -> PVsyst North (-30) & East (-40)
        self.assertAlmostEqual(p_gis["obstacles"][0]["vertices"][0][0], -40.0, places=3)
        self.assertAlmostEqual(p_gis["obstacles"][0]["vertices"][0][1], -30.0, places=3)

        p_raw = parse_pvc_141(self.ws, "GisEnu.pvc", coordinate_system="pvsyst")
        self.assertFalse(p_raw["xy_rotated_180_to_pvsyst"])
        self.assertAlmostEqual(abs(p_raw["dominant_azimuth_deg"]), 180.0, places=2)

        # P1-4: Southern Hemisphere (Sydney -33.87) keeps GIS ENU axes unflipped (+X=East, +Y=North)
        # and maps North->0 deg, East(+X)->-90 deg, West(-X)->+90 deg per PVsyst SH convention.
        top_n = [(-5.0, 10.0 + proj, 1.0), (5.0, 10.0 + proj, 1.0), (5.0, 10.0, 1.0 + rise), (-5.0, 10.0, 1.0 + rise)]
        bot_n = [(x, y, z - 0.05) for x, y, z in top_n]
        flt_n = " ".join(f"{v:.4f}" for p in (*top_n, *bot_n) for v in p)
        top_e = [(10.0 + proj, -5.0, 1.0), (10.0 + proj, 5.0, 1.0), (10.0, 5.0, 1.0 + rise), (10.0, -5.0, 1.0 + rise)]
        bot_e = [(x, y, z - 0.05) for x, y, z in top_e]
        flt_e = " ".join(f"{v:.4f}" for p in (*top_e, *bot_e) for v in p)
        for fname, flt_s, exp_az in (("ShNorth.pvc", flt_n, 0.0), ("ShEast.pvc", flt_e, -90.0)):
            xml_sh = (
                f'<?xml version="1.0" encoding="utf-8"?><COLLADA xmlns="{COLLADA_141_NS}" version="1.4.1">'
                f'<asset><unit meter="1.0" name="meter" /></asset>'
                f'<library_materials><material id="M0" name="PV" /><material id="M1" name="Bldg" /></library_materials>'
                f'<library_geometries><geometry id="T0"><mesh><source id="T0-p"><float_array id="T0-a" count="24">{flt_s}</float_array></source>'
                f'<vertices id="T0-v"><input semantic="POSITION" source="#T0-p" /></vertices>'
                f'<triangles material="M0" count="2"><input semantic="VERTEX" source="#T0-v" offset="0" /><p>0 1 2 0 2 3</p></triangles>'
                f'<frame_parameters><module_width>1000</module_width><module_height>2000</module_height></frame_parameters></mesh></geometry>'
                f'<geometry id="ObsN"><mesh><source id="ObsN-p"><float_array id="ObsN-a" count="12">40 30 0  45 30 0  45 30 10  40 30 10</float_array></source>'
                f'<vertices id="ObsN-v"><input semantic="POSITION" source="#ObsN-p" /></vertices>'
                f'<triangles material="M1" count="2"><input semantic="VERTEX" source="#ObsN-v" offset="0" /><p>0 1 2 0 2 3</p></triangles></mesh></geometry></library_geometries>'
                f'<library_visual_scenes><visual_scene id="S"><node id="N"><instance_geometry url="#T0" /><instance_geometry url="#ObsN" /></node></visual_scene></library_visual_scenes></COLLADA>'
            )
            (self.ws / "UserData" / fname).write_text(xml_sh, encoding="utf-8")
            p_sh = parse_pvc_141(self.ws, fname, site_latitude=-33.87)
            self.assertFalse(p_sh["xy_rotated_180_to_pvsyst"])
            self.assertEqual(p_sh["hemisphere"], "south")
            self.assertAlmostEqual(p_sh["dominant_azimuth_deg"], exp_az, places=2)
            # GIS North (+30) & East (+40) remain (+40, +30) unflipped in PVsyst Southern Hemisphere
            self.assertAlmostEqual(p_sh["obstacles"][0]["vertices"][0][0], 40.0, places=3)
            self.assertAlmostEqual(p_sh["obstacles"][0]["vertices"][0][1], 30.0, places=3)

    def test_codex_r1_explicit_subarray_voltage_current_mppt_and_3d_guards(self) -> None:
        from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan, build_multi_orient_3d_tables
        from pvsyst_auto.workflows.utility_validation import _apportion_sub_orientations

        # P1-1: VMaxIEC=1000V + V/degC muVocSpec=-0.15 must block 21S (cold Voc > 1000V)
        import re as _re
        pan_v_raw, _ = synthesize_pan_from_datasheet(
            manufacturer="VTest", model="V50", pnom_w=500.0, voc_v=50.0, isc_a=12.6,
            vmp_v=42.0, imp_a=11.9, n_cells_s=72, width_m=1.134, height_m=2.278, vmax_iec_v=1000.0,
        )
        pan_v = _re.sub(r"muVocSpec=[^\r\n]+", "muVocSpec=-0.15", pan_v_raw)
        (self.ws / "ComposPV" / "PVmodules" / "V50_1000V.PAN").write_text(pan_v, encoding="utf-8")
        pan_info = self.components.inspect("PAN", "V50_1000V.PAN", library="workspace")
        ond_info = self.components.inspect("OND", "TI100.OND", library="workspace")
        with self.assertRaisesRegex(ValueError, "exceeds voltage limit"):
            build_explicit_subarrays_plan(
                self.store, pan_info, ond_info,
                [{"n_mod_serie": 21, "n_string_ch": 10, "n_inv_mppt": 10, "n_inverter": 1}],
                min_ambient_c=-10.0,
            )

        # P1-2: 50 strings on 1x10-MPPT inverter exceeds current ceiling
        with self.assertRaisesRegex(ValueError, "per-MPPT operating current|DC current ceiling"):
            build_explicit_subarrays_plan(
                self.store, pan_info, ond_info,
                [{"n_mod_serie": 14, "n_string_ch": 50, "n_inv_mppt": 10, "n_inverter": 1}],
            )

        # P2-1: Dedicated inverter partial MPPT allocation rejected
        with self.assertRaisesRegex(ValueError, "must allocate all 10 MPPTs"):
            build_explicit_subarrays_plan(
                self.store, pan_info, ond_info,
                [{"n_mod_serie": 14, "n_string_ch": 5, "n_inv_mppt": 5, "n_inverter": 1}],
            )

        # P2-4: Combining subarrays + capacity blocked; omitting weight on sub_orientations allowed
        blk_combo = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "ComboBad.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "capacity": {"series_modules": 14, "strings_per_mppt": 2, "inverter_count": 1},
            "subarrays": [{"n_mod_serie": 14, "n_string_ch": 10, "n_inv_mppt": 10, "n_inverter": 1}],
        })
        self.assertEqual(blk_combo["status"], "blocked")
        self.assertIn("cannot be combined", str(blk_combo["issues"]))

        ok_no_w = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "NoWeightSub.PRJ", "year": 1990, "target_dc_kw": 140.42,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {
                "model_mode": "3d", "pitch_m": 8.0, "module_rows": 2,
                "sub_orientations": [
                    {"tilt": 20.0, "azimuth": 0.0},
                    {"tilt": 15.0, "azimuth": -90.0},
                ],
            },
            "subarrays": [
                {"n_mod_serie": 14, "n_string_ch": 16, "n_inv_mppt": 8, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
                {"n_mod_serie": 7, "n_string_ch": 2, "n_inv_mppt": 2, "n_inverter": 1, "orientation_id": 2, "power_sharing_inverter_id": 0},
            ],
        })
        self.assertIn(ok_no_w["status"], ("ready", "needs_review"), ok_no_w["issues"])

        # P1-3: East (-90) & West (+90) 3D shed groups must have disjoint X extents
        tables_ew = build_multi_orient_3d_tables(
            [
                {"orientation_id": 1, "tilt_deg": 20.0, "azimuth_deg": -90.0, "pitch_m": 7.0, "shed_count": 10, "module_rows": 2, "module_count": 200},
                {"orientation_id": 2, "tilt_deg": 20.0, "azimuth_deg": 90.0, "pitch_m": 7.0, "shed_count": 10, "module_rows": 2, "module_count": 200},
            ],
            module_width_m=1.134, module_length_m=2.278,
        )
        def _x_bounds(tbls):
            lo, hi = math.inf, -math.inf
            for t in tbls:
                ox, _, _ = t["origin_m"]
                az = math.radians(t["azimuth_deg"])
                hl = 0.5 * t["long_shed_m"]
                ux = math.cos(az)
                vx = -math.sin(az) * t["larg_shed_m"] * math.cos(math.radians(t["tilt_deg"]))
                for cx in (ox - hl * ux, ox + hl * ux, ox - hl * ux + vx, ox + hl * ux + vx):
                    lo, hi = min(lo, cx), max(hi, cx)
            return lo, hi
        _, g1_max = _x_bounds([t for t in tables_ew if t["orientation_id"] == 1])
        g2_min, _ = _x_bounds([t for t in tables_ew if t["orientation_id"] == 2])
        self.assertGreater(g2_min - g1_max, 19.0)

        # P1-9: Table count ceiling enforced before allocation
        with self.assertRaisesRegex(ValueError, "exceeding the ceiling of 2000"):
            build_multi_orient_3d_tables(
                [{"orientation_id": 1, "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 8.0, "module_rows": 1, "module_columns": 1, "module_count": 5000}],
                module_width_m=1.134, module_length_m=2.278,
            )

        # P2-3: 2 x 4-MPPT inverters across 3 equal orientations -> [4, 2, 2]
        apport = _apportion_sub_orientations(
            [{"tilt": 20, "azimuth": -45, "weight": 1}, {"tilt": 20, "azimuth": 0, "weight": 1}, {"tilt": 20, "azimuth": 45, "weight": 1}],
            {"inverter_count": 2, "mppt_per_inverter": 4, "string_count": 16, "series_modules": 14},
        )
        self.assertEqual([e["n_inv_mppt"] for e in apport], [4, 2, 2])

        # P2-2: Per-orientation module_rows=4 (>9m chord) must reject pitch_m=6.0
        bad_pitch = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "BadSubPitch.PRJ", "year": 1990, "target_dc_kw": 140.42,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {
                "model_mode": "3d", "pitch_m": 8.0, "module_rows": 2,
                "sub_orientations": [
                    {"tilt": 15.0, "azimuth": 0.0, "module_rows": 4, "pitch_m": 6.0},
                ],
            },
            "subarrays": [{"n_mod_serie": 14, "n_string_ch": 10, "n_inv_mppt": 10, "n_inverter": 1, "orientation_id": 1}],
        })
        self.assertEqual(bad_pitch["status"], "blocked")
        self.assertIn("pitch_m", str(bad_pitch["issues"]))

        # P2-10: Partition shading with ambiguous mixed string lengths on same orientation blocked
        bad_part = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "BadPart.PRJ", "year": 1990, "target_dc_kw": 140.42,
            "tilt": 20.0, "azimuth": 0.0,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {"model_mode": "3d", "pitch_m": 8.0, "shed_count": 7, "module_rows": 2, "module_columns": 17, "electrical_shading": "partition"},
            "subarrays": [
                {"n_mod_serie": 14, "n_string_ch": 16, "n_inv_mppt": 8, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
                {"n_mod_serie": 7, "n_string_ch": 2, "n_inv_mppt": 2, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
            ],
        })
        self.assertEqual(bad_part["status"], "blocked")
        self.assertIn("ambiguous mixed string lengths", str(bad_part["issues"]))

        # R2-P2-1: Supplying explicit partitions_x & partitions_y unblocks mixed-length partition shading
        ok_part = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "OkPart.PRJ", "year": 1990, "target_dc_kw": 140.42,
            "tilt": 20.0, "azimuth": 0.0,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {
                "model_mode": "3d", "pitch_m": 8.0, "shed_count": 7, "module_rows": 2, "module_columns": 17,
                "electrical_shading": {"mode": "partition", "partitions_x": 1, "partitions_y": 2},
            },
            "subarrays": [
                {"n_mod_serie": 14, "n_string_ch": 16, "n_inv_mppt": 8, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
                {"n_mod_serie": 7, "n_string_ch": 2, "n_inv_mppt": 2, "n_inverter": 1, "orientation_id": 1, "power_sharing_inverter_id": 0},
            ],
        })
        self.assertIn(ok_part["status"], ("ready", "needs_review"), ok_part["issues"])

        # R2-P1: Site min_ambient_c=-30 via auto_sizing propagates to explicit subarrays (19S TS590 cold Voc 1124.9V > 1100V)
        cold_blk = prepare_design_project(self.cli, self.store, dry_run=True, spec={
            "scope": "ground_sheds", "new_project": "ColdSub.PRJ", "year": 1990, "target_dc_kw": 112.1,
            "tilt": 20.0, "azimuth": 0.0,
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "auto_sizing": {"min_ambient_c": -30.0},
            "subarrays": [{"n_mod_serie": 19, "n_string_ch": 10, "n_inv_mppt": 10, "n_inverter": 1}],
        })
        self.assertIn(cold_blk["status"], ("blocked", "failed"))
        self.assertIn("exceeds voltage limit", str(cold_blk["issues"]))
        self.assertIn("1124.9", str(cold_blk["issues"]))

        # R2-P2-2: 3D multi-orientation summary shed_count & collector_width_m match finalized 3D tables
        from pvsyst_auto.project.template import synthesize_utility_project
        synth_sync = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="RegularSheds", pan_name="TS590.PAN", ond_name="TI100.OND",
            include_3d_scene=True, independent_mppt=True, pitch_m=8.0, module_rows=2, shed_count=10,
            sub_orientations=[
                {"tilt_deg": 25.0, "azimuth_deg": 0.0, "n_mod_serie": 14, "n_string_ch": 16, "n_inverter": 1, "n_inv_mppt": 8, "power_sharing_inverter_id": 0},
                {"tilt_deg": 15.0, "azimuth_deg": -90.0, "n_mod_serie": 7, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": 0},
            ],
        )
        self.assertEqual([s["shed_count"] for s in synth_sync["utility_summary"]["sub_orientations"]], [10, 7])
        # Odd module count (15 mods with requested 2 rows -> reduced to 1 row) updates collector_width_m & GCR
        synth_odd = synthesize_utility_project(
            self.store, site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            field_type="RegularSheds", pan_name="TS590.PAN", ond_name="TI100.OND",
            include_3d_scene=True, independent_mppt=True, pitch_m=8.0, module_rows=2, shed_count=5,
            sub_orientations=[
                {"tilt_deg": 20.0, "azimuth_deg": 0.0, "n_mod_serie": 15, "n_string_ch": 1, "n_inverter": 1, "n_inv_mppt": 1},
            ],
        )
        odd_s = synth_odd["utility_summary"]["sub_orientations"][0]
        self.assertEqual(odd_s["module_rows"], 1)
        self.assertAlmostEqual(odd_s["collector_width_m"], 2.278, places=3)
        self.assertAlmostEqual(odd_s["gcr"], round(2.278 / 8.0, 4), places=4)

    def test_codex_r1_diagnostics_economics_excel_gate_dataro_btr_dc_tracker_and_lexer(self) -> None:
        # P1-5: EArray absent, E_Grid=20, EGrdLim=15, PR=0.20 -> effective PR=0.35 (<0.50), must NOT downgrade to info
        csv_curt = self.ws / "UserHourly" / "CurtLowPR.CSV"
        t0 = datetime(2024, 6, 1, 0, 0)
        rows_c = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"),
                   700.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0,
                   20.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0,
                   15.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0,
                   0.20 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0] for h in range(48)]
        write_sfi_csv(csv_curt, [("GlobInc", "W/m2"), ("E_Grid", "kW"), ("EGrdLim", "kW"), ("PR", "ratio")], rows_c)
        diag_c = diagnose_simulation_csv(csv_curt)
        pr_f = next(f for f in diag_c["findings"] if f["code"] == "PR_TOO_LOW")
        self.assertEqual(pr_f["severity"], "critical")
        self.assertIn("0.3500", pr_f["message"])

        # P2-6: EToGrid=100, EFrGrid=10 (no E_Grid, no E_User) -> net=90, night_aux=0 (daytime import)
        csv_net = self.ws / "UserHourly" / "SplitMeter.CSV"
        rows_n = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), 100.0, 10.0] for h in range(24)]
        write_sfi_csv(csv_net, [("EToGrid", "kW"), ("EFrGrid", "kW")], rows_n)
        ev_n = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "Split", "csv_name": "SplitMeter.CSV", "installed_dc_kw": 100.0, "capex_total": 80000.0}],
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10, "import_tariff": 0.0},
            financial={"currency": "USD", "project_life_years": 25},
        )
        sc_n = ev_n["scenarios"][0]
        self.assertAlmostEqual(sc_n["net_grid_energy_kwh"], 24 * 90.0, places=2)
        self.assertAlmostEqual(sc_n["gross_export_kwh"], 24 * 100.0, places=2)
        self.assertAlmostEqual(sc_n["night_auxiliary_import_kwh"], 0.0, places=2)

        # P2-7: Excel verification_gate stays at fixed row 44; HTML shows all 3 energy KPIs even when econ suppressed
        csv_aux = self.ws / "UserHourly" / "AuxGate.CSV"
        rows_a = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"),
                   600.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0,
                   100.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0,
                   95.0 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else -2.0,
                   0.82 if 8 <= (t0 + timedelta(hours=h)).hour < 16 else 0.0] for h in range(48)]
        write_sfi_csv(csv_aux, [("GlobInc", "W/m2"), ("EArray", "kW"), ("E_Grid", "kW"), ("PR", "ratio")], rows_a)
        rep_g = generate_report(
            workspace=self.ws, store=self.store, title="Gate Row Test", output_name="gate_aux.html",
            excel_output_name="gate_aux.xlsx",
            scenarios=[{"label": "S1", "csv_name": "AuxGate.CSV", "installed_dc_kw": 100.0, "capex_total": 80000.0}],
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10, "import_tariff": 0.0},
            financial={"currency": "USD", "project_life_years": 25},
            verification_gate={"confidence_tier": "blocked_diagnostic_only", "suppress_headline_economics": True, "verdict_en": "Blocked"},
            language="en", plotlyjs="cdn", overwrite=True,
        )
        self.assertEqual(rep_g["status"], "generated")
        html_txt = (self.ws / "Results" / "gate_aux.html").read_text(encoding="utf-8")
        self.assertIn("Gross Export", html_txt)
        self.assertIn("Net Grid Energy", html_txt)
        self.assertIn("Night Aux / No-Load Draw", html_txt)
        import openpyxl
        wb_g = openpyxl.load_workbook(self.ws / "Results" / "gate_aux.xlsx", data_only=False)
        self.assertEqual(wb_g["Assumptions"]["A44"].value, "Conclusion Confidence Gate")

        # P1-7: Loose DataRO builtin BTR directly under builtin_root/Batteries enforces power ceiling
        dataro_compos = self.ws.parent / "DataRO_ComposPV"
        (dataro_compos / "Batteries").mkdir(parents=True, exist_ok=True)
        btr_ro, _ = synthesize_btr_from_datasheet(
            manufacturer="DataROLab", model="RO50", chemistry="LFP",
            nominal_voltage_v=51.2, n_cells_s=16, energy_kwh=5.12,
        )
        (dataro_compos / "Batteries" / "DataRO_Custom_50A.BTR").write_text(btr_ro, encoding="utf-8")
        ro_comp = ComponentStore(self.ws, builtin=dataro_compos)
        ro_store = VariantStore(self.ws, ro_comp)
        prepare_design_project(self.cli, ro_store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "RoBtr.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        blk_ro = create_grid_storage_system(
            ro_store, project="RoBtr.PRJ", source_variant="VC0", new_variant="VC1",
            battery={"file_name": "DataRO_Custom_50A.BTR", "library": "builtin", "series_count": 10, "parallel_count": 1,
                     "monthly_temperature_c": [20.0] * 12, "cycle_sow": 0.8, "static_sow": 0.8},
            storage={"strategy": "peak_shaving", "grid_limit_kw": 80.0, "soc_min": 0.2, "soc_max": 0.9,
                     "initial_soc": 0.5, "reserve_soc": 0.2, "max_charge_ac_kw": 40.0, "max_discharge_ac_kw": 30.0,
                     "charger_max_efficiency_pct": 96.0, "charger_euro_efficiency_pct": 95.0,
                     "battery_inverter_max_efficiency_pct": 96.0, "battery_inverter_euro_efficiency_pct": 95.0},
            dry_run=True,
        )
        self.assertEqual(blk_ro["status"], "blocked")
        self.assertIn("exceeds battery current limitation", str(blk_ro["issues"]))

        # P2-5: UnlimTracking variant accepted by create_dc_cabling_variant
        prepare_design_project(self.cli, self.store, dry_run=False, spec={
            "scope": "ground_tracker", "new_project": "TrkDC.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
            "ground_layout": {"model_mode": "unlimited", "pitch_m": 6.0},
        })
        dc_trk = create_dc_cabling_variant(
            self.store, project="TrkDC.PRJ", source_variant="VC0", new_variant="VC1",
            dc={"mode": "percent", "value": 1.1}, dry_run=True,
        )
        self.assertEqual(dc_trk["status"], "ready", dc_trk["issues"])

        # P2-8: Relaxed lexer rejects '2' from '2 x 100 kW' and '千瓦' inside '10 千瓦时'
        from pvsyst_auto.workflows.sourced_design import bind_source_values
        bad_kw = bind_source_values(
            manufacturer_model="INV-1",
            sources={"S1": {"kind": "manufacturer", "title": "Spec", "locator": "p1", "model": "INV-1", "text": "INV-1 config 2 x 100 kW and energy 10 千瓦时"}},
            declarations=[
                {"field": "target_dc_kw", "value": 2, "unit": "kW", "source_id": "S1", "excerpt": "2 x 100 kW", "source_value_text": "2", "source_unit_text": "kW"},
            ],
            strict_lexer=False,
        )
        self.assertEqual(bad_kw["status"], "blocked")
        bad_cn = bind_source_values(
            manufacturer_model="INV-1",
            sources={"S1": {"kind": "manufacturer", "title": "Spec", "locator": "p1", "model": "INV-1", "text": "INV-1 energy 10 千瓦时"}},
            declarations=[
                {"field": "target_dc_kw", "value": 10, "unit": "kW", "source_id": "S1", "excerpt": "10 千瓦时", "source_value_text": "10", "source_unit_text": "千瓦"},
            ],
            strict_lexer=False,
        )
        self.assertEqual(bad_cn["status"], "blocked")

    def test_external_audit_5_fixes_and_codex_holistic_3_fixes(self):
        from datetime import datetime, timedelta
        import os
        from unittest.mock import patch
        from pvsyst_auto.engineering._economics_helpers import compute_irr_roots
        from pvsyst_auto.engineering.economics import _compute_irr
        from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate
        from pvsyst_auto.weather.horizon import _resolve_workspace_horizon_cache, _safe_cache_read, _safe_cache_write

        t0 = datetime(2024, 1, 1, 0, 0)

        # 1. P1-1: 24-hour CSV (240 kWh) settles interval energy/bill, does NOT return status="ok" or project 25y NPV/IRR/ranking
        csv_24h = self.ws / "Results" / "day_24h.csv"
        rows_24h = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), 10.0] for h in range(24)]
        write_sfi_csv(csv_24h, [("E_Grid", "kWh")], rows_24h)
        ev_24h = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "OneDay", "csv_name": "day_24h.csv", "installed_dc_kw": 10.0, "capex_total": 30000.0}],
            financial={"currency": "CNY", "project_life_years": 25, "first_year_degradation_pct": 0.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
        )
        self.assertEqual(ev_24h["status"], "partial_period_settlement")
        self.assertEqual(ev_24h["evaluation_scope"], "interval_settlement_only")
        self.assertIsNone(ev_24h["best_scenario"])
        self.assertIsNone(ev_24h["ranking"][0]["rank"])
        sc_24h = ev_24h["scenarios"][0]
        self.assertEqual(sc_24h["evaluation_scope"], "interval_settlement_only")
        self.assertAlmostEqual(sc_24h["year1_energy_kwh"], 240.0, places=2)
        self.assertAlmostEqual(sc_24h["financials"]["year1_gross_benefit"], 96.0, places=2)
        self.assertIsNone(sc_24h["specific_yield_kwh_per_kwp"])
        self.assertIsNone(sc_24h["financials"]["npv"])
        self.assertIsNone(sc_24h["financials"]["irr_pct"])
        self.assertIsNone(sc_24h["financials"]["lcoe"])
        self.assertTrue(sc_24h["financials"]["annual_projection_withheld"])
        self.assertFalse(sc_24h["settlement"]["is_full_year"])
        self.assertEqual(sc_24h["settlement"]["coverage_hours"], 24.0)
        self.assertTrue(any("8736h" in w for w in sc_24h["warnings"]))

        # 2. P1-2: 8,760-row CSV with "n/a" in E_Grid is rejected; blank "" cell marks data_complete=False and withholds annual projection
        csv_na = self.ws / "Results" / "year_na.csv"
        rows_na = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), ("n/a" if h == 100 else 10.0)] for h in range(8760)]
        write_sfi_csv(csv_na, [("E_Grid", "kWh")], rows_na)
        with self.assertRaisesRegex(ValueError, "Non-numeric value"):
            evaluate_economics(
                workspace=self.ws,
                scenarios=[{"label": "CorruptNA", "csv_name": "year_na.csv", "capex_total": 100000.0}],
                financial={"currency": "CNY", "project_life_years": 25},
                tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
            )

        csv_blank = self.ws / "Results" / "year_blank.csv"
        rows_blank = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), ("" if h == 100 else 10.0)] for h in range(8760)]
        write_sfi_csv(csv_blank, [("E_Grid", "kWh")], rows_blank)
        ev_bl = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "BlankOne", "csv_name": "year_blank.csv", "capex_total": 100000.0}],
            financial={"currency": "CNY", "project_life_years": 25},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
        )
        self.assertEqual(ev_bl["status"], "incomplete_data")
        self.assertIsNone(ev_bl["best_scenario"])
        sc_bl = ev_bl["scenarios"][0]
        self.assertEqual(sc_bl["evaluation_scope"], "incomplete_data_settlement_only")
        self.assertFalse(sc_bl["settlement"]["data_complete"])
        self.assertEqual(sc_bl["settlement"]["missing_data_cells"], {"E_Grid": 1})
        self.assertIsNone(sc_bl["financials"]["npv"])
        self.assertIsNone(sc_bl["financials"]["irr_pct"])
        self.assertTrue(any("missing or non-finite" in w for w in sc_bl["warnings"]))

        # 3. P1-3: verification_gate requires positive evidence for engineering_grade
        full_diag = {"status": "ok", "max_severity": "none", "finding_count": 0, "needs_review": False, "rows": 8760, "step_minutes": 60.0, "evaluated_rule_count": 6, "findings": []}
        good_prov = {"components": [{"role": "PAN", "name": "Longi_590", "trust_tier": "datasheet_verified"}], "weather_source": "measured_8760"}
        self.assertEqual(evaluate_verification_gate(full_diag, provenance=good_prov)["confidence_tier"], "preliminary_with_assumptions")
        # 1 evaluated rule only -> demoted
        self.assertEqual(evaluate_verification_gate({**full_diag, "evaluated_rule_count": 1}, provenance=good_prov)["confidence_tier"], "preliminary_with_assumptions")
        # component with only name, no trust_tier -> demoted
        self.assertEqual(evaluate_verification_gate(full_diag, provenance={"components": [{"role": "PAN", "name": "Longi_590"}], "weather_source": "measured_8760"})["confidence_tier"], "preliminary_with_assumptions")
        # missing weather_source -> demoted
        self.assertEqual(evaluate_verification_gate(full_diag, provenance={"components": [{"role": "PAN", "name": "Longi_590", "trust_tier": "datasheet_verified"}]})["confidence_tier"], "preliminary_with_assumptions")
        # missing rows/step_minutes -> demoted
        self.assertEqual(evaluate_verification_gate({"status": "ok", "max_severity": "none", "finding_count": 0, "needs_review": False, "evaluated_rule_count": 6, "findings": []}, provenance=good_prov)["confidence_tier"], "preliminary_with_assumptions")

        # 4. P1-4: README/README.zh-CN uvx command & pyproject.toml script entries
        repo_root = Path(__file__).resolve().parents[3]
        pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('pvsyst-mcp = "pvsyst_auto.api.context:main"', pyproj)
        self.assertIn('pvsyst-cli-mcp = "pvsyst_auto.api.context:main"', pyproj)
        for rd_name in ("README.md", "README.zh-CN.md"):
            rd_text = (repo_root / rd_name).read_text(encoding="utf-8")
            self.assertIn("uvx --from pvsyst-cli-mcp pvsyst-mcp", rd_text)
            self.assertIn('["--from", "pvsyst-cli-mcp", "pvsyst-mcp"]', rd_text)
            self.assertNotIn("uvx pvsyst-cli-mcp", rd_text)

        # 5. P2-5: Multi-root IRR detection ([-100, 230, -132] -> 10% & 20%) withholds single irr_pct and prevents IRR ranking
        roots = compute_irr_roots([-100.0, 230.0, -132.0])
        self.assertEqual(len(roots), 2)
        self.assertAlmostEqual(roots[0], 0.10, places=5)
        self.assertAlmostEqual(roots[1], 0.20, places=5)
        self.assertIsNone(_compute_irr([-100.0, 230.0, -132.0]))
        ev_mr = evaluate_economics(
            scenarios=[{
                "label": "MultiRoot", "annual_yield_kwh": 230.0, "capex_total": 100.0, "annual_opex": 0.0,
                "replacement_events": [{"year": 2, "cost": 362.0, "label": "decommission"}],
            }],
            financial={"currency": "USD", "project_life_years": 2, "discount_rate_pct": 15.0,
                       "first_year_degradation_pct": 0.0, "annual_degradation_pct": 0.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 1.0},
            rank_by="irr",
        )
        sc_mr = ev_mr["scenarios"][0]
        self.assertTrue(sc_mr["financials"]["irr_multiple_roots"])
        self.assertEqual([round(r, 1) for r in sc_mr["financials"]["irr_roots_pct"]], [10.0, 20.0])
        self.assertIsNone(sc_mr["financials"]["irr_pct"])
        self.assertIsNone(ev_mr["best_scenario"])
        self.assertTrue(any("Multiple project IRR roots" in w for w in sc_mr["warnings"]))

        # 6. Codex P1-A: Same-named workspace BTR overrides DataRO builtin BTR during create_grid_storage_system validation
        dataro_c = self.ws.parent / "DataRO_Collision"
        (dataro_c / "Batteries").mkdir(parents=True, exist_ok=True)
        btr_big, _ = synthesize_btr_from_datasheet(
            manufacturer="BigBuilt", model="B200", chemistry="LFP",
            nominal_voltage_v=51.2, n_cells_s=16, energy_kwh=20.0, max_charge_current_a=390.0, max_discharge_current_a=390.0,
        )
        btr_small, _ = synthesize_btr_from_datasheet(
            manufacturer="SmallWs", model="S40", chemistry="LFP",
            nominal_voltage_v=51.2, n_cells_s=16, energy_kwh=4.096, max_charge_current_a=40.0, max_discharge_current_a=40.0,
        )
        (dataro_c / "Batteries" / "CollideBat.BTR").write_text(btr_big, encoding="utf-8")
        (self.ws / "ComposPV" / "Batteries" / "CollideBat.BTR").write_text(btr_small, encoding="utf-8")
        col_store = VariantStore(self.ws, ComponentStore(self.ws, builtin=dataro_c))
        prepare_design_project(self.cli, col_store, dry_run=False, spec={
            "scope": "ground_sheds", "new_project": "ColBat.PRJ", "year": 1990, "target_dc_kw": 120.0,
            "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "TS590.PAN"}, "inverter": {"file_name": "TI100.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
        })
        blk_col = create_grid_storage_system(
            col_store, project="ColBat.PRJ", source_variant="VC0", new_variant="VC1",
            battery={"file_name": "CollideBat.BTR", "library": "builtin", "series_count": 10, "parallel_count": 1,
                     "monthly_temperature_c": [20.0] * 12, "cycle_sow": 0.8, "static_sow": 0.8},
            storage={"strategy": "peak_shaving", "grid_limit_kw": 80.0, "soc_min": 0.2, "soc_max": 0.9,
                     "initial_soc": 0.5, "reserve_soc": 0.2, "max_charge_ac_kw": 70.0, "max_discharge_ac_kw": 15.0,
                     "charger_max_efficiency_pct": 96.0, "charger_euro_efficiency_pct": 95.0,
                     "battery_inverter_max_efficiency_pct": 96.0, "battery_inverter_euro_efficiency_pct": 95.0},
            dry_run=True,
        )
        self.assertEqual(blk_col["status"], "blocked")
        self.assertIn("exceeds battery current limitation", str(blk_col["issues"]))

        # 7. Codex P1-B: Horizon cache rejects junction/reparse-point UserData ancestor
        ud_dir = self.ws / "UserData"
        ud_dir.mkdir(exist_ok=True)
        with patch.dict(os.environ, {"PVSYST_STATE_DIR": ""}, clear=False), \
             patch("pvsyst_auto.project.paths.is_reparse_point", side_effect=lambda p: Path(p) == ud_dir):
            self.assertIsNone(_resolve_workspace_horizon_cache(self.ws))
            cand = ud_dir / ".horizon_cache"
            _safe_cache_write(cand, cand / "pvgis_v53_0.0000_0.0000.json", {"mode": "profile"}, boundary=self.ws)
            self.assertFalse((cand / "pvgis_v53_0.0000_0.0000.json").exists())
            self.assertIsNone(_safe_cache_read(cand, cand / "pvgis_v53_0.0000_0.0000.json", 65536, boundary=self.ws))

        # 8. Codex P2-C: Self-consumption CSV with E_Grid + EFrGrid deducts grid imports in net_grid_energy_kwh
        csv_sc = self.ws / "Results" / "self_cons_net.csv"
        rows_sc = [
            ["01/06/24 12:00", 1745.30, 0.0, 500.0],
            ["01/06/24 13:00", 0.0, 25521.26, 25521.26],
        ]
        write_sfi_csv(csv_sc, [("E_Grid", "kWh"), ("EFrGrid", "kWh"), ("E_User", "kWh")], rows_sc)
        ev_sc = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "SelfCons", "csv_name": "self_cons_net.csv", "capex_total": 50000.0}],
            financial={"currency": "USD", "project_life_years": 25},
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.2, "feed_in_tariff": 0.05},
        )
        self.assertAlmostEqual(ev_sc["scenarios"][0]["net_grid_energy_kwh"], -23775.96, places=2)
        self.assertAlmostEqual(ev_sc["scenarios"][0]["gross_export_kwh"], 1745.30, places=2)

    def test_btr_validation_pan_gamma_ar_iam_defaulted_fields_schema_and_web_guidance(self):
        from pvsyst_auto.api.context import ACTIVE_TOOL_NAMES, build_server_instructions, mcp
        from pvsyst_auto.components.builder import build_sourced_component
        from pvsyst_auto.components.single_diode import synthesize_pan_from_datasheet
        import asyncio, re

        # 1. BTR validator catches PVsyst 8.1.7 CLI-breaking constraints before simulation
        btr_ok, _ = synthesize_btr_from_datasheet(
            manufacturer="CATL", model="LFP280-240S", chemistry="LFP",
            nominal_voltage_v=768.0, n_cells_s=240, capacity_ah=280.0,
        )
        ok_rep = self.components._inspect("BTR", btr_ok.encode("utf-8"))
        self.assertEqual(ok_rep["structural_errors"], [])
        self.assertEqual(ok_rep["known_value_errors"], [])

        bad_240s = re.sub(r"NCellSerie=\d+", "NCellSerie=240", btr_ok)
        bad_rep = self.components._inspect("BTR", bad_240s.encode("utf-8"))
        self.assertTrue(any("NCellSerie must be <= 48" in e for e in bad_rep["known_value_errors"]))

        bad_v = btr_ok.replace("VNomCell=3.200", "VNomCell=3.800")
        bad_v_rep = self.components._inspect("BTR", bad_v.encode("utf-8"))
        self.assertTrue(any("VMinDischarge < VNomCell < VMax_Charge" in e for e in bad_v_rep["known_value_errors"]))

        bad_i = btr_ok.replace("IMaxCharge=140.00", "IMaxCharge=0.00")
        bad_i_rep = self.components._inspect("BTR", bad_i.encode("utf-8"))
        self.assertTrue(any("IMaxCharge must be greater than zero" in e for e in bad_i_rep["known_value_errors"]))

        # 2. PAN single-diode technology Gamma anchor (TOPCon / HJT / PERC) + AR-coated IAM presets
        pan_tc, meta_tc = synthesize_pan_from_datasheet(
            manufacturer="Jinko", model="JKM590N-72HL4-BDV Tiger Neo",
            pnom_w=590.0, isc_a=14.35, voc_v=51.80, imp_a=13.47, vmp_v=43.80,
            width_m=1.134, height_m=2.278, n_cells_s=72, n_cells_p=2,
            mu_pmp_pct_per_c=-0.29, bifaciality_factor=0.80,
        )
        self.assertEqual(meta_tc["cell_technology"], "topcon")
        self.assertGreaterEqual(meta_tc["single_diode"]["Gamma"], 0.98)
        self.assertLessEqual(meta_tc["single_diode"]["Gamma"], 1.05)
        self.assertEqual(meta_tc["iam_preset"], "fresnel_ar")
        self.assertEqual(meta_tc["iam_mode"], "FresnelAR")
        self.assertIn("PVObject_IAM=pvIAM", pan_tc)
        self.assertIn("IAMMode=FresnelAR", pan_tc)
        self.assertEqual(self.components._inspect("PAN", pan_tc.encode("utf-8"))["structural_errors"], [])
        self.assertEqual(self.components._inspect("PAN", pan_tc.encode("utf-8"))["known_value_errors"], [])

        pan_hjt, meta_hjt = synthesize_pan_from_datasheet(
            manufacturer="Huasun", model="Himalaya G12-132 HJT 700W",
            pnom_w=700.0, isc_a=17.92, voc_v=49.55, imp_a=16.95, vmp_v=41.30,
            width_m=1.303, height_m=2.384, n_cells_s=66, n_cells_p=2,
            mu_pmp_pct_per_c=-0.24, bifaciality_factor=0.90,
        )
        self.assertEqual(meta_hjt["cell_technology"], "hjt")
        self.assertGreaterEqual(meta_hjt["single_diode"]["Gamma"], 0.95)
        self.assertLessEqual(meta_hjt["single_diode"]["Gamma"], 1.02)

        pan_ash, meta_ash = synthesize_pan_from_datasheet(
            manufacturer="Longi", model="LR5-72HBD-550M",
            pnom_w=550.0, isc_a=13.98, voc_v=49.80, imp_a=13.12, vmp_v=41.95,
            width_m=1.134, height_m=2.278, n_cells_s=72, n_cells_p=2,
            cell_technology="perc", iam_preset="ashrae_ar",
        )
        self.assertEqual(meta_ash["cell_technology"], "perc")
        self.assertEqual(meta_ash["iam_mode"], "Ashrae")
        self.assertIn("B0_IAM=0.040", pan_ash)

        pan_no_iam, meta_no_iam = synthesize_pan_from_datasheet(
            manufacturer="Longi", model="LR5-72HBD-550M",
            pnom_w=550.0, isc_a=13.98, voc_v=49.80, imp_a=13.12, vmp_v=41.95,
            width_m=1.134, height_m=2.278, n_cells_s=72, n_cells_p=2,
            iam_preset="none",
        )
        self.assertIsNone(meta_no_iam["iam_mode"])
        self.assertNotIn("PVObject_IAM", pan_no_iam)

        # 3. Zero-template OND explicitly discloses defaulted_fields (mechanical + electrical) and web lookup queries
        ond_src = {"S1": {"kind": "manufacturer", "title": "SG110CX Spec", "locator": "p1", "model": "Sungrow SG110CX",
                          "text": "Sungrow SG110CX: PNomConv 110 kW, VMppMin 200 V, VMPPMax 1000 V, VAbsMax 1100 V"}}
        ond_decls = [
            {"field": "PNomConv", "value": 110, "unit": "kW", "source_id": "S1", "excerpt": "PNomConv 110 kW", "source_value_text": "110", "source_unit_text": "kW"},
            {"field": "VMppMin", "value": 200, "unit": "V", "source_id": "S1", "excerpt": "VMppMin 200 V", "source_value_text": "200", "source_unit_text": "V"},
            {"field": "VMPPMax", "value": 1000, "unit": "V", "source_id": "S1", "excerpt": "VMPPMax 1000 V", "source_value_text": "1000", "source_unit_text": "V"},
            {"field": "VAbsMax", "value": 1100, "unit": "V", "source_id": "S1", "excerpt": "VAbsMax 1100 V", "source_value_text": "1100", "source_unit_text": "V"},
        ]
        ond_prev = build_sourced_component(
            self.components, component_type="OND", new_name="SG110CX_Def.OND",
            manufacturer="Sungrow", model="SG110CX", sources=ond_src, declarations=ond_decls, dry_run=True,
        )
        self.assertEqual(ond_prev["status"], "needs_review")
        df = ond_prev["defaulted_fields"]
        for expected_def in ("Width", "Height", "Depth", "Weight", "EfficMax", "EfficEuro", "Night_Loss", "PSeuil"):
            self.assertIn(expected_def, df)
        self.assertEqual(df["Width"]["value"], 0.70)
        self.assertEqual(df["Width"]["impact"], "mechanical")
        self.assertEqual(df["EfficMax"]["impact"], "electrical")
        self.assertTrue(any(w.get("field") == "defaulted_fields" for w in ond_prev["warnings"]))
        self.assertTrue(ond_prev["recommended_web_queries"])
        self.assertIn("SG110CX", ond_prev["recommended_web_queries"][0]["query"])

        # 4. MCP tool schemas declare strict component_type enums (PAN/OND/BTR/GEN/REV)
        tools = asyncio.run(mcp.list_tools())
        by_name = {t.name: t for t in tools}
        for tname in ("pvsyst_validate_component", "pvsyst_get_component", "pvsyst_list_components"):
            if tname in by_name:
                prop = by_name[tname].input_schema["properties"]["component_type"]
                self.assertEqual(prop.get("enum"), ["PAN", "OND", "BTR", "GEN", "REV"], tname)
        if "pvsyst_build_sourced_component" in by_name:
            props = by_name["pvsyst_build_sourced_component"].input_schema["properties"]
            self.assertIn("topcon", props["cell_technology"]["enum"])
            self.assertIn("fresnel_ar", props["iam_preset"]["enum"])

        # 5. Codex R4 P2 regressions: missing E_Solar cell marks data_complete=False; Excel withholds partial-period rows & multi-root IRR
        from datetime import datetime, timedelta
        t0 = datetime(2024, 1, 1, 0, 0)
        csv_es = self.ws / "Results" / "esolar_blank.csv"
        rows_es = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), 10.0, 20.0, ("" if h == 50 else 10.0)] for h in range(8760)]
        write_sfi_csv(csv_es, [("E_Grid", "kWh"), ("E_User", "kWh"), ("E_Solar", "kWh")], rows_es)
        ev_es = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "BlankESolar", "csv_name": "esolar_blank.csv", "capex_total": 100000.0}],
            financial={"currency": "CNY", "project_life_years": 25},
            tariff={"mode": "self_consumption_flat", "import_tariff": 0.8, "feed_in_tariff": 0.3},
        )
        self.assertEqual(ev_es["status"], "incomplete_data")
        self.assertFalse(ev_es["scenarios"][0]["settlement"]["data_complete"])
        self.assertEqual(ev_es["scenarios"][0]["settlement"]["missing_data_cells"].get("E_Solar"), 1)
        self.assertIsNone(ev_es["scenarios"][0]["financials"]["npv"])

        # Partial-period Excel report withholds CashFlow_25Y rows & Lifetime Generation KPI
        csv_short = self.ws / "Results" / "short_excel.csv"
        rows_sh = [[(t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M"), 500.0, 10.0, 10.0, 0.82] for h in range(24)]
        write_sfi_csv(csv_short, [("GlobInc", "W/m2"), ("EArray", "kWh"), ("E_Grid", "kWh"), ("PR", "ratio")], rows_sh)
        rep_sh = generate_report(
            workspace=self.ws, store=self.store, title="Short Excel", output_name="short_ex.html",
            excel_output_name="short_ex.xlsx",
            scenarios=[{"label": "Short", "csv_name": "short_excel.csv", "installed_dc_kw": 10.0, "capex_total": 30000.0}],
            financial={"currency": "CNY", "project_life_years": 25},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
            language="en", plotlyjs="cdn", overwrite=True,
        )
        import openpyxl
        wb_sh = openpyxl.load_workbook(rep_sh["excel_report_path"], data_only=False)
        ws_cf_sh = wb_sh["Cashflow"]
        self.assertIn("WITHHELD", str(ws_cf_sh["B6"].value))
        self.assertIn("withheld", str(ws_cf_sh["A13"].value).lower())
        self.assertIsNone(ws_cf_sh["C14"].value)

        # 5. Proactive web datasheet lookup instructions in MCP server instructions
        instr = build_server_instructions(ACTIVE_TOOL_NAMES)
        self.assertIn("Proactive datasheet", instr)
        self.assertIn("recommended_web_queries", instr)

    def test_v047_real_project_p0_p1_p2_and_r1_regressions(self) -> None:
        from pvsyst_auto.engineering._workspace_catalog import load_workspace_pan_record, parse_ond_entry
        from pvsyst_auto.scene.pvc_clustering import (
            apportion_pvc_orientations,
            build_pvc_explicit_subarray_blocks,
            cluster_fixed_pvc_orientations,
        )
        from pvsyst_auto.scene.terrain import dedup_indexed_terrain_mesh
        from pvsyst_auto.workflows.design_helpers import compact_design_response

        # 1. P1-2: .pvc clustering is 100% invariant to XML table order & error lists every cluster
        base_tables = [
            {"tilt_deg": 12.0, "azimuth_deg": a, "module_count": 14, "long_shed_m": 15.0, "larg_shed_m": 2.3, "origin_m": [float(i * 10), 0.0, 0.0]}
            for i, a in enumerate((-45.0, -44.2, -45.5, 45.0, 46.0, 135.0, 134.5, -135.0, -134.0))
        ]
        _, cl_fwd = cluster_fixed_pvc_orientations(base_tables, 3.0)
        _, cl_rev = cluster_fixed_pvc_orientations(list(reversed(base_tables)), 3.0)
        self.assertEqual([(c["tilt_deg"], c["azimuth_deg"], c["table_count"]) for c in cl_fwd],
                         [(c["tilt_deg"], c["azimuth_deg"], c["table_count"]) for c in cl_rev])
        with self.assertRaises(ValueError) as ctx:
            apportion_pvc_orientations(cl_fwd, n_mod_serie=14, n_string_ch=3, n_inverter=1, n_inv_mppt=2, independent_mppt=True, module_area_m2=2.5)
        self.assertIn("max_modules=", str(ctx.exception))
        self.assertIn("#1(", str(ctx.exception))

        # 2. P0-1: .pvc explicit subarrays allow unequal string lengths across clustered orientations & check area
        orients, subs, allocs, sums = build_pvc_explicit_subarray_blocks(
            cl_fwd,
            [
                {"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 14, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": 0},
                {"subarray_id": 2, "orientation_id": 2, "n_mod_serie": 7, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": 0},
            ],
            field_type="RegularSheds", pan_name="TS590.PAN", ond_name="TI100.OND", independent_mppt=True,
            pnom_ac_in_mppt=10.0, lid_loss=1.5, pmism_mpp=None, module_quality_loss=None,
            dc_wiring_loss_pct=1.0, dc_wiring_resistance_mohm=0.0, module_area_m2=2.5,
        )
        self.assertEqual(len(orients), len(cl_fwd))
        self.assertEqual([s["n_mod_serie"] for s in subs], [14, 7])
        with self.assertRaisesRegex(ValueError, "exceeding its 3D collector area"):
            build_pvc_explicit_subarray_blocks(
                cl_fwd,
                [{"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 10, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": -1}],
                field_type="RegularSheds", pan_name="TS590.PAN", ond_name="TI100.OND", independent_mppt=True,
                pnom_ac_in_mppt=10.0, lid_loss=1.5, pmism_mpp=None, module_quality_loss=None,
                dc_wiring_loss_pct=1.0, dc_wiring_resistance_mohm=0.0, module_area_m2=2.5,
            )

        # 3. P1-3: Concave L-shaped .pvc terrain preserves original triangles without convex-hull bridge spike
        l_pts = [(0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (10.0, 10.0, 0.0), (20.0, 10.0, 0.0), (20.0, 20.0, 0.0), (0.0, 20.0, 0.0)]
        l_tris = [(0, 1, 2), (0, 2, 5), (2, 3, 4), (2, 4, 5)]
        deduped = dedup_indexed_terrain_mesh(l_pts, l_tris)
        self.assertIsNotNone(deduped)
        assert deduped is not None
        self.assertEqual(len(deduped[1]), 4)  # No extra concave-notch bridge triangle (1, 3, 2)!

        # 4. P1-1 + P2: BTR 160V BatteryModule guardrail + GUI hot-cache reminder note
        nmc_txt, nmc_meta = synthesize_btr_from_datasheet(
            manufacturer="CellCo", model="NMC48", chemistry="NMC", n_cells_s=48, capacity_ah=100.0,
        )
        self.assertLessEqual(nmc_meta["n_cells_per_block"] * 3.7, 160.0 + 1e-6)
        self.assertIn("module_series_hint", nmc_meta)
        bad_hv = nmc_txt.replace(f"NCellSerie={nmc_meta['n_cells_per_block']}", "NCellSerie=48")
        hv_rep = self.components._inspect("BTR", bad_hv.encode("utf-8"))
        self.assertTrue(any("exceeds PVsyst 8.1 CLI BatteryModule limit" in e for e in hv_rep["known_value_errors"]))
        created = self.components.create("BTR", "GuiNoteTest.BTR", nmc_txt)
        self.assertTrue(any("restart PVsyst GUI" in n for n in created.get("notes", [])))

        # 5. P2: compact_design_response drops duplicate preview.horizon and prioritizes status/issues/metrics
        comp = compact_design_response({
            "preview": {"horizon": {"points": [[0, 1]] * 49}, "project_preparation": {"status": "ok", "horizon": {"points": [[0, 1]] * 49}}},
            "horizon": {"points": [[0, 1]] * 49},
            "metrics": {"e_grid": 100.0},
            "issues": [],
            "status": "completed",
        })
        self.assertNotIn("horizon", comp["preview"])
        self.assertNotIn("horizon", comp["preview"]["project_preparation"])
        self.assertEqual(list(comp.keys())[:3], ["status", "issues", "metrics"])

        # 6. Codex R1: Unit-aware PAN muVocSpec (V/degC) + OND MonoTri phases
        import re as _re
        pan_v = _re.sub(r"muVocSpec=[^\r\n]+", "muVocSpec=-0.135", (self.ws / "ComposPV" / "PVmodules" / "TS590.PAN").read_text(encoding="utf-8"))
        (self.ws / "ComposPV" / "PVmodules" / "TS590_V.PAN").write_text(pan_v, encoding="utf-8")
        pan_rec = load_workspace_pan_record(self.components, "TS590_V.PAN")
        self.assertAlmostEqual(pan_rec["entry"]["specs"]["mu_voc_mv_per_c"], -135.0, places=1)
        ond_208 = (self.ws / "ComposPV" / "Inverters" / "TI100.OND").read_text(encoding="utf-8").replace("VOutConv=400.0", "VOutConv=208.0")
        (self.ws / "ComposPV" / "Inverters" / "TI100_208.OND").write_text(ond_208, encoding="utf-8")
        parsed_ond = parse_ond_entry(self.components, "TI100_208.OND")
        self.assertIsNotNone(parsed_ond)
        assert parsed_ond is not None
        self.assertEqual(parsed_ond[0]["specs"]["phases"], 3)


if __name__ == "__main__":
    unittest.main()

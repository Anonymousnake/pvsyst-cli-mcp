"""Offline regression tests for v0.56.0 field-test fixes."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api.context import resolve_tool_groups
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.aggregate import aggregate_shard_csvs
from pvsyst_auto.modeling.scene import SceneTable, UnifiedScene
from pvsyst_auto.modeling.wiring import check_native_wiring_compatibility
from pvsyst_auto.native._cli_diagnostics import build_launch_failure_record, inspect_workspace_markers
from pvsyst_auto.native.cli import VAR_GROUPS
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design import simulate_design
from pvsyst_auto.workflows.design_selector import compare_design_options
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _seed_workspace(test: unittest.TestCase, *, sungrow=False) -> tuple[Path, VariantStore, FakeCliBase]:
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    ws = init_workspace(Path(folder.name) / "PVsyst8.1_Data")
    if sungrow:
        panel = ("JASolar", "JAM72D40-595", "Ejea_595W.PAN")
        inverter = ("Sungrow", "SG350HX-20", "SG350HX.OND", 352.0, 30)
    else:
        panel = ("LabPV", "Mono595Bifi", "LabPV_595W.PAN")
        inverter = ("LabInv", "Inv320K", "LabInv_320kW.OND", 350.0, 12)
    manufacturer, model, pan_name = panel
    pan = synthesize_pan_from_datasheet(
        manufacturer=manufacturer, model=model, pnom_w=595.0,
        isc_a=14.42, voc_v=52.2, imp_a=13.65, vmp_v=43.59,
        width_m=1.134, height_m=2.333, bifaciality_factor=0.80,
    )[0]
    manufacturer, model, ond_name, maximum, inputs = inverter
    ond = synthesize_ond_from_datasheet(
        manufacturer=manufacturer, model=model, pnom_ac_kw=320.0, pmax_ac_kw=maximum,
        vmpp_min_v=500.0, vmpp_max_v=1500.0, vabs_max_v=1500.0,
        nb_mppt=6, nb_inputs=inputs, idc_max_a=450.0, effic_max_pct=99.0, effic_euro_pct=98.8,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / pan_name, pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / ond_name, ond)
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
    return ws, store, cli


class _ForbiddenCli:
    """Raises immediately if any CLI method or attribute is accessed during zero-CLI gating."""

    def __init__(self, workspace: Path):
        self.workspace = workspace

    def __getattr__(self, name: str):
        raise AssertionError(f"Zero-CLI intent_gate must not invoke CLI attribute/method {name!r}")


class V056FieldFixesUnitTests(unittest.TestCase):
    def test_zero_cli_intent_gate_never_touches_cli(self):
        ws, store, _ = _seed_workspace(self)
        spec = {
            "project_prefix": "ZeroCliGate",
            "year": 2024,
            "site": {"site_area_m2": 30000.0, "latitude_deg": 42.12},
            "module": {"file_name": "LabPV_595W.PAN"},
            "inverter": {"file_name": "LabInv_320kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ejea.SIT", "met_name": "Ejea.MET"},
            "architectures": ["ground_sheds", "ground_tracker"],
            "include_density_variants": False,
            "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.08},
            "rank_by": "annual_yield_kwh",
            "intent_assumptions": [
                {"field": "site_area_m2", "low": 20000.0, "base": 30000.0, "high": 45000.0, "unit": "m2", "confirmed": False},
                {"field": "grid_ac_limit_kw", "low": 1000.0, "base": 1500.0, "high": 2500.0, "unit": "kW", "confirmed": False},
            ],
        }
        res = compare_design_options(_ForbiddenCli(ws), store, spec=spec, dry_run=False, confirm=True)
        self.assertEqual(res["status"], "blocked", res)
        self.assertEqual(res["stage"], "intent_gate")
        self.assertFalse(res["intent_status"]["ready_for_formal_simulation"])
        # Constraint sweep must actually re-size site_area_m2 so ranged_options has low < high!
        by_field = {q["field"]: q for q in res["decision_flipping_questions"]}
        self.assertTrue(by_field["site_area_m2"]["capacity_changed"])
        for opt in res["ranged_options"]:
            self.assertLess(opt["low_value"], opt["high_value"], opt)

    def test_ground_tracker_emits_design_digest_and_supports_semantic_pitch_and_azimuth_edit(self):
        _, store, cli = _seed_workspace(self)
        base_spec = {
            "scope": "ground_tracker",
            "new_project": "EjeaTrkBase.PRJ",
            "year": 2024,
            "target_dc_kw": 742.56,
            "sizing_mode": "strict",
            "subarrays": [
                {"orientation_id": 1, "n_mod_serie": 26, "n_string_ch": 48, "n_inverter": 2, "n_inv_mppt": 12},
            ],
            "module": {"file_name": "LabPV_595W.PAN"},
            "inverter": {"file_name": "LabInv_320kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ejea.SIT", "met_name": "Ejea.MET"},
            "ground_layout": {
                "model_mode": "3d", "pitch_m": 6.0, "shed_count": 24, "module_rows": 1, "module_columns": 52,
                "module_orientation": "portrait", "axis_azimuth_deg": 0.0, "min_phi_deg": -55.0, "max_phi_deg": 55.0,
                "backtracking": True,
            },
            "bifacial": {"enabled": True, "ground_albedo": 0.19, "height_above_ground_m": 2.1},
        }
        base_dry = simulate_design(cli, store, spec=base_spec, dry_run=True)
        self.assertEqual(base_dry["status"], "ready", base_dry)
        digest = base_dry.get("design_digest")
        self.assertIsInstance(digest, str)
        self.assertEqual(len(digest), 64)

        patched_spec = {
            **base_spec,
            "new_project": "EjeaTrkWide.PRJ",
            "edit": {
                "expected_design_digest": digest,
                "ops": [
                    {"op": "set_row_pitch", "pitch_m": 7.5},
                    {"op": "set_azimuth", "azimuth_deg": 5.0},
                ],
            },
        }
        edit_dry = simulate_design(cli, store, spec=patched_spec, dry_run=True)
        self.assertEqual(edit_dry["status"], "ready", edit_dry)
        self.assertNotEqual(edit_dry["design_digest"], digest)
        diff = edit_dry["engineering_diff"]
        self.assertTrue(diff["changed"])
        self.assertAlmostEqual(diff["before"]["pitch_m"], 6.0, places=3)
        self.assertAlmostEqual(diff["after"]["pitch_m"], 7.5, places=3)
        self.assertGreater(diff["before"]["gcr"], diff["after"]["gcr"])

    def test_shade_aware_mppt_explicit_shading_outcome_and_warning_on_fallback(self):
        _, store, cli = _seed_workspace(self)
        spec = {
            "scope": "ground_tracker",
            "new_project": "TrkShadeOutcome.PRJ",
            "year": 2024,
            "target_dc_kw": 742.56,
            "sizing_mode": "strict",
            "subarrays": [
                {"orientation_id": 1, "n_mod_serie": 26, "n_string_ch": 48, "n_inverter": 2, "n_inv_mppt": 12},
            ],
            "shade_aware_mppt": True,
            "module": {"file_name": "LabPV_595W.PAN"},
            "inverter": {"file_name": "LabInv_320kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Ejea.SIT", "met_name": "Ejea.MET"},
            "ground_layout": {"model_mode": "3d", "pitch_m": 6.0, "shed_count": 24, "module_rows": 1, "module_columns": 52},
        }
        dry = simulate_design(cli, store, spec=spec, dry_run=True)
        self.assertEqual(dry["status"], "ready", dry)
        outcome = dry.get("shading_outcome")
        self.assertIsInstance(outcome, dict)
        self.assertEqual(outcome["requested_mode"], "shade_aware_mppt")
        self.assertEqual(outcome["applied_mode"], "linear_shading")
        self.assertFalse(outcome["native_module_layout"])
        self.assertTrue(outcome["fallback_reason"])
        self.assertTrue(any("shade_aware_mppt=true" in w for w in dry["warnings"]), dry["warnings"])

    def test_globhor_in_var_groups_and_sharded_csv_merge(self):
        from datetime import datetime, timedelta
        self.assertIn("viGlobHor", VAR_GROUPS["all_common"])
        self.assertIn("viGlobHor", VAR_GROUPS["shading"])
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "s1.csv"
            p2 = Path(td) / "s2.csv"
            hdr = "PVsyst;test\n\n\ndate;GlobHor;GlobInc;GlobEff;EArray;E_Grid;IL_Pmax;PR\n;kWh/m2;kWh/m2;kWh/m2;kWh;kWh;kWh;ratio\n"
            t0 = datetime(2023, 1, 1, 0, 0)
            rows1, rows2 = [], []
            for h in range(8760):
                ts = (t0 + timedelta(hours=h)).strftime("%d/%m/%y %H:%M")
                if (h % 24) == 12:
                    rows1.append(f"{ts};0.500000;0.600000;0.580000;55.0;50.0;1.0;0.833333")
                    rows2.append(f"{ts};0.500000;0.700000;0.680000;65.0;60.0;2.0;0.857143")
                else:
                    rows1.append(f"{ts};0.000000;0.000000;0.000000;0.0;0.0;0.0;0.000000")
                    rows2.append(f"{ts};0.000000;0.000000;0.000000;0.0;0.0;0.0;0.000000")
            p1.write_text(hdr + "\n".join(rows1) + "\n", encoding="utf-8")
            p2.write_text(hdr + "\n".join(rows2) + "\n", encoding="utf-8")
            merged = Path(td) / "merged.csv"
            res = aggregate_shard_csvs(
                [{"csv": p1, "dc_kw": 100.0}, {"csv": p2, "dc_kw": 100.0}],
                merged_csv_path=merged, year=2023,
            )
            self.assertAlmostEqual(res["capacity_weighted_globhor_kwh_m2"], 182.5, places=3)
            self.assertIn(";GlobHor;", merged.read_text(encoding="utf-8"))

    def test_launch_diagnostics_and_wiring_compatibility_and_env_alias(self):
        ws, _, _ = _seed_workspace(self)
        markers = inspect_workspace_markers(ws)
        self.assertTrue(markers["exists"])
        self.assertEqual(markers["missing_markers"], [])
        rec = build_launch_failure_record(
            executable=Path("C:/Program Files/PVsyst8.1.7/PVsystCLI.exe"),
            cwd=Path("C:/Program Files/PVsyst8.1.7"),
            argv=["PVsystCLI.exe", "run-simulation", f"-w:{ws}", "-p:Demo.PRJ", "-v:VC1"],
            workspace=ws, attempt=1, allow_window_creation=True, exit_code=1, elapsed_s=1.7,
            output="Checking license...\nLicense key: SECRET\nLoading workspace failed",
        )
        self.assertEqual(rec["attempt"], 1)
        self.assertNotIn("SECRET", rec["output_tail"])
        self.assertEqual(rec["workspace_markers"]["missing_markers"], [])

        scene = UnifiedScene(
            scene_id="s1", source_kind="house_mesh", latitude_deg=41.4, longitude_deg=33.7,
            altitude_m=100.0, anchor_azimuth_deg=0.0,
            tables=(
                SceneTable("t1", "Table_A", "s_roof", 1, 1, "fixed", 15.0, 180.0, 0.0, (0.0, 0.0, 0.0), 0.0, 1, 10, "landscape", 1.3, 1.96, 0.02, 0.02),
                SceneTable("t2", "Table_B", "s_roof", 1, 1, "fixed", 15.0, 180.0, 0.0, (5.0, 0.0, 0.0), 0.0, 1, 21, "landscape", 1.3, 1.96, 0.02, 0.02),
            ),
            surfaces=(), obstacles=(),
        )
        incompat = check_native_wiring_compatibility(scene, {1: (1, 2, 21)})
        self.assertEqual(len(incompat), 1)
        self.assertEqual(incompat[0]["table"], "Table_A")
        self.assertEqual(incompat[0]["module_count"], 10)

        with patch.dict(os.environ, {"PVSYST_MCP_TOOL_GROUPS": "all"}, clear=False):
            os.environ.pop("PVSYST_TOOL_GROUPS", None)
            self.assertEqual(
                resolve_tool_groups(os.environ.get("PVSYST_TOOL_GROUPS") or os.environ.get("PVSYST_MCP_TOOL_GROUPS")),
                resolve_tool_groups("all"),
            )


if __name__ == "__main__":
    unittest.main()

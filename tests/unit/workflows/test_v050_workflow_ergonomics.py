"""Unit tests for v0.50.0 ergonomics: .pvc sizing, BESS auto SxP, CLI diagnosis, progress/checkpoints, 3D picking."""
from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy._bess_auto_sp import resolve_bess_pack_counts
from pvsyst_auto.energy.system import create_grid_storage_system
from pvsyst_auto.engineering.pvc_sizing import suggest_pvc_sizing
from pvsyst_auto.native.builtin_btr import lookup_builtin_btr
from pvsyst_auto.native.cli import PVsystError
from pvsyst_auto.native.error_diagnosis import diagnose_pvsyst_cli_error, format_diagnosis_suffix
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._progress_checkpoint import (
    ProgressReporter,
    run_or_resume_design_candidate,
)
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


def _make_multi_orient_pvc(path: Path) -> None:
    """Create a standard COLLADA 1.4.1 4-orientation unequal-area rotated-roof .pvc with concave L-terrain."""
    from pvsyst_auto.scene.cad_import import COLLADA_141_NS

    def _table_geom(gid: str, w: float, h: float, tilt_deg: float, azim_deg: float, ox: float, oy: float) -> str:
        t = math.radians(tilt_deg)
        a = math.radians(azim_deg)
        # World ENU: table faces azim_deg (0=South in PVsyst -> normal points (sin a, -cos a, cos t))
        ux, uy = math.cos(a), math.sin(a)
        vx, vy, vz = -math.sin(a) * math.cos(t), math.cos(a) * math.cos(t), math.sin(t)
        p0 = (ox, oy, 2.0)
        p1 = (ox + ux * w, oy + uy * w, 2.0)
        p2 = (ox + ux * w + vx * h, oy + uy * w + vy * h, 2.0 + vz * h)
        p3 = (ox + vx * h, oy + vy * h, 2.0 + vz * h)
        pts = [p0, p1, p2, p3, (p0[0], p0[1], p0[2] - 0.05), (p1[0], p1[1], p1[2] - 0.05), (p2[0], p2[1], p2[2] - 0.05), (p3[0], p3[1], p3[2] - 0.05)]
        flt = " ".join(f"{v:.4f}" for p in pts for v in p)
        return f"""    <geometry id="{gid}">
      <mesh>
        <source id="{gid}-pos"><float_array id="{gid}-arr" count="24">{flt}</float_array></source>
        <vertices id="{gid}-v"><input semantic="POSITION" source="#{gid}-pos" /></vertices>
        <triangles material="Material0" count="2"><input semantic="VERTEX" source="#{gid}-v" offset="0" /><p>0 1 2 0 2 3</p></triangles>
        <frame_parameters>
          <module_width>1052</module_width><module_height>2115</module_height>
          <module_x_spacing>20</module_x_spacing><module_y_spacing>20</module_y_spacing>
          <module_manufacturer>generic</module_manufacturer><module_name>generic</module_name>
        </frame_parameters>
      </mesh>
    </geometry>"""

    # 4 orientations: two large (~220 m2 each), two smaller (~60 m2 each)
    specs = [
        ("g1", 22.0, 5.0, 15.0, -45.0, 0.0, 0.0),
        ("g2", 22.0, 5.0, 15.0, -44.5, 30.0, 0.0),
        ("g3", 22.0, 5.0, 15.0, 45.0, 0.0, 30.0),
        ("g4", 22.0, 5.0, 15.0, 45.5, 30.0, 30.0),
        ("g5", 15.0, 4.0, 15.0, 135.0, 70.0, 0.0),
        ("g6", 15.0, 4.0, 15.0, -135.0, 70.0, 30.0),
    ]
    geoms = "\n".join(_table_geom(*sp) for sp in specs)
    insts = "".join(
        f'<instance_geometry url="#{sp[0]}"><bind_material><technique_common><instance_material symbol="Material0" target="#Material0" /></technique_common></bind_material></instance_geometry>'
        for sp in specs
    )
    terr_pts = "-10 -10 0  40 -10 0.5  40 20 0.8  85 20 1.2  85 60 1.5  -10 60 0.3"
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="{COLLADA_141_NS}" version="1.4.1">
  <asset><unit meter="1.0" name="meter" /></asset>
  <library_materials>
    <material id="Material0" name="Frames" />
    <material id="Material2" name="Topography_mesh" />
  </library_materials>
  <library_geometries>
{geoms}
    <geometry id="TopoMesh">
      <mesh>
        <source id="TopoMesh-pos"><float_array id="TopoMesh-arr" count="18">{terr_pts}</float_array></source>
        <vertices id="TopoMesh-v"><input semantic="POSITION" source="#TopoMesh-pos" /></vertices>
        <triangles material="Material2" count="4"><input semantic="VERTEX" source="#TopoMesh-v" offset="0" /><p>0 1 2 0 2 5 2 3 4 2 4 5</p></triangles>
      </mesh>
    </geometry>
  </library_geometries>
  <library_visual_scenes><visual_scene id="Scene">
    <node id="PVcase">{insts}<instance_geometry url="#TopoMesh"><bind_material><technique_common><instance_material symbol="Material2" target="#Material2" /></technique_common></bind_material></instance_geometry></node>
  </visual_scene></library_visual_scenes>
</COLLADA>
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml, encoding="utf-8")


class V050WorkflowErgonomicsTests(unittest.TestCase):
    def test_feature1_pvc_suggest_sizing_multi_orientation_full_fill_and_target_scaling(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "ComposPV" / "PVmodules").mkdir(parents=True)
            (ws / "ComposPV" / "Inverters").mkdir(parents=True)
            (ws / "ComposPV" / "PVmodules" / "Lab440.PAN").write_text(UTILITY_PAN, encoding="utf-8")
            (ws / "ComposPV" / "Inverters" / "Lab50.OND").write_text(UTILITY_OND, encoding="utf-8")
            _make_multi_orient_pvc(ws / "UserData" / "MultiRoof.pvc")
            store = VariantStore(ws, ComponentStore(ws))

            res = suggest_pvc_sizing(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                pvc_name="MultiRoof.pvc",
                pvc_orientation_tolerance_deg=3.0,
            )
            self.assertEqual(res["status"], "ready", res)
            self.assertEqual(res["mode"], "pvc_multi_orientation_subarrays")
            self.assertEqual(res["scope"], "ground_sheds")
            self.assertEqual(len(res["orientations"]), 4)
            self.assertGreater(len(res["recommended_subarrays"]), 0)
            self.assertGreater(res["recommended"]["utilization_pct"], 80.0)
            self.assertEqual(res["drop_in_ground_layout"]["pvc_name"], "MultiRoof.pvc")

            # Explicit smaller target_dc_kw scales down cleanly below full 3D capacity
            scaled = suggest_pvc_sizing(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                pvc_name="MultiRoof.pvc",
                target_dc_kw=40.0,
            )
            self.assertEqual(scaled["status"], "ready", scaled)
            self.assertLess(scaled["recommended"]["installed_dc_kw"], res["recommended"]["installed_dc_kw"])
            # Reject invalid tolerance bounds cleanly
            with self.assertRaises(ValueError):
                suggest_pvc_sizing(store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc", pvc_orientation_tolerance_deg=0.1)
            with self.assertRaises(ValueError):
                suggest_pvc_sizing(store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc", pvc_orientation_tolerance_deg=True)  # type: ignore[arg-type]

    def test_feature2_bess_auto_sp_sizing_and_grid_storage_integration(self):
        btr = lookup_builtin_btr("Generic_LI_Module_180Ah.BTR")
        assert btr is not None

        # C&I >50 kWh defaults to ~750 V bus anchor and respects PCS charge/discharge limits
        s_ci, p_ci, summ_ci = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=120.0, soc_min=0.15, soc_max=0.95,
            max_charge_ac_kw=60.0, max_discharge_ac_kw=60.0,
        )
        self.assertEqual(summ_ci["voltage_anchor_source"], "default_750v_ci")
        self.assertGreaterEqual(s_ci * p_ci * 4.608 * 0.80, 105.0)
        self.assertAlmostEqual(summ_ci["actual_usable_energy_kwh"], s_ci * p_ci * 4.608 * 0.80, places=2)
        self.assertGreaterEqual(summ_ci["actual_pack_voltage_v"], 400.0)

        # Small <=50 kWh defaults to ~400 V bus anchor
        s_sm, p_sm, summ_sm = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=30.0, soc_min=0.20, soc_max=0.95,
            max_charge_ac_kw=15.0, max_discharge_ac_kw=15.0,
        )
        self.assertEqual(summ_sm["voltage_anchor_source"], "default_400v_small")
        self.assertGreaterEqual(s_sm, 1)
        self.assertGreaterEqual(p_sm, 1)

        # Explicit target_pack_voltage_v overrides default bus anchor (20 x 4.608 x 0.75 = 69.12 kWh @ 512 V)
        s_v, p_v, summ_v = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=69.0, target_pack_voltage_v=512.0,
            soc_min=0.20, soc_max=0.95, max_charge_ac_kw=30.0, max_discharge_ac_kw=30.0,
        )
        self.assertEqual(summ_v["voltage_anchor_source"], "caller")
        self.assertEqual((s_v, p_v), (20, 1))
        self.assertAlmostEqual(summ_v["actual_pack_voltage_v"], 512.0, places=1)
        self.assertFalse(summ_v["power_ceiling_binding"])
        # High PCS power demand pushes P up and marks power_ceiling_binding=True
        _, _, summ_pwr = resolve_bess_pack_counts(
            btr, file_name="Generic_LI_Module_180Ah.BTR",
            target_usable_kwh=30.0, target_pack_voltage_v=256.0,
            soc_min=0.20, soc_max=0.95, max_charge_ac_kw=120.0, max_discharge_ac_kw=120.0,
        )
        self.assertTrue(summ_pwr["power_ceiling_binding"])
        with self.assertRaises(ValueError):
            resolve_bess_pack_counts(btr, file_name="Generic_LI_Module_180Ah.BTR", target_usable_kwh=True, soc_min=0.20, soc_max=0.95)  # type: ignore[arg-type]

        # Schema mutual-exclusion guard
        from pvsyst_auto.api.schemas_scene import BatteryPackDesign
        with self.assertRaises(ValueError):
            BatteryPackDesign(
                file_name="Generic_LI_Module_180Ah.BTR", library="builtin",
                series_count=10, parallel_count=1, target_usable_kwh=50.0,
                monthly_temperature_c=[20] * 12, cycle_sow=1.0, static_sow=1.0,
            )
        valid_auto = BatteryPackDesign(
            file_name="Generic_LI_Module_180Ah.BTR", library="builtin",
            target_usable_kwh=50.0, monthly_temperature_c=[20] * 12, cycle_sow=1.0, static_sow=1.0,
        )
        self.assertIsNone(valid_auto.series_count)
        self.assertEqual(valid_auto.target_usable_kwh, 50.0)

    def test_feature3_progress_reporter_resumable_checkpoints_and_ctx_schema_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            state = Path(td) / "state"
            (ws / "Results").mkdir(parents=True)
            csv_file = ws / "Results" / "cand1.csv"

            events: list[tuple[float, float | None, str]] = []
            prog = ProgressReporter(callback=lambda p, t, m: events.append((p, t, m)))
            prog.report(1, 3, "step 1")
            prog.report(3, 3, "done")
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0], (1.0, 3.0, "step 1"))

            calls = {"n": 0}
            def _runner():
                calls["n"] += 1
                csv_file.write_text("date;E_Grid\n01/01/24 00:00;10.0\n", encoding="utf-8")
                return {"status": "completed", "metrics": {"grid_energy_kwh": 100.0}, "artifacts": {"simulate": {"csv": str(csv_file)}}}

            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(state)}):
                r1, res1 = run_or_resume_design_candidate(
                    ws, scope="compare_design_options", cache_payload={"label": "c1", "gcr": 0.4},
                    runner=_runner, extract_csv=lambda r: r["artifacts"]["simulate"]["csv"],
                )
                self.assertFalse(res1)
                self.assertEqual(calls["n"], 1)

                # Identical payload with intact CSV serves cached result without re-running
                r2, res2 = run_or_resume_design_candidate(
                    ws, scope="compare_design_options", cache_payload={"label": "c1", "gcr": 0.4},
                    runner=_runner, extract_csv=lambda r: r["artifacts"]["simulate"]["csv"],
                )
                self.assertTrue(res2)
                self.assertEqual(calls["n"], 1)
                self.assertEqual(r2["metrics"]["grid_energy_kwh"], 100.0)

                # Modifying CSV invalidates checkpoint automatically
                csv_file.write_text("date;E_Grid\n01/01/24 00:00;99.0\n", encoding="utf-8")
                _, res3 = run_or_resume_design_candidate(
                    ws, scope="compare_design_options", cache_payload={"label": "c1", "gcr": 0.4},
                    runner=_runner, extract_csv=lambda r: r["artifacts"]["simulate"]["csv"],
                )
                self.assertFalse(res3)
                self.assertEqual(calls["n"], 2)

                # force_rerun=True always bypasses valid checkpoint
                _, res4 = run_or_resume_design_candidate(
                    ws, scope="compare_design_options", cache_payload={"label": "c1", "gcr": 0.4},
                    runner=_runner, extract_csv=lambda r: r["artifacts"]["simulate"]["csv"],
                    force_rerun=True,
                )
                self.assertFalse(res4)
                self.assertEqual(calls["n"], 3)

                # Guard against invalid checkpoint key or workspace-escaping csv_path
                from pvsyst_auto.workflows._progress_checkpoint import (
                    _is_contained_file,
                    load_verified_checkpoint,
                    save_verified_checkpoint,
                )
                self.assertIsNone(load_verified_checkpoint(ws, "../../escape"))
                self.assertFalse(save_verified_checkpoint(ws, "../../escape", record={"status": "completed"}, csv_path=str(csv_file)))
                outside_csv = Path(td) / "outside.csv"
                outside_csv.write_text("x\n", encoding="utf-8")
                self.assertFalse(_is_contained_file(ws, outside_csv))
                self.assertTrue(_is_contained_file(ws, csv_file))

        # Verify Context param is excluded from MCP tools/list input_schema across all 34 tools
        from pvsyst_auto.api.context import create_mcp_server
        all_tools = asyncio.run(create_mcp_server(tool_groups="all").list_tools())
        for t in all_tools:
            props = (t.input_schema or {}).get("properties") or {}
            self.assertNotIn("ctx", props, f"{t.name} leaked ctx into MCP input_schema")

    def test_feature4_pvsyst_cli_error_fingerprints_and_dual_channel(self):
        cases = [
            ("The selected battery is in error", "BTR_BATTERY_IN_ERROR"),
            ("Shading scene area is smaller than PV modules area", "SHADING_AREA_SMALLER_THAN_PV"),
            ("Variant has more than 8 orientations", "ORIENTATION_MISMATCH_OR_LIMIT"),
            ("Convert-meteo failed: invalid meteo calendar year", "METEO_CALENDAR_OR_FILE_ERROR"),
            ("Unable to load Lab440.PAN", "COMPONENT_MISSING_OR_INVALID"),
            ("Inverter is strongly undersized (VAbsMax exceeded)", "INVERTER_OVERLOAD_OR_SIZING"),
            ("The inverter power is strongly oversized.", "INVERTER_OVERLOAD_OR_SIZING"),
            ("PAN file Lab440.PAN is invalid or corrupt", "COMPONENT_MISSING_OR_INVALID"),
            ("PVsystCLI reports no remaining trial executions", "LICENSE_OR_TRIAL_BLOCKED"),
            ("Requires allow-window-creation for 3D shading", "WINDOW_CREATION_REQUIRED"),
            ("PVsystCLI did not create Results/out.csv", "OUTPUT_ARTIFACT_MISSING_OR_LOCKED"),
        ]
        for msg, expected_code in cases:
            diag = diagnose_pvsyst_cli_error(msg)
            self.assertIsNotNone(diag, msg)
            assert diag is not None
            self.assertEqual(diag["error_code"], expected_code)
            self.assertTrue(diag["root_cause"])
            self.assertTrue(diag["suggested_fix"])

        err = PVsystError("Simulation failed", diagnostics="ERROR: The selected battery is in error")
        self.assertIsNotNone(err.diagnosis)
        self.assertEqual(err.diagnosis["error_code"], "BTR_BATTERY_IN_ERROR")
        from pvsyst_auto.api.context import _tool_error
        te = _tool_error(err)
        self.assertIn("Simulation failed", str(te))
        self.assertIn("PVSYST_DIAGNOSIS code=BTR_BATTERY_IN_ERROR", str(te))
        self.assertEqual(format_diagnosis_suffix(None), "")

    def test_feature6_3d_preview_interactive_table_picking_and_solstice_controls(self):
        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "v050_interact.html"
            res = generate_interactive_preview_html(
                workspace=Path(td),
                output_path=out_html,
                title="V050 Interactive 3D",
                scene={
                    "latitude_deg": 31.2,
                    "tables": [
                        {
                            "name": "Roof_East_1", "orientation_id": 1, "tilt_deg": 15.0, "azimuth_deg": -45.0,
                            "module_count": 28, "series_modules": 14, "mppt_group": 1, "shade": 1.45, "grading_m": 0.12,
                            "origin_m": [10.0, 10.0, 2.0], "long_shed_m": 15.0, "larg_shed_m": 4.0,
                        },
                        {
                            "name": "Roof_West_2", "orientation_id": 2, "tilt_deg": 15.0, "azimuth_deg": 45.0,
                            "module_count": 14, "series_modules": 7, "mppt_group": 2, "shade": 3.2, "grading_m": -0.08,
                            "origin_m": [35.0, 10.0, 2.0], "long_shed_m": 10.0, "larg_shed_m": 3.0,
                        },
                    ],
                },
                language="zh",
                overwrite=True,
            )
            self.assertEqual(res["status"], "generated")
            doc = out_html.read_text(encoding="utf-8")
            self.assertNotIn("https://", doc)
            for token in (
                "btnSolWinter", "btnSolEquinox", "btnSolSummer", "btnPlaySun", "toggleSunAnim",
                "selHighlightFilter", "tblInspector", "_pickTableAtClientPos", "renderTableInteractOverlay",
                '"orientation_id":1', '"series_modules":14', '"name":"Roof_East_1"',
            ):
                self.assertIn(token, doc)
            # Verify NaN/bool metadata does not crash strict JSON serialization and .pvc hydration populates tables
            from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html
            ws_pvc = Path(td) / "ws_pvc"
            _make_multi_orient_pvc(ws_pvc / "UserData" / "MultiRoof.pvc")
            res_pvc = maybe_write_design_preview_html(
                preview_html_name="pvc_hydrated.html",
                workspace=ws_pvc,
                spec={"new_project": "PvcHyd", "ground_layout": {"pvc_name": "MultiRoof.pvc", "pvc_orientation_tolerance_deg": 3.0}, "weather": {"latitude": 46.2}},
                prep_result={},
                overwrite=True,
            )
            self.assertEqual(res_pvc["preview_html_table_count"], 6)
            hyd_html = Path(res_pvc["preview_html_path"]).read_text(encoding="utf-8")
            self.assertIn('"orientation_id":1', hyd_html)
            self.assertIn("parseFloat(hr.value) + 0.5", hyd_html)
            # Sanitizer strips NaN/Inf/bool without raising ValueError under allow_nan=False
            from pvsyst_auto.workflows._preview_interact import sanitize_table_meta
            self.assertEqual(
                sanitize_table_meta({"name": " T1 ", "orientation_id": True, "tilt_deg": float("nan"), "azimuth_deg": float("inf"), "module_count": -1}),
                {"name": "T1"},
            )
            res_nan = generate_interactive_preview_html(
                workspace=Path(td),
                output_path=Path(td) / "nan_safe.html",
                title="NaN Safe",
                scene={"tables": [{"name": "T1", "orientation_id": True, "series_modules": False, "tilt_deg": 15.0, "azimuth_deg": 0.0, "origin_m": [0, 0, 1], "long_shed_m": 5, "larg_shed_m": 2}]},
                overwrite=True,
            )
            self.assertEqual(res_nan["table_count"], 1)


if __name__ == "__main__":
    unittest.main()

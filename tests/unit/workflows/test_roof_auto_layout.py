"""Unit tests for Phase 1 rooftop auto-layout engine, house_task hydration, and roof design comparison."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.native.headless import _source_snapshot_bytes, _support_gate
from pvsyst_auto.project.synthesize import synthesize_house_source
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.author import (
    check_tables,
    house_profile,
    obstacle_profiles,
    table_profiles,
)
from pvsyst_auto.scene.exclusions import rect_overlaps_polygon
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.workflows.design_selector import compare_design_options
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import FakeCliBase, init_workspace, roof_mesh, write_utf8_crlf


def _seed_roof_workspace(root: Path) -> tuple[Path, ComponentStore, VariantStore, FakeCliBase]:
    ws = init_workspace(root / "PVsyst8.1_Data")
    pan = synthesize_pan_from_datasheet(
        manufacturer="RoofLab", model="RL450", pnom_w=450.0,
        isc_a=11.5, voc_v=49.5, imp_a=10.8, vmp_v=41.7,
        width_m=1.134, height_m=1.722,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="RoofInv", model="RI50K", pnom_ac_kw=50.0, pmax_ac_kw=55.0,
        vmpp_min_v=400.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
        nb_mppt=4, nb_inputs=8, idc_max_a=140.0, effic_max_pct=98.5, effic_euro_pct=98.1,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "RoofLab_450W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "RoofInv_50kW.OND", ond)
    write_utf8_crlf(
        ws / "Sites" / "RoofSite.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=RoofSite\n  Country=DE\n  Latitude=48.1\n  Longitude=11.5\n  Altitude=520.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "RoofSite.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=RoofSite\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    comp = ComponentStore(ws)
    store = VariantStore(ws, comp)
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, comp, store, cli


def _verify_native_scene_gate(ws: Path, comp: ComponentStore, store: VariantStore, request: dict, planned: dict) -> None:
    req = {
        "new_project": "Check.PRJ",
        "variant_name": "VC0",
        "site_name": "RoofSite.SIT",
        "met_name": "RoofSite.MET",
        "pan_name": "RoofLab_450W.PAN",
        "ond_name": "RoofInv_50kW.OND",
        **request,
        "house": planned["house"],
        "layout": planned["layout"],
        "orientations": [{"id": o["id"], "tilt_deg": o["tilt_deg"], "azimuth_deg": o["azimuth_deg"], "base_slope_deg": 0.0} for o in planned["orientations"]],
        "subarrays": planned["subarrays"],
        "shading_mode": planned["shading_mode"],
        **({"obstacles": planned["obstacles"]} if planned.get("obstacles") else {}),
        **({"string_layout": planned["string_layout"]} if planned.get("string_layout") else {}),
    }
    synth = synthesize_house_source(store, comp, req)
    vc_text = synth["vc0_text"].lstrip("\ufeff")
    snap = _source_snapshot_bytes(
        store,
        comp,
        vc_text.encode("utf-8"),
        None,
        allow_groups=len(planned["subarrays"]) > 1,
        layout=planned["layout"],
    )
    pocket = house_profile(planned["house"])
    obstacle_profiles(planned.get("obstacles"), existing_names=[m["name"] for m in pocket["meshes"]])
    tbls = table_profiles(planned["layout"], pocket, snap["modules"], snap["source"])
    check_tables(pocket, tbls)
    _support_gate(snap["source"], tbls, vc_text, planned["shading_mode"], planned.get("string_layout"))


class RoofAutoLayoutTests(unittest.TestCase):
    def test_parametric_flat_tilted_avoids_hvac_parapets_and_passes_support_gate(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _cli = _seed_roof_workspace(Path(td))
            mod_geom = {"name": "RL450", "nom_power": 450.0, "width_m": 1.134, "length_m": 1.722, "depth_m": 0.03}
            hvac = {
                "kind": "building", "name": "HVAC_Unit",
                "origin_m": [10.0, 6.0, 4.0], "length_m": 4.0, "width_m": 3.0, "height_m": 1.4,
            }
            planned = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={
                    "mode": "roof_flat_tilted",
                    "roof": {
                        "length_m": 30.0,
                        "width_m": 20.0,
                        "eave_height_m": 4.0,
                        "parapet_height_m": 0.6,
                        "exclusion_zones": [[[20.0, 12.0], [26.0, 12.0], [26.0, 16.0], [20.0, 16.0]]],
                    },
                    "tilt_deg": 15.0,
                    "pitch_m": 2.5,
                    "modules_per_string": 10,
                },
                module_geometry=mod_geom,
                modules_per_string=10,
                existing_obstacles=[hvac],
            )
            self.assertEqual(planned["summary"]["parapet_wall_count"], 4)
            self.assertGreater(planned["summary"]["total_strings"], 2)
            self.assertEqual(planned["summary"]["total_modules"] % 10, 0)
            self.assertEqual(planned["shading_mode"], "module_layout")
            self.assertIsNotNone(planned["string_layout"])

            # Verify no table overlaps HVAC footprint and support plane has >= 0.15 m vertical clearance
            hvac_poly = [(10.0, 6.0), (14.0, 6.0), (14.0, 9.0), (10.0, 9.0)]
            mesh_by_name = {m["name"]: m for m in planned["house"]["meshes"]}
            for tbl in planned["layout"]["tables"]:
                ox, oy, oz = tbl["origin_m"]
                span = tbl["module_columns"] * 1.134 + (tbl["module_columns"] - 1) * 0.02
                self.assertFalse(rect_overlaps_polygon(ox, ox + span, oy, oy + 1.66, hvac_poly))
                sup_min_z = min(v[2] for v in mesh_by_name[tbl["roof_mesh"]]["vertices"])
                self.assertGreaterEqual(oz - sup_min_z, 0.15 - 1e-6)

            _verify_native_scene_gate(ws, comp, store, {}, planned)

    def test_concave_l_shaped_sloped_roof_flush_and_exact_string_trim(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _cli = _seed_roof_workspace(Path(td))
            mod_geom = {"name": "RL450", "nom_power": 450.0, "width_m": 1.134, "length_m": 1.722, "depth_m": 0.03}
            l_poly = [[0.0, 0.0], [28.0, 0.0], [28.0, 10.0], [14.0, 10.0], [14.0, 20.0], [0.0, 20.0]]
            planned = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={
                    "mode": "roof_flush",
                    "roof": {"roof_polygon": l_poly, "eave_height_m": 4.0, "roof_tilt_deg": 18.0, "setback_m": 0.4},
                    "orientation": "portrait",
                    "modules_per_string": 12,
                },
                module_geometry=mod_geom,
                modules_per_string=12,
            )
            self.assertEqual(planned["summary"]["total_modules"] % 12, 0)
            self.assertGreater(planned["summary"]["total_strings"], 1)
            # Every placed table must stay inside the L polygon bounds (no cells in cutout [14..28, 10..20])
            cutout = [(14.0, 10.0), (28.0, 10.0), (28.0, 20.0), (14.0, 20.0)]
            for tbl in planned["layout"]["tables"]:
                ox, oy, _ = tbl["origin_m"]
                span = tbl["module_columns"] * 1.134 + (tbl["module_columns"] - 1) * 0.02
                along = tbl["module_rows"] * 1.722 + (tbl["module_rows"] - 1) * 0.02
                self.assertFalse(rect_overlaps_polygon(ox, ox + span, oy, oy + along, cutout))

            _verify_native_scene_gate(ws, comp, store, {}, planned)

    def test_flat_dome_ew_dual_slope_disjoint_footprints_and_support_gate(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _cli = _seed_roof_workspace(Path(td))
            mod_geom = {"name": "RL450", "nom_power": 450.0, "width_m": 1.134, "length_m": 1.722, "depth_m": 0.03}
            planned = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={
                    "mode": "roof_flat_dome",
                    "roof": {"length_m": 28.0, "width_m": 22.0, "eave_height_m": 5.0, "parapet_height_m": 0.5},
                    "tilt_deg": 10.0,
                    "top_spacing_m": 0.20,
                    "pitch_m": 4.2,
                    "modules_per_string": 10,
                },
                module_geometry=mod_geom,
                modules_per_string=10,
            )
            self.assertEqual(len(planned["orientations"]), 2)
            self.assertEqual(planned["orientations"][0]["azimuth_deg"], -90.0)
            self.assertEqual(planned["orientations"][1]["azimuth_deg"], 90.0)
            self.assertEqual(planned["summary"]["total_modules"] % 20, 0)
            mesh_by_name = {m["name"]: m for m in planned["house"]["meshes"]}
            for tbl in planned["layout"]["tables"]:
                sup_min_z = min(v[2] for v in mesh_by_name[tbl["roof_mesh"]]["vertices"])
                self.assertGreaterEqual(tbl["origin_m"][2] - sup_min_z, 0.15 - 1e-6)
            _verify_native_scene_gate(ws, comp, store, {}, planned)

    def test_dxf_roof_and_existing_mesh_auto_layout(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _cli = _seed_roof_workspace(Path(td))
            mod_geom = {"name": "RL450", "nom_power": 450.0, "width_m": 1.134, "length_m": 1.722, "depth_m": 0.03}
            dxf_lines = [
                "0", "SECTION", "2", "ENTITIES",
                "0", "LWPOLYLINE", "8", "BOUNDARY", "90", "4", "70", "1",
                "10", "0", "20", "0", "10", "25", "20", "0", "10", "25", "20", "18", "10", "0", "20", "18",
                "0", "LWPOLYLINE", "8", "EXCLUSION", "90", "4", "70", "1",
                "10", "10", "20", "7", "10", "14", "20", "7", "10", "14", "20", "11", "10", "10", "20", "11",
                "0", "ENDSEC", "0", "EOF",
            ]
            write_utf8_crlf(ws / "UserData" / "FactoryRoof.dxf", "\n".join(dxf_lines) + "\n")
            dxf_plan = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={
                    "mode": "roof_flat_tilted",
                    "roof": {"dxf_name": "FactoryRoof.dxf", "eave_height_m": 8.0, "parapet_height_m": 0.8},
                    "tilt_deg": 12.0,
                    "pitch_m": 2.4,
                    "modules_per_string": 8,
                },
                module_geometry=mod_geom,
                modules_per_string=8,
            )
            self.assertEqual(dxf_plan["summary"]["roof_source"], "dxf")
            self.assertEqual(dxf_plan["summary"]["total_modules"] % 8, 0)
            _verify_native_scene_gate(ws, comp, store, {}, dxf_plan)

            # Existing house.meshes extraction
            existing_house = {
                "kind": "mesh",
                "meshes": [roof_mesh("MainRoof", 0.0, 0.0, 22.0, 0.0, x_bounds=(0.0, 24.0), y_bounds=(0.0, 12.0), z_offset=3.5)],
            }
            mesh_plan = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={"mode": "roof_flush", "modules_per_string": 10},
                module_geometry=mod_geom,
                modules_per_string=10,
                existing_house=existing_house,
            )
            self.assertEqual(mesh_plan["summary"]["roof_source"], "existing_mesh")
            self.assertTrue(all(t["roof_mesh"] == "MainRoof" for t in mesh_plan["layout"]["tables"]))
            _verify_native_scene_gate(ws, comp, store, {}, mesh_plan)

    def test_run_house_task_auto_layout_and_design_selector_roof_dry_run_and_schemas(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, cli = _seed_roof_workspace(Path(td))
            req_payload = {
                "site_name": "RoofSite.SIT",
                "met_name": "RoofSite.MET",
                "pan_name": "RoofLab_450W.PAN",
                "ond_name": "RoofInv_50kW.OND",
                "new_project": "AutoHouse.PRJ",
                "variant_name": "Auto Tilt",
                "year": 2024,
                "auto_layout": {
                    "mode": "roof_flat_tilted",
                    "roof": {"length_m": 32.0, "width_m": 22.0, "eave_height_m": 6.0, "parapet_height_m": 0.6},
                    "tilt_deg": 15.0,
                    "pitch_m": 2.6,
                    "modules_per_string": 12,
                },
                "report_pdf": False,
            }
            validated = HouseTaskRequest.model_validate(req_payload)
            self.assertIsNotNone(validated.auto_layout)

            with self.assertRaises(ValidationError):
                HouseTaskRequest.model_validate({**req_payload, "layout": {"module_rows": 1, "module_columns": 1, "orientation": "portrait", "row_spacing_m": 0.02, "column_spacing_m": 0.02, "origin_m": [0, 0, 0], "roof_mesh": "X"}})

            res = run_house_task(store, comp, cli, request=req_payload, dry_run=True, confirm=False)
            self.assertEqual(res["status"], "ready", res.get("issues"))
            self.assertIn("auto_layout_summary", res)
            self.assertEqual(res["auto_layout_summary"]["parapet_wall_count"], 4)
            self.assertEqual(res["auto_layout_summary"]["total_modules"] % 12, 0)

            sel_spec = {
                "project_prefix": "RoofSel",
                "year": 2024,
                "site": {
                    "site_dimensions_m": {"length_m": 45.0, "width_m": 30.0},
                    "setback_m": 1.0,
                    "eave_height_m": 7.5,
                    "parapet_height_m": 0.7,
                    "latitude_deg": 48.1,
                },
                "module": {"file_name": "RoofLab_450W.PAN"},
                "inverter": {"file_name": "RoofInv_50kW.OND"},
                "weather": {"mode": "existing", "sit_name": "RoofSite.SIT", "met_name": "RoofSite.MET"},
                "architectures": ["roof_flat_tilted", "roof_flat_dome"],
                "include_density_variants": False,
                "financial": {"discount_rate_pct": 6.0, "project_life_years": 25},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.45},
            }
            DesignOptionsRequest.model_validate(sel_spec)
            cmp_res = compare_design_options(cli, store, spec=sel_spec, dry_run=True, confirm=False)
            self.assertEqual(cmp_res["status"], "ready", cmp_res.get("issues"))
            self.assertEqual(len(cmp_res["candidates"]), 2)
            self.assertGreater(cmp_res["candidates"][0]["pitch_m"], 0.0)

            # Offset existing_house mesh projects obstacles accurately and keeps base mesh on flat_tilted
            offset_house = {
                "kind": "mesh",
                "meshes": [{
                    "name": "OffsetFlat",
                    "vertices": [[10.0, 20.0, 5.0], [34.0, 20.0, 5.0], [34.0, 36.0, 5.0], [10.0, 36.0, 5.0]],
                    "triangles": [[0, 1, 2], [0, 2, 3]],
                }],
            }
            off_res = plan_roof_auto_layout(
                workspace=ws,
                auto_layout={"mode": "roof_flat_tilted", "tilt_deg": 15.0, "pitch_m": 2.6, "roof": {"roof_mesh": "OffsetFlat"}},
                module_geometry={"name": "M450", "nom_power": 450.0, "width_m": 1.134, "length_m": 1.908, "depth_m": 0.03},
                modules_per_string=6,
                existing_house=offset_house,
                existing_obstacles=[{"kind": "building", "name": "ACBox", "origin_m": [16.0, 25.0, 5.0], "length_m": 3.0, "width_m": 2.5, "height_m": 1.5}],
            )
            self.assertEqual(off_res["house"]["meshes"][0]["name"], "OffsetFlat")
            self.assertTrue(all(10.0 <= t["origin_m"][0] <= 34.0 and 20.0 <= t["origin_m"][1] <= 36.0 for t in off_res["layout"]["tables"]))


if __name__ == "__main__":
    unittest.main()

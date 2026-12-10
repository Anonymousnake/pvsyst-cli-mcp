"""Offline contract tests for v0.52.0 UnifiedScene, ProjectionReport, and shade-aware native wiring."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.diagnostics import BACKEND_UNSUPPORTED
from pvsyst_auto.modeling.projectors import evaluate_projections
from pvsyst_auto.modeling.scene import (
    build_scene_from_ground,
    build_scene_from_house,
    scene_summary,
)
from pvsyst_auto.modeling.wiring import (
    build_advisory_wiring,
    is_four_connected,
    solve_shade_aware_string_layout,
)
from pvsyst_auto.native.headless import build_module_layout
from pvsyst_auto.project.synthesize import synthesize_house_source
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.pvobject import objects
from pvsyst_auto.scene.author import house_profile, obstacle_profiles, table_profiles
from pvsyst_auto.scene.mapping import source_string_ranges
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import init_workspace, write_utf8_crlf


def _sample_house_fixture():
    t = math.radians(25.0)
    down = 8.0 * math.cos(t)
    drop = 8.0 * math.sin(t)
    raw_house = {
        "kind": "mesh",
        "meshes": [
            {
                "name": "SouthRoof",
                "vertices": [
                    [0.0, 0.0, 4.0],
                    [18.0, 0.0, 4.0],
                    [18.0, down, 4.0 + drop],
                    [0.0, down, 4.0 + drop],
                ],
                "triangles": [[0, 1, 2], [0, 2, 3]],
            }
        ],
    }
    raw_layout = {
        "tables": [
            {
                "name": "SouthPortrait",
                "module_rows": 2,
                "module_columns": 12,
                "orientation": "portrait",
                "row_spacing_m": 0.03,
                "column_spacing_m": 0.04,
                "origin_m": [1.0, 0.5, 4.0 + 0.5 * math.tan(t) + 0.15],
                "roof_mesh": "SouthRoof",
            }
        ]
    }
    modules = {
        "name": "Mono_440W",
        "nom_power": 440.0,
        "width_m": 1.052,
        "length_m": 2.115,
        "depth_m": 0.035,
        "metadata_source": "caller",
    }
    source = {
        "tilt_deg": 25.0,
        "field_azimuth_deg": 0.0,
        "azimuth_deg": 180.0,
        "module_total": 24,
        "pan_name": "Mono_440W.PAN",
        "site": {"latitude": 46.2, "longitude": 6.15, "altitude": 400.0},
    }
    return raw_house, raw_layout, modules, source


def _make_synthesized_workspace() -> tuple[Path, VariantStore, ComponentStore]:
    root = Path(tempfile.mkdtemp(prefix="pvsyst_v052_"))
    ws = init_workspace(root / "PVsyst8.1_Data")
    pan = synthesize_pan_from_datasheet(
        manufacturer="LabPV", model="Mono440", pnom_w=440.0,
        isc_a=11.4, voc_v=49.2, imp_a=10.7, vmp_v=41.2,
        width_m=1.052, height_m=2.115,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="LabInv", model="Inv10K", pnom_ac_kw=10.0, pmax_ac_kw=11.0,
        vmpp_min_v=200.0, vmpp_max_v=850.0, vabs_max_v=1000.0,
        nb_mppt=2, nb_inputs=4, idc_max_a=30.0, effic_max_pct=98.2, effic_euro_pct=97.8,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "LabPV_440W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "LabInv_10kW.OND", ond)
    write_utf8_crlf(
        ws / "Sites" / "Geneva.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=Geneva\n  Country=CH\n  Latitude=46.2\n  Longitude=6.15\n  Altitude=400.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "Geneva.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Geneva\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    comps = ComponentStore(ws)
    store = VariantStore(ws, comps)
    return ws, store, comps


def _sample_vc0_text() -> str:
    _, store, comps = _make_synthesized_workspace()
    raw_house, raw_layout, _, _ = _sample_house_fixture()
    req = {
        "new_project": "SynthCheck.PRJ",
        "variant_name": "VC0",
        "site_name": "Geneva.SIT",
        "met_name": "Geneva.MET",
        "pan_name": "LabPV_440W.PAN",
        "ond_name": "LabInv_10kW.OND",
        "house": raw_house,
        "layout": raw_layout,
        "orientations": [{"id": 1, "tilt_deg": 25.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}],
        "subarrays": [
            {
                "subarray_id": 1,
                "orientation_id": 1,
                "n_mod_serie": 12,
                "n_string_ch": 2,
                "n_inverter": 1,
                "n_inv_mppt": 1,
            }
        ],
        "shading_mode": "module_layout",
    }
    return synthesize_house_source(store, comps, req)["vc0_text"].lstrip("\ufeff")


class UnifiedSceneAndProjectionTests(unittest.TestCase):
    def test_house_scene_stable_ids_and_mesh_order_preserved(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        obs = obstacle_profiles(
            [{"kind": "wall", "name": "WestWall", "start_m": [-1.5, -3.0, 0.0], "end_m": [-1.5, 8.0, 0.0], "height_m": 12.0}],
            existing_names=["SouthRoof"],
        )
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene_a = build_scene_from_house(pocket, tables, obs, source, modules)
        scene_b = build_scene_from_house(pocket, tables, obs, source, modules)
        self.assertEqual(scene_a.scene_id, scene_b.scene_id)
        self.assertEqual(scene_a.validation_errors, ())
        self.assertEqual(scene_a.total_modules, 24)
        self.assertTrue(scene_a.mesh_preserved)
        self.assertEqual(scene_a.surfaces[0].surface_id, "surface/house/SouthRoof")
        self.assertEqual(scene_a.surfaces[0].triangles, ((0, 1, 2), (0, 2, 3)))
        self.assertEqual(scene_a.tables[0].table_id, "table/SouthRoof/SouthPortrait")
        self.assertEqual(scene_a.obstacles[0].obstacle_id, "obstacle/wall/WestWall")
        summary = scene_summary(scene_a)
        self.assertEqual(summary["total_modules"], 24)
        self.assertEqual(summary["obstacle_count"], 1)

    def test_ground_tracker_scene_and_projection_reports(self):
        scene = build_scene_from_ground(
            latitude_deg=35.0,
            longitude_deg=-115.0,
            orientations=[{"orientation_id": 1, "tilt_deg": 0.0, "azimuth_deg": 0.0, "modules_assigned": 560}],
            source_kind="ground_regular",
            tracker_spec={"axis_azimuth_deg": 0.0, "phi_min_deg": -60.0, "phi_max_deg": 60.0},
        )
        self.assertEqual(scene.validation_errors, ())
        self.assertEqual(scene.tables[0].mount_kind, "tracker_hsat")
        reports = {r["backend"]: r for r in evaluate_projections(scene, shading_mode="linear")}
        self.assertEqual(reports["pvsyst_vc0"]["fidelity"], "approximate")
        self.assertEqual(reports["pvsyst_module_layout"]["fidelity"], "unsupported")
        self.assertTrue(any("tracker" in reason.lower() for reason in reports["pvsyst_module_layout"]["unsupported_reasons"]))
        self.assertEqual(reports["dxf_bom"]["fidelity"], "approximate")

    def test_house_projection_reports_exact_when_module_layout_active(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene = build_scene_from_house(pocket, tables, [], source, modules)
        reports = {
            r["backend"]: r
            for r in evaluate_projections(
                scene, shading_mode="module_layout", wiring_mode="shade_aware_native", has_string_layout=True
            )
        }
        self.assertEqual(reports["pvsyst_vc0"]["fidelity"], "exact")
        self.assertEqual(reports["pvsyst_module_layout"]["fidelity"], "exact")
        self.assertEqual(reports["webgl_preview"]["fidelity"], "exact")


class ShadeAwareWiringSolverTests(unittest.TestCase):
    def test_west_obstacle_selects_left_right_2x6_blocks_and_matches_headless_builder(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        obs = obstacle_profiles(
            [{"kind": "wall", "name": "WestTower", "start_m": [-1.5, -4.0, 0.0], "end_m": [-1.5, 9.0, 0.0], "height_m": 12.0}],
            existing_names=["SouthRoof"],
        )
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene = build_scene_from_house(pocket, tables, obs, source, modules)

        vc0 = _sample_vc0_text()
        ranges = source_string_ranges(objects(vc0))
        binding, summary = solve_shade_aware_string_layout(scene, ranges)

        self.assertEqual(summary["wiring_fidelity"], "exact_module_layout")
        self.assertTrue(summary["all_strings_contiguous"])
        self.assertGreater(summary["estimated_mismatch_reduction_pct"], 20.0)
        self.assertIn(summary["tables"][0]["strategy"], ("col_serpentine", "rect_2x6"))

        # Verify left half (col 1..6) is one string and right half (col 7..12) is the other.
        cells = binding["tables"][0]["cells"]
        by_str: dict[int, list[tuple[int, int]]] = {}
        for cell in cells:
            by_str.setdefault(cell["global_string"], []).append((cell["row"], cell["col"]))
        self.assertEqual(set(by_str), {1, 2})
        self.assertEqual(sorted(c for _, c in by_str[1]), [1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6])
        self.assertEqual(sorted(c for _, c in by_str[2]), [7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12])
        for grp in by_str.values():
            self.assertTrue(is_four_connected(grp))

        # Verify binding passes native headless build_module_layout with zero errors.
        ml_text, ml_meta = build_module_layout(vc0, tables, {"SouthPortrait": (1, 2)}, string_layout=binding)
        self.assertIn("PVObject_ModuleLayout=pvModuleLayout", ml_text)
        self.assertEqual(ml_meta[0]["global_strings"], [1, 2])
        self.assertEqual(ml_meta[0]["module_count"], 24)

    def test_south_front_wall_selects_row_grouping(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        # Uniform parapet wall along the full South eave casting shade mainly on bottom row (row 1)
        obs = obstacle_profiles(
            [{"kind": "wall", "name": "SouthParapet", "start_m": [-2.0, -1.5, 0.0], "end_m": [20.0, -1.5, 0.0], "height_m": 7.5}],
            existing_names=["SouthRoof"],
        )
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene = build_scene_from_house(pocket, tables, obs, source, modules)
        binding, summary = solve_shade_aware_string_layout(scene, {1: (1, 2, 12)})
        cells = binding["tables"][0]["cells"]
        row1_strs = {c["global_string"] for c in cells if c["row"] == 1}
        row2_strs = {c["global_string"] for c in cells if c["row"] == 2}
        self.assertEqual(len(row1_strs), 1)
        self.assertEqual(len(row2_strs), 1)
        self.assertNotEqual(row1_strs, row2_strs)
        self.assertEqual(summary["wiring_fidelity"], "exact_module_layout")

    def test_no_obstacles_selects_deterministic_row_serpentine(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene = build_scene_from_house(pocket, tables, [], source, modules)
        binding, summary = solve_shade_aware_string_layout(scene, {1: (1, 2, 12)})
        self.assertEqual(summary["tables"][0]["strategy"], "row_serpentine")
        self.assertEqual(summary["estimated_mismatch_reduction_pct"], 0.0)
        self.assertEqual(len(binding["tables"][0]["cells"]), 24)

    def test_advisory_wiring_detects_west_column_gradient(self):
        raw_house, raw_layout, modules, source = _sample_house_fixture()
        pocket = house_profile(raw_house)
        obs = obstacle_profiles(
            [{"kind": "wall", "name": "WestTower", "start_m": [-1.5, -4.0, 0.0], "end_m": [-1.5, 9.0, 0.0], "height_m": 12.0}],
            existing_names=["SouthRoof"],
        )
        tables = table_profiles(raw_layout, pocket, modules, source)
        scene = build_scene_from_house(pocket, tables, obs, source, modules)
        adv = build_advisory_wiring(scene, reason="linear shading requested")
        self.assertFalse(adv["applied_to_simulation"])
        self.assertEqual(adv["recommendations"][0]["suggested_grouping"], "group_by_columns_or_vertical_blocks")

    def test_shadow_clustered_candidate_builds_valid_12_module_strings(self):
        from pvsyst_auto.modeling.wiring import _shadow_clustered_candidate

        # Synthetic L-shaped corner shadow across 3x8 = 24 cells (2 strings of 12)
        shaded = {(1, 1), (1, 2), (1, 3), (1, 4), (1, 5), (1, 6), (2, 1), (2, 2), (2, 3), (2, 4), (3, 1), (3, 2)}
        shadow = {(r, c): [1 if (r, c) in shaded else 0] for r in range(1, 4) for c in range(1, 9)}
        groups = _shadow_clustered_candidate(3, 8, 12, shadow, [1.0])
        self.assertIsNotNone(groups)
        self.assertEqual(len(groups), 2)
        for grp in groups:
            self.assertEqual(len(grp), 12)
            self.assertTrue(is_four_connected(grp))
        self.assertIn(shaded, [set(g) for g in groups])

    def test_inter_table_mutual_shading_detected_on_flat_roof(self):
        from pvsyst_auto.modeling.wiring import compute_table_shadow_matrix

        raw_house = {
            "kind": "mesh",
            "meshes": [
                {
                    "name": "FlatRoof",
                    "vertices": [[0.0, 0.0, 4.0], [16.0, 0.0, 4.0], [16.0, 12.0, 4.0], [0.0, 12.0, 4.0]],
                    "triangles": [[0, 1, 2], [0, 2, 3]],
                }
            ],
        }
        pocket = house_profile(raw_house)
        modules = {
            "name": "Mono_440W",
            "nom_power": 440.0,
            "width_m": 1.052,
            "length_m": 2.115,
            "depth_m": 0.035,
            "metadata_source": "caller",
        }
        source = {
            "tilt_deg": 35.0,
            "field_azimuth_deg": 0.0,
            "azimuth_deg": 180.0,
            "module_total": 24,
            "pan_name": "Mono_440W.PAN",
            "site": {"latitude": 46.2, "longitude": 6.15, "altitude": 400.0},
        }
        # Front table close to back table on flat roof casts winter low-sun shadow onto back table row 1
        tables = [
            {
                "name": "FrontRow",
                "module_rows": 2,
                "module_columns": 6,
                "orientation": "portrait",
                "row_spacing_m": 0.02,
                "column_spacing_m": 0.02,
                "origin_m": [1.0, 1.0, 4.1],
                "roof_mesh": "FlatRoof",
                "tilt_deg": 35.0,
            },
            {
                "name": "BackRow",
                "module_rows": 2,
                "module_columns": 6,
                "orientation": "portrait",
                "row_spacing_m": 0.02,
                "column_spacing_m": 0.02,
                "origin_m": [1.0, 5.2, 4.1],
                "roof_mesh": "FlatRoof",
                "tilt_deg": 35.0,
            },
        ]
        scene = build_scene_from_house(pocket, tables, [], source, modules)
        back_shadow, _ = compute_table_shadow_matrix(scene, scene.tables[1])
        row1_hits = sum(sum(back_shadow[(1, c)]) for c in range(1, 7))
        row2_hits = sum(sum(back_shadow[(2, c)]) for c in range(1, 7))
        self.assertGreater(row1_hits, 0, "Front tilted table should shade back table row 1 at low winter sun")
        self.assertGreater(row1_hits, row2_hits)


class HouseTaskShadeAwareRefusalTests(unittest.TestCase):
    def _make_workspace(self) -> tuple[Path, VariantStore, ComponentStore]:
        return _make_synthesized_workspace()

    def _base_request(self, *, shading_mode: str, wiring_mode: str, extra: dict | None = None) -> dict:
        raw_house, raw_layout, _, _ = _sample_house_fixture()
        req = {
            "site_name": "Geneva.SIT",
            "met_name": "Geneva.MET",
            "pan_name": "LabPV_440W.PAN",
            "ond_name": "LabInv_10kW.OND",
            "orientations": [{"id": 1, "tilt_deg": 25.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}],
            "subarrays": [
                {
                    "subarray_id": 1,
                    "orientation_id": 1,
                    "n_mod_serie": 12,
                    "n_string_ch": 2,
                    "n_inverter": 1,
                    "n_inv_mppt": 1,
                }
            ],
            "new_project": "OutShadeTest.PRJ",
            "variant_name": "ShadeTest",
            "year": 2024,
            "house": raw_house,
            "layout": raw_layout,
            "obstacles": [
                {"kind": "wall", "name": "WestTower", "start_m": [-1.5, -4.0, 0.0], "end_m": [-1.5, 9.0, 0.0], "height_m": 12.0}
            ],
            "shading_mode": shading_mode,
            "wiring_mode": wiring_mode,
            "report_pdf": False,
        }
        if extra:
            req.update(extra)
        return req

    def test_shade_aware_native_refuses_linear_shading_with_advisory_wiring(self):
        _, store, comps = self._make_workspace()
        res = run_house_task(
            store, comps, None,
            request=self._base_request(shading_mode="linear", wiring_mode="shade_aware_native"),
            dry_run=True,
        )
        self.assertEqual(res["status"], "blocked", res)
        self.assertEqual(res["stage"], "wiring")
        self.assertEqual(res["modeling_diagnostics"][0]["category"], BACKEND_UNSUPPORTED)
        self.assertIn("advisory_wiring", res)
        self.assertFalse(res["advisory_wiring"]["applied_to_simulation"])
        self.assertEqual(res["advisory_wiring"]["recommendations"][0]["suggested_grouping"], "group_by_columns_or_vertical_blocks")
        self.assertIn("scene_summary", res)
        self.assertIn("projection_reports", res)

    def test_shade_aware_native_refuses_explicit_string_layout_conflict(self):
        _, store, comps = self._make_workspace()
        explicit = {
            "tables": [
                {
                    "name": "SouthPortrait",
                    "subarray_id": 1,
                    "cells": [{"row": r, "col": c, "global_string": r} for r in (1, 2) for c in range(1, 13)],
                }
            ]
        }
        res = run_house_task(
            store, comps, None,
            request=self._base_request(
                shading_mode="module_layout",
                wiring_mode="shade_aware_native",
                extra={"string_layout": explicit},
            ),
            dry_run=True,
        )
        self.assertEqual(res["status"], "blocked", res)
        self.assertEqual(res["modeling_diagnostics"][0]["category"], BACKEND_UNSUPPORTED)
        self.assertIn("advisory_wiring", res)

    def test_shade_aware_native_dry_run_ready_with_exact_module_layout(self):
        _, store, comps = self._make_workspace()
        res = run_house_task(
            store, comps, None,
            request=self._base_request(shading_mode="module_layout", wiring_mode="shade_aware_native"),
            dry_run=True,
        )
        self.assertEqual(res["status"], "ready", res)
        self.assertEqual(res["wiring_fidelity"], "exact_module_layout")
        self.assertIn(res["wiring_summary"]["tables"][0]["strategy"], ("col_serpentine", "rect_2x6"))
        self.assertGreater(res["wiring_summary"]["estimated_mismatch_reduction_pct"], 20.0)
        self.assertEqual(res["scene_summary"]["total_modules"], 24)
        projs = {p["backend"]: p for p in res["projection_reports"]}
        self.assertEqual(projs["pvsyst_module_layout"]["fidelity"], "exact")

    def test_shade_aware_native_refuses_non_divisible_split_tables_with_advisory(self):
        _, store, comps = self._make_workspace()
        t = math.radians(25.0)
        split_layout = {
            "tables": [
                {
                    "name": "SouthLeft18",
                    "module_rows": 2,
                    "module_columns": 9,
                    "orientation": "portrait",
                    "row_spacing_m": 0.03,
                    "column_spacing_m": 0.04,
                    "origin_m": [0.5, 0.5, 4.0 + 0.5 * math.tan(t) + 0.15],
                    "roof_mesh": "SouthRoof",
                },
                {
                    "name": "SouthRight6",
                    "module_rows": 2,
                    "module_columns": 3,
                    "orientation": "portrait",
                    "row_spacing_m": 0.03,
                    "column_spacing_m": 0.04,
                    "origin_m": [11.5, 0.5, 4.0 + 0.5 * math.tan(t) + 0.15],
                    "roof_mesh": "SouthRoof",
                },
            ]
        }
        res = run_house_task(
            store, comps, None,
            request=self._base_request(
                shading_mode="module_layout",
                wiring_mode="shade_aware_native",
                extra={"layout": split_layout},
            ),
            dry_run=True,
        )
        self.assertEqual(res["status"], "blocked", res)
        self.assertEqual(res["modeling_diagnostics"][0]["category"], BACKEND_UNSUPPORTED)
        self.assertIn("advisory_wiring", res)


if __name__ == "__main__":
    unittest.main()

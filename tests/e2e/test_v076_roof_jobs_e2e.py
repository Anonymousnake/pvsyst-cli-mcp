"""Opt-in PVsystCLI 8.1.7 tests for the roof coordinate contract and durable jobs.

Use PVSYST_E2E_REAL_NATIVE=1 and PVSYST_E2E_CLI as in the full workflow suite.
Exercise the Python tool entry points in-process so we can inspect the native
launch boundary and simulate losing the live worker registry.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from tests.e2e import test_mcp_full_workflows_e2e as workflows


_AZIMUTH = 18.5
_POLYGON = [[0, 0], [46, 0], [46, 20], [16, 20], [16, 30], [0, 30]]
_VENTS = {"WestVent": (5, 24), "EastVent": (39, 4)}


def _apply(transform, xy):
    return [a * xy[0] + b * xy[1] + t for a, b, t in transform["matrix_2x3"]]


class RealRoofJobsE2E(unittest.TestCase):
    # Reuse the Windows/opt-in/CLI/DataRO guards, isolated DemoHouse workspace
    # and byte-for-byte INI cleanup without inheriting the other live tests.
    _restore_inis = workflows.RealMcpServerWorkflowsE2E._restore_inis

    def setUp(self):
        setup = workflows.RealMcpServerWorkflowsE2E.setUp
        if os.getenv("PVSYST_CLI") and not (os.getenv("PVSYST_E2E_CLI") or os.getenv("PVSYST_CONTRACT_CLI")):
            with patch.dict(os.environ, PVSYST_E2E_CLI=os.environ["PVSYST_CLI"]):
                setup(self)
        else:
            setup(self)

        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        runtime = Runtime(ServerConfig(cli_path=self.cli, workspace=self.ws,
                                       builtin_components=self.dataro / "ComposPV"))
        self.addCleanup(current_runtime.reset, current_runtime.set(runtime))
        self.client = runtime.client()

    def _roof_spec(self):
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.components.single_diode import (
            synthesize_ond_from_datasheet, synthesize_pan_from_datasheet,
        )

        # Readable components make the packing and electrical checks independent
        # of binary catalog metadata. Four strings of 13 modules = 12.22 kWp.
        pan = synthesize_pan_from_datasheet(
            manufacturer="Sharp", model="NU-U235F2", pnom_w=235.0,
            isc_a=8.6, voc_v=37.0, imp_a=8.0, vmp_v=29.375,
            width_m=0.994, height_m=1.640,
        )[0]
        ond = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Roof12", pnom_ac_kw=12.0, pmax_ac_kw=12.0,
            vmpp_min_v=230.0, vmpp_max_v=600.0, vabs_max_v=750.0,
            nb_mppt=1, nb_inputs=4, idc_max_a=50.0, effic_max_pct=97.0, effic_euro_pct=96.0,
        )[0]
        for directory, filename, data in (
            ("PVModules", "Roof235.PAN", pan), ("Inverters", "Roof12.OND", ond),
        ):
            folder = self.ws / "ComposPV" / directory
            folder.mkdir(parents=True, exist_ok=True)
            (folder / filename).write_bytes(data.encode("utf-8"))

        return HouseTaskRequest(
            new_project="V076Roof.PRJ", variant_name="V076 rotated roof",
            site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET", year=1990,
            pan_name="Roof235.PAN", ond_name="Roof12.OND",
            shading_mode="module_layout", report_pdf=False,
            auto_layout={
                "mode": "roof_flat_tilted", "roof": {"roof_polygon": _POLYGON, "eave_height_m": 4},
                "orientation": "landscape", "tilt_deg": 15.0, "azimuth_deg": _AZIMUTH,
                "pitch_m": 1.9, "modules_per_string": 13, "max_table_columns": 13,
                "target_dc_kw": 12.22, "string_aligned_tables": True,
            },
            obstacles=[
                {"kind": "building", "name": name, "origin_m": [x, y, 4],
                 "length_m": 2, "width_m": 1, "height_m": 1, "roof": {"kind": "flat"}}
                for name, (x, y) in _VENTS.items()
            ],
        )

    def _check_audit(self, preview):
        frame, audit = preview["coordinate_frame"], preview["geometry_audit"]
        self.assertEqual(frame["mode"], "roof_flat_tilted")
        self.assertEqual(frame["applied_azimuth_deg"], _AZIMUTH)
        self.assertEqual(frame["rot_delta_deg"], _AZIMUTH)
        self.assertEqual(frame["source_azimuth_deg"], 180 + _AZIMUTH)
        self.assertEqual(frame["turn_enu_deg"], -_AZIMUTH)
        self.assertTrue(frame["roundtrip_verified"])
        self.assertLess(frame["roundtrip_max_error_m"], 1e-6)
        cx, cy = [sum(axis) / len(axis) for axis in zip(*_POLYGON)]
        self.assertLess(math.dist(frame["rotation_center_xy"], [cx, cy]), 1e-6)
        angle = math.radians(_AZIMUTH)
        c, s = math.cos(angle), math.sin(angle)
        for x, y in [*_POLYGON, *_VENTS.values()]:
            expected = [cx + c * (x - cx) - s * (y - cy), cy + s * (x - cx) + c * (y - cy)]
            scene = _apply(frame["forward"], (x, y))
            self.assertLess(math.dist(scene, expected), 1e-6)
            self.assertLess(math.dist(_apply(frame["inverse"], scene), (x, y)), 1e-6)

        # The scene-to-ENU turn cancels the input rotation, but not its pivot.
        dx, dy = c * cx + s * cy - cx, -s * cx + c * cy - cy
        slab = next(m for m in audit["roof_meshes"] if m["name"] == "RoofSlab")
        self.assertCountEqual([row["name"] for row in audit["obstacles"]], list(_VENTS))
        boxes = {"RoofSlab": [dx, dy, 0, dx + 46, dy + 30, 4]}
        for name, (x, y) in _VENTS.items():
            boxes[name] = [dx + x, dy + y, 4, dx + x + 2, dy + y + 1, 5]
        for row in [slab, *audit["obstacles"]]:
            self.assertLess(math.dist(row["bbox_enu_m"], boxes[row["name"]]), 1e-5)
            headings = row["headings_true_north_deg"]
            self.assertTrue(headings)
            for heading in headings:
                self.assertLess(abs(math.remainder(heading, 90)), 1e-4)
        self.assertEqual(len(audit["pv_tables"]), 4)
        for table in audit["pv_tables"]:
            self.assertCountEqual([round(h, 4) for h in table["headings_true_north_deg"]],
                                  [_AZIMUTH + n * 90 for n in range(4)])

    def test_rotated_roof_native_readback(self):
        from pvsyst_auto.api.context import variant_store
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.pvobject import objects
        from pvsyst_auto.scene.author import house_profile, obstacle_profiles, table_profiles
        from pvsyst_auto.scene.mapping import verify_house_geometry, verify_pv_geometry
        from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout

        spec = self._roof_spec()
        preview = pvsyst_run_house_task(spec=spec, dry_run=True, verbose=True)
        self.assertEqual(preview["status"], "ready", preview.get("issues"))
        self._check_audit(preview)

        # Derive expectations before the native write, not from its verification report.
        store = variant_store()
        request, _ = hydrate_house_auto_layout(store, store.components, spec.model_dump(exclude_none=True))
        house = house_profile(request["house"])
        obstacles = obstacle_profiles(request["obstacles"])
        source, modules = preview["plan"]["source"], preview["plan"]["modules"]
        self.assertEqual(source["field_azimuth_deg"], _AZIMUTH)
        self.assertEqual(source["azimuth_deg"], preview["coordinate_frame"]["source_azimuth_deg"])
        tables = table_profiles(request["layout"], house, modules, source)

        done = pvsyst_run_house_task(spec=spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertEqual(done["coordinate_frame"], preview["coordinate_frame"])
        self.assertEqual(done["geometry_audit"], preview["geometry_audit"])
        self.assertIn(done["status"], ("completed", "needs_review"), done.get("issues"))
        self.assertTrue(done["native_consumption_verified"])
        self.assertGreater(done["metrics"]["grid_energy_kwh"], 0)
        path = Path(done["artifacts"]["native_variant"]).resolve()
        self.assertEqual(path.parent, (self.ws / "Projects").resolve())
        self.assertIn(path.name.upper(), ("V076ROOF.VC1", "V076ROOF.VC0"))
        text = path.read_text(encoding="utf-8-sig")
        blocks = objects(text)
        # Native XY is opposite ENU: the saved record turn differs by 180 degrees.
        turn = 360.0 - source["azimuth_deg"]
        mesh = verify_house_geometry(blocks, text.splitlines(True), house, source,
                                     anchor_turn=turn, extra_meshes=obstacles)
        pv = verify_pv_geometry(blocks, tables, modules, source, anchor_turn=turn)
        self.assertTrue(mesh["house_geometry_verified"])
        self.assertTrue(pv["pv_geometry_verified"])
        self.assertLessEqual(mesh["house_max_coordinate_residual_m"], mesh["house_coordinate_tolerance_m"])
        self.assertLessEqual(pv["pv_max_coordinate_residual_m"], pv["pv_coordinate_tolerance_m"])
        self.assertLessEqual(pv["pv_max_dimension_residual_m"], pv["pv_coordinate_tolerance_m"])
        self.assertLessEqual(pv["pv_max_angle_residual_deg"], pv["pv_angle_tolerance_deg"])
        paths = []
        for rows, field, entities in (
            (mesh["house_mapping"], "source_mesh", "roof_meshes"),
            (mesh["obstacle_mesh_mapping"], "source_mesh", "obstacles"),
            (pv["pv_mapping"], "source_table", "pv_tables"),
        ):
            self.assertCountEqual([r[field] for r in rows],
                                  [r["name"] for r in preview["geometry_audit"][entities]])
            paths.extend(row["native_path"] for row in rows)
        self.assertEqual(len(set(paths)), len(paths))
        self.assertEqual({r["orientation_id"] for r in pv["pv_mapping"]}, {1})
        by_path = {b.path: b for b in blocks if b.object_type == "pvShdArrayTable"}
        for row in pv["pv_mapping"]:
            azimuth = float(by_path[row["native_path"]].one("DAzimut")[1])
            self.assertAlmostEqual(180 + azimuth, preview["coordinate_frame"]["source_azimuth_deg"],
                                   delta=pv["pv_angle_tolerance_deg"])

    def test_met_guard_and_durable_background_simulation(self):
        from pvsyst_auto.api.simulation import pvsyst_build_sfi, pvsyst_run_simulation
        from pvsyst_auto.api.weather import pvsyst_prepare_weather
        from pvsyst_auto.workflows import _sim_job_store
        from pvsyst_auto.workflows._sim_jobs import poll_sim_job

        # Unlike the demo's generic 1990 MET, this CLI-converted MET is dated.
        workflows.RealMcpServerWorkflowsE2E._stage_half_hour_kabul_csv(self, "V076.csv", year=2021)
        weather = pvsyst_prepare_weather(
            csv_name="V076.csv", year=2021, sit_name="V076.SIT", met_name="V076.MET",
            country_code="AF", time_basis="local_standard_interval_start", dry_run=False,
        )
        self.assertIn(weather["status"], ("prepared", "needs_review"), weather.get("issues"))
        self.assertTrue(weather["met_declarations"]["valid"])
        pvsyst_build_sfi("V076.SFI", variables="energy")
        args = dict(project="DemoHouse.PRJ", variant="VC0", sfi_name="V076.SFI",
                    csv_name="V076.csv", met_name="V076.MET", site_name="V076.SIT",
                    allow_window_creation=False)
        csv = self.ws / "Results" / args["csv_name"]
        with patch.object(self.client, "_launch", side_effect=AssertionError("Unexpected CLI launch")) as launch:
            with self.assertRaises(ValueError) as caught:
                pvsyst_run_simulation(**args, start_date="1990.01.01", end_date="1990.12.31")
            launch.assert_not_called()
        for evidence in ("start_date", "1990.01.01", "V076.MET", "2021-01-01", "2021-12-31"):
            self.assertIn(evidence, str(caught.exception))
        self.assertFalse(csv.exists())

        # Hold the reentrant workspace mutex only through submission. The real
        # worker cannot finish before deduplication, even on a fast machine.
        with self.client._lock:
            start = time.monotonic()
            first = pvsyst_run_simulation(**args, background=True)
            elapsed = time.monotonic() - start
            job_id = first["job_id"]
            worker = _sim_job_store._LIVE[(self.ws.resolve(), job_id)]
            self.addCleanup(worker.join)
            self.assertLess(elapsed, 5.0)
            self.assertTrue(job_id)
            self.assertTrue(first["background"])
            self.assertNotIn("result", first)
            self.assertFalse(first["deduplicated"])
            self.assertIn(first["job_status"], ("queued", "running"))
            again = pvsyst_run_simulation(**args, background=True)
            self.assertTrue(again["deduplicated"])
            self.assertEqual(again["job_id"], job_id)
            self.assertFalse(csv.exists())

        deadline = time.monotonic() + 600
        while True:
            terminal = pvsyst_run_simulation(job_id=job_id)
            self.assertEqual(terminal["job_id"], job_id)
            if terminal["job_status"] not in ("queued", "running"):
                break
            self.assertLess(time.monotonic(), deadline, terminal)
            time.sleep(0.5)
        self.assertEqual(terminal["job_status"], "completed", terminal.get("error"))
        self.assertEqual(Path(terminal["result"]["csv"]).resolve(), csv.resolve())
        count, grid_sum = workflows._read_energy_rows(self, csv)
        self.assertEqual(count, 8760)
        self.assertGreater(grid_sum, 0)
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        # Present a fresh empty registry without clearing unrelated server jobs.
        with patch.object(_sim_job_store, "_LIVE", {}):
            restored = poll_sim_job(self.ws, tool_name="pvsyst_run_simulation", job_id=job_id)
        self.assertEqual(restored, terminal)


if __name__ == "__main__":
    unittest.main()

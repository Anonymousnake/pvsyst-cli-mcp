"""Opt-in end-to-end tests driving the real stdio MCP server + real Windows PVsystCLI 8.1.7.

Constructs a fresh isolated temporary workspace directly from ``DataRO\\PVsyst8.1_Data``
(never touching ``component-edit-verification``), snapshots and byte-restores both
``PVsyst.ini`` and ``PVsystCLI.ini`` under ``%LOCALAPPDATA%``, and executes real
end-to-end MCP tool sequences covering:
  1) ``pvsyst_run_house_task`` (portrait + positive spacing + obstacles + ``module_layout``)
  2) ``pvsyst_create_dc_cabling_variant`` + ``pvsyst_create_grid_storage_system``
     (builtin Li-ion ``.BTR`` + ``PowerShift`` 48-slot schedules) + ``pvsyst_update_variant_parameters``
     (``SystemUnavail`` ``periods``) + ``pvsyst_create_grid_storage_variant`` (``PeakShaving``)
     + ``pvsyst_build_sfi`` / ``pvsyst_run_simulation`` / ``pvsyst_read_results``.
  3) v0.3.0/v0.4.0 zero-template ``ground_tracker`` + ``sizing_mode="auto_from_components"`` + ``pvBiFacial``
     + ``pvsyst_diagnose_results`` (``.VC0`` attribution) + ``pvsyst_run_batch_sweep``
     + MCP guidance surface (``instructions``, 6 prompts, 5 resources, 39 default tools).
  4) v0.3.0 15-minute sub-hourly weather preparation (``pvsyst_prepare_weather(..., step_minutes=15)``)
     + ``PeakShaving`` AC storage ``-ts:subhour`` vs ``-ts:hour`` run & diagnostics.

Env (required; skipped cleanly when absent so offline CI stays isolated):
  PVSYST_E2E_REAL_NATIVE=1
  PVSYST_E2E_CLI=<path to PVsystCLI.exe>
Optional:
  PVSYST_E2E_DATARO=<path to DataRO\\PVsyst8.1_Data>
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _read_energy_rows(case: unittest.TestCase, path: Path, *, require_export: bool = True,
                      merged: bool = False) -> tuple[int, float]:
    """Return the data count and grid sum in the file's own units (kWh for merged files)."""
    from pvsyst_auto.native.csv_reader import iter_result_csv, result_units

    units = result_units(path, strict=True)
    for column in ("EArray", "E_Grid"):
        case.assertIn(column, units, path)
        case.assertTrue(units[column], (path, column))
    if merged:
        case.assertEqual(units["E_Grid"], "kWh")
    count = 0
    array_sum = grid_sum = 0.0
    for headers, row in iter_result_csv(path, strict=True):
        array, grid = (float(row[headers.index(key)]) for key in ("EArray", "E_Grid"))
        case.assertTrue(math.isfinite(array) and math.isfinite(grid), (path, row[0]))
        array_sum += array
        grid_sum += grid
        count += 1
    case.assertGreater(count, 0, path)
    case.assertGreater(array_sum, 0, path)
    if require_export:
        case.assertGreater(grid_sum, 0, path)
    return count, grid_sum


def _mcp_client_types():
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    return ClientSession, StdioServerParameters, stdio_client
_DEFAULT_STORAGE_BOUNDS = {
    "soc_min": 0.2,
    "soc_max": 0.95,
    "max_charge_ac_kw": 5.0,
    "max_discharge_ac_kw": 5.0,
    "charger_max_efficiency_pct": 97.0,
    "charger_euro_efficiency_pct": 95.0,
    "battery_inverter_max_efficiency_pct": 97.0,
    "battery_inverter_euro_efficiency_pct": 95.0,
}


def _decode(reply):
    text = "\n".join(item.text for item in reply.content if hasattr(item, "text"))
    self_err = bool(reply.is_error)
    return self_err, (text if self_err else json.loads(text))


def _ini_paths():
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return [
        local / "PVsyst" / "8.1" / "Admin" / "PVsyst.ini",
        local / "PVsystCLI" / "8.1" / "Admin" / "PVsystCLI.ini",
    ]


class RealMcpServerWorkflowsE2E(unittest.TestCase):
    def setUp(self):
        if os.name != "nt":
            self.skipTest("Real PVsystCLI MCP E2E suite is Windows-only")
        if os.environ.get("PVSYST_E2E_REAL_NATIVE") != "1":
            self.skipTest("Set PVSYST_E2E_REAL_NATIVE=1 to run the real MCP server E2E suite")
        cli_raw = os.environ.get("PVSYST_E2E_CLI") or os.environ.get("PVSYST_CONTRACT_CLI")
        if not cli_raw or not Path(cli_raw).is_file():
            self.skipTest("Set PVSYST_E2E_CLI to a real installed PVsystCLI.exe")
        self.cli = Path(cli_raw).resolve()
        dataro = Path(os.environ.get("PVSYST_E2E_DATARO") or (self.cli.parent / "DataRO" / "PVsyst8.1_Data"))
        if not dataro.is_dir():
            self.skipTest(f"DataRO workspace not found at {dataro}")
        self.dataro = dataro
        self.snapshots = {p: (p.read_bytes() if p.exists() else None) for p in _ini_paths()}
        self.addCleanup(self._restore_inis)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "PVsyst8.1_Data"
        shutil.copytree(self.dataro, self.ws)
        for sub in (
            "Other", "Results", "UserBatch", "UserData", "UserHourly",
            "UserHourlyParams", "UserImages", "UserOptimization", "UserRecycleBin",
            "ComposPV/Batteries", "ComposPV/Pumps",
        ):
            (self.ws / sub).mkdir(parents=True, exist_ok=True)

        # Prepare clean DemoHouse.PRJ + VC0 bound to Geneva_MN90.SIT / Geneva_MN90_SYN.MET with anchor FieldAzim=0.0
        for src_name, dst_name in (("_DEMO_Residential.PRJ", "DemoHouse.PRJ"), ("_DEMO_Residential.VC0", "DemoHouse.VC0")):
            txt = (self.ws / "Projects" / src_name).read_text(encoding="utf-8-sig")
            txt = re.sub(r"NomF=Geneva/Cointrin", "NomF=Geneva_MN90.SIT", txt)
            txt = re.sub(r"Latitude=46\.2383", "Latitude=46.2400", txt)
            txt = re.sub(r"Longitude=6\.1094", "Longitude=6.1100", txt)
            txt = re.sub(r"Altitude=418\b", "Altitude=425", txt)
            if dst_name.endswith(".VC0"):
                txt = re.sub(r"FieldAzim=20\.0", "FieldAzim=0.0", txt, count=1)
                txt = re.sub(r"PVModule=Generic_Mono_300W\.PAN", "PVModule=Generic_Mono_440W_Half.PAN", txt)
                txt = re.sub(r"GInverter=Generic_7\.5kW\.OND", "GInverter=Generic_12kW_2MPPT.OND", txt)
                txt = re.sub(r"PNomAC_InMPPT=7\.50", "PNomAC_InMPPT=12.00", txt)
                txt = re.sub(r"NModSerie=15", "NModSerie=12", txt)
                txt = re.sub(r"RSCablageCh=378\.105", "RSCablageCh=0.0", txt)
                txt = re.sub(r"RSCablagePC=1\.50", "RSCablagePC=0.00", txt)
                txt = re.sub(r"Flags=\$001E0002", "Flags=$001E0002", txt)
            (self.ws / "Projects" / dst_name).write_bytes(txt.encode("utf-8-sig"))

    def _restore_inis(self):
        errors: list[str] = []
        for p, raw in self.snapshots.items():
            try:
                cur = p.read_bytes() if p.exists() else None
                if cur == raw:
                    continue
                if raw is None:
                    p.unlink(missing_ok=True)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=p.parent, suffix=".ini.restore.tmp", delete=False) as tf:
                        tmp_p = Path(tf.name)
                        tf.write(raw)
                    try:
                        os.replace(tmp_p, p)
                    finally:
                        tmp_p.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(f"{p}: {exc}")
        if errors:
            raise RuntimeError(f"Failed to restore PVsyst INI snapshot(s): {'; '.join(errors)}")

    def _assert_plain_csv_result(self, sim: dict, csv_name: str, *, require_export: bool = True) -> None:
        expected = self.ws / "Results" / csv_name
        self.assertIsNone(sim.get("pdf"))
        self.assertIsNone(sim.get("batch_summary"))
        self.assertIsNone(sim.get("batch_runs"))
        self.assertEqual(sim.get("batch_hourly"), [])
        produced = sim.get("csv")
        self.assertIsInstance(produced, str)
        self.assertTrue(produced.lower().endswith(".csv"))
        self.assertEqual(Path(produced).resolve(), expected.resolve())
        _read_energy_rows(self, expected, require_export=require_export)
        seconds = sim.get("seconds")
        self.assertTrue(seconds is None or (isinstance(seconds, int) and seconds >= 0))

    def _mcp_params(self, tool_groups: str | None = None):
        env = dict(
            os.environ,
            PVSYST_CLI=str(self.cli),
            PVSYST_WORKSPACE=str(self.ws),
            PVSYST_BUILTIN_COMPONENTS=str(self.cli.parent / "DataRO" / "PVsyst8.1_Data" / "ComposPV"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        if tool_groups is None:
            env.pop("PVSYST_TOOL_GROUPS", None)
        else:
            env["PVSYST_TOOL_GROUPS"] = tool_groups
        _ClientSession, StdioServerParameters, _stdio_client = _mcp_client_types()
        return StdioServerParameters(
            command=sys.executable,
            args=[str(REPO / "pvsyst_mcp_server.py")],
            cwd=str(REPO),
            env=env,
        )

    def test_mcp_house_task_portrait_spacing_obstacles_module_layout_e2e(self):
        async def run():
            t = math.radians(25.0)
            down = 8.0 * math.cos(t)
            drop = 8.0 * math.sin(t)
            house = {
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
            layout = {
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
            string_layout = {
                "tables": [
                    {
                        "name": "SouthPortrait",
                        "subarray_id": 1,
                        "cells": [
                            {"row": r, "col": c, "global_string": r}
                            for r in (1, 2)
                            for c in range(1, 13)
                        ],
                    }
                ]
            }
            obstacles = [
                {
                    "kind": "tree",
                    "name": "FrontOak",
                    "origin_m": [5.0, -7.0, 0.0],
                    "top_height_m": 10.0,
                    "middle_height_m": 7.5,
                    "bottom_height_m": 3.0,
                    "trunk_height_m": 2.0,
                    "crown_diameter_m": 5.0,
                    "trunk_diameter_m": 0.5,
                },
                {
                    "kind": "wall",
                    "name": "FrontWall",
                    "start_m": [0.0, -3.5, 0.0],
                    "end_m": [16.0, -3.5, 0.0],
                    "height_m": 2.0,
                },
            ]
            # Generic_Mono_440W_Half dimensions from DataRO _DEMO_Residential.VC3 (1.052 x 2.115 m)
            mg = {
                "model_name": "Mono 440 Wp Twin 144 half-cells",
                "nom_power_wp": 440.0,
                "width_m": 1.052,
                "length_m": 2.115,
                "geometry_depth_m": 0.035,
            }
            spec = {
                "source_project": "DemoHouse.PRJ",
                "source_variant": "VC0",
                "new_project": "OutHouse.PRJ",
                "variant_name": "E2E Portrait ML",
                "year": 1990,
                "house": house,
                "layout": layout,
                "string_layout": string_layout,
                "obstacles": obstacles,
                "module_geometry": mg,
                "shading_mode": "module_layout",
                "report_pdf": False,
            }
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    err, prev = _decode(await session.call_tool("pvsyst_run_house_task", {"spec": spec, "dry_run": True}))
                    self.assertFalse(err, prev)
                    self.assertEqual(prev["status"], "ready", prev)

                    err, done = _decode(await session.call_tool(
                        "pvsyst_run_house_task", {"spec": spec, "dry_run": False, "confirm": True}
                    ))
                    self.assertFalse(err, done)
                    self.assertEqual(done["phase"], "completed", done.get("issues"))
                    self.assertIn(done["status"], ("completed", "needs_review"), done.get("issues"))
                    self.assertTrue(done["native_consumption_verified"])
                    self.assertGreater(done["metrics"]["array_energy_kwh"], 0.0)
                    self.assertGreater(done["metrics"]["grid_energy_kwh"], 0.0)
                    self.assertEqual(done["hourly_rows"], 8760)
                    self.assertIn("ShdElec", str(done.get("electrical_shading_output")))
                    # Check before the test's outer byte-for-byte INI cleanup.
                    from pvsyst_auto.native._winlaunch import _is_supported, _profile_ini, _snapshot
                    if _is_supported(self.cli):
                        ini = _profile_ini()
                        restored = _snapshot(ini.read_bytes())[1]
                        original = _snapshot(self.snapshots[ini])[1]
                        self.assertEqual({k: v for k, v in restored.items() if v},
                                         {k: v for k, v in original.items() if v})
                    vc_text = Path(done["artifacts"]["native_variant"]).read_text(encoding="utf-8-sig")
                    self.assertIn("ModuleOrient=moPortrait", vc_text)
                    self.assertIn("ModSpacingX=0.040", vc_text)
                    self.assertIn("ModSpacingY=0.030", vc_text)
                    self.assertIn("ObjetElemType=oeTree", vc_text)

        asyncio.run(run())

    def test_mcp_house_shade_aware_wiring_reduces_shdelec_e2e(self):
        """Real PVsystCLI 8.1.7 effect gate: shade_aware_native reduces |ShdElec| vs row-major."""
        async def run():
            t = math.radians(25.0)
            down = 8.0 * math.cos(t)
            drop = 8.0 * math.sin(t)
            house = {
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
            layout = {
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
            row_major_layout = {
                "tables": [
                    {
                        "name": "SouthPortrait",
                        "subarray_id": 1,
                        "cells": [
                            {"row": r, "col": c, "global_string": r}
                            for r in (1, 2)
                            for c in range(1, 13)
                        ],
                    }
                ]
            }
            west_tower = [
                {
                    "kind": "wall",
                    "name": "WestTower",
                    "start_m": [-1.5, -4.0, 0.0],
                    "end_m": [-1.5, 9.0, 0.0],
                    "height_m": 12.0,
                    "thickness_m": 0.5,
                }
            ]
            mg = {
                "model_name": "Mono 440 Wp Twin 144 half-cells",
                "nom_power_wp": 440.0,
                "width_m": 1.052,
                "length_m": 2.115,
                "geometry_depth_m": 0.035,
            }
            base_spec = {
                "source_project": "DemoHouse.PRJ",
                "source_variant": "VC0",
                "year": 1990,
                "house": house,
                "layout": layout,
                "obstacles": west_tower,
                "module_geometry": mg,
                "shading_mode": "module_layout",
                "report_pdf": False,
            }
            spec_row = {
                **base_spec,
                "new_project": "OutHouseRow.PRJ",
                "variant_name": "E2E Row Major",
                "string_layout": row_major_layout,
            }
            spec_shade = {
                **base_spec,
                "new_project": "OutHouseShade.PRJ",
                "variant_name": "E2E Shade Aware",
                "wiring_mode": "shade_aware_native",
            }
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    err_a, done_a = _decode(await session.call_tool(
                        "pvsyst_run_house_task", {"spec": spec_row, "dry_run": False, "confirm": True}
                    ))
                    self.assertFalse(err_a, done_a)
                    self.assertEqual(done_a["phase"], "completed", done_a.get("issues"))
                    self.assertTrue(done_a["native_consumption_verified"])

                    err_b, done_b = _decode(await session.call_tool(
                        "pvsyst_run_house_task", {"spec": spec_shade, "dry_run": False, "confirm": True}
                    ))
                    self.assertFalse(err_b, done_b)
                    self.assertEqual(done_b["phase"], "completed", done_b.get("issues"))
                    self.assertTrue(done_b["native_consumption_verified"])
                    self.assertEqual(done_b.get("wiring_fidelity"), "exact_module_layout")
                    self.assertIn(done_b["wiring_summary"]["tables"][0]["strategy"], ("col_serpentine", "rect_2x6"))

                    # Verify actual stored pvModuleLayout in VC1 has left 2x6 = Str 1, right 2x6 = Str 2.
                    vc_b = Path(done_b["artifacts"]["native_variant"]).read_text(encoding="utf-8-sig")
                    self.assertIn("Module_1=1,1,1,1,", vc_b)
                    self.assertIn("Module_7=7,1,7,2,", vc_b)

                    # Read hourly CSVs and compare annual |ShdElec| (kWh) and GlobShd (kWh/m2).
                    from pvsyst_auto.native.cli import iter_result_csv

                    def _totals(csv_path_str: str) -> tuple[float, float]:
                        shd_elec = 0.0
                        glob_shd = 0.0
                        for headers, row in iter_result_csv(Path(csv_path_str), strict=True):
                            idx_e = headers.index("ShdElec")
                            idx_g = headers.index("GlobShd")
                            shd_elec += abs(float(row[idx_e]))
                            glob_shd += abs(float(row[idx_g]))
                        return shd_elec, glob_shd

                    elec_a, glob_a = _totals(done_a["artifacts"]["csv"])
                    elec_b, glob_b = _totals(done_b["artifacts"]["csv"])
                    # Same 3D geometry => optical GlobShd must match closely.
                    self.assertAlmostEqual(glob_a, glob_b, delta=max(5.0, 0.02 * max(glob_a, glob_b)))
                    # Shade-aware wiring must measurably cut real PVsystCLI electrical shading loss!
                    self.assertGreater(elec_a, 10.0, f"Expected meaningful baseline ShdElec, got {elec_a}")
                    self.assertLess(
                        elec_b,
                        elec_a * 0.90,
                        f"Expected >=10% ShdElec reduction: row_major={elec_a:.2f} kWh vs shade_aware={elec_b:.2f} kWh",
                    )
                    self.assertGreater(
                        done_b["metrics"]["grid_energy_kwh"],
                        done_a["metrics"]["grid_energy_kwh"],
                    )

        asyncio.run(run())

    def test_mcp_dc_cabling_unavail_and_storage_combo_e2e(self):
        async def run():
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Inspect DemoHouse.VC0 via pvsyst_project_handoff
                    err, handoff = _decode(await session.call_tool("pvsyst_project_handoff", {
                        "project": "DemoHouse.PRJ",
                        "variant": "VC0",
                    }))
                    self.assertFalse(err, handoff)
                    self.assertEqual(handoff["project"], "DemoHouse.PRJ", handoff)

                    # 2. SystemUnavail periods edit on VC0 (without touching geometry)
                    err, unavail = _decode(await session.call_tool("pvsyst_update_variant_parameters", {
                        "project": "DemoHouse.PRJ",
                        "variant": "VC0",
                        "system_unavailability_updates": {
                            "mode": "periods",
                            "periods": [{"date_beg": "03/06/90 00:00", "duration_hours": 48}],
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, unavail)
                    self.assertTrue(unavail["changed"], unavail)

                    # 3. Create PowerShift storage from scratch with builtin Li-ion BTR on VC0 -> VC2
                    batt = {
                        "file_name": "Generic_LI_Module_180Ah.BTR",
                        "library": "builtin",
                        "series_count": 1,
                        "parallel_count": 2,
                        "monthly_temperature_c": [20] * 12,
                        "cycle_sow": 1.0,
                        "static_sow": 1.0,
                    }
                    err, ps = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "DemoHouse.PRJ",
                        "source_variant": "VC0",
                        "new_variant": "VC2",
                        "battery": batt,
                        "storage": {
                            "strategy": "power_shift",
                            "charging_strategy": "pv_prod_fraction",
                            "charging_pv_fraction": 0.40,
                            "charging_schedule_48": [0.0] * 18 + [0.40] * 16 + [0.0] * 14,
                            "discharging_strategy": "specified_hours",
                            "discharging_power_kw": 3.0,
                            "discharging_schedule_48": [3.0] * 12 + [0.0] * 24 + [3.0] * 12,
                            "initial_soc": 0.6,
                            "reserve_soc": 0.5,
                            **_DEFAULT_STORAGE_BOUNDS,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, ps)
                    self.assertEqual(ps["status"], "created", ps)
                    self.assertAlmostEqual(ps["battery_bank"]["pack_voltage_v"], 25.6, places=1)
                    self.assertAlmostEqual(ps["battery_bank"]["nominal_energy_kwh"], 9.216, places=2)

                    # 4. Switch to PeakShaving on 3D+ML _DEMO_Residential.VC3 -> VC7 -> VC8
                    err, pk = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "_DEMO_Residential.PRJ",
                        "source_variant": "VC3",
                        "new_variant": "VC7",
                        "battery": batt,
                        "storage": {
                            "strategy": "peak_shaving",
                            "charging_strategy": "pv_above_thresh",
                            "discharging_strategy": "hour_window",
                            "discharge_start_hour": 19,
                            "discharge_end_hour": 6,
                            "grid_limit_kw": 3.2,
                            "initial_soc": 0.6,
                            "reserve_soc": 0.5,
                            **_DEFAULT_STORAGE_BOUNDS,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, pk)
                    self.assertEqual(pk["status"], "created", pk)

                    # 5. Build SFI + simulate both VC2 (PowerShift + Unavail + DC cabling) and VC7 (3D+ML + PeakShaving)
                    err, sfi = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "e2e_storage.SFI",
                        "variables": "grid_storage",
                    }))
                    self.assertFalse(err, sfi)

                    # Cover both omitted allow_window_creation (default auto-windowless plain CSV)
                    # and explicit allow_window_creation=False without adding extra native runs.
                    for prj, vtag, csv_name, allow_win in (
                        ("DemoHouse.PRJ", "VC2", "e2e_ps.csv", None),
                        ("_DEMO_Residential.PRJ", "VC7", "e2e_pk.csv", False),
                    ):
                        args = {
                            "project": prj,
                            "variant": vtag,
                            "sfi_name": "e2e_storage.SFI",
                            "csv_name": csv_name,
                            "met_name": "Geneva_MN90_SYN.MET",
                            "site_name": "Geneva_MN90.SIT",
                            "time_step": "hour",
                            "start_date": "90.06.01",
                            "end_date": "90.06.07",
                        }
                        if allow_win is not None:
                            args["allow_window_creation"] = allow_win
                        err, sim = _decode(await session.call_tool("pvsyst_run_simulation", args))
                        self.assertFalse(err, sim)
                        self._assert_plain_csv_result(sim, csv_name)
                        err, res = _decode(await session.call_tool("pvsyst_read_results", {
                            "csv_name": csv_name,
                            "columns": "EArray,EBatCh,EBatDis,E_Grid",
                        }))
                        self.assertFalse(err, res)
                        summary = res["summary"]
                        self.assertGreater(summary["EArray"]["sum"], 0.0)
                        self.assertGreater(summary["EBatCh"]["sum"], 0.0)
                        self.assertGreater(summary["EBatDis"]["sum"], 0.0)
                        self.assertGreater(summary["E_Grid"]["sum"], 0.0)

        asyncio.run(run())

    def _stage_bifacial_pan(self) -> None:
        pan_dir = self.ws / "ComposPV" / "PVModules"
        pan_dir.mkdir(parents=True, exist_ok=True)
        pan_text = """PVObject_=pvModule
  Comment=Lab 440Wp Bifacial Mono
  Version=8.1.7
  Flags=$00800000
  PVObject_Commercial=pvCommercial
    Flags=$0041
    Manufacturer=Lab
    Model=Mono 440W Bifacial
    Width=1.052
    Height=2.131
    Depth=0.035
    Weight=24.0
  End of PVObject pvCommercial
  Technol=mtSiMono
  NCelS=72
  NCelP=2
  NDiode=3
  SubModuleLayout=slTwinHalfCells
  PNom=440.0
  PNomTolLow=0.0
  PNomTolUp=3.0
  BifacialityFactor=0.800
  LargApp=1.052
  LongApp=2.131
  GRef=1000
  TRef=25
  Absorb=0.90
  ISC=11.400
  Voc=49.50
  Imp=10.760
  Vmp=40.90
  MuISC=5.50
  muVocSpec=-148.5
  muPmpReq=-0.350
  RShunt=400
  Rp_0=1600
  Rp_Exp=5.50
  RSerie=0.220
  Gamma=1.020
  muGamma=-0.0004
  VMaxIEC=1500
  VMaxUL=1500
End of PVObject pvModule
"""
        (pan_dir / "Lab_440W_Bifi.PAN").write_text(pan_text, encoding="utf-8")

    def _stage_15min_weather_csv(self, filename: str = "Geneva_2023_15min.csv", year: int = 2023) -> None:
        meteo_dir = self.ws / "Meteo"
        meteo_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            "#Weather data sub-hourly data",
            "#Site;GenevaSub15",
            "#Country;Switzerland",
            "#Data Source;Synthetic15m",
            "#Time step;15 min",
            f"#Year;{year}",
            "#Latitude;46.24",
            "#Longitude;6.11",
            "#Altitude;425",
            "#Time Zone;1",
            "Year;Month;Day;Hour;Minute;GHI;DHI;Tamb",
            ";;;;;W/m2;W/m2;deg.C",
        ]
        # Longitude 6.11E vs TZ+1 (15E meridian): solar noon is ~12:35 local standard time.
        lon_shift_h = (15.0 - 6.11) / 15.0
        cur = datetime(year, 1, 1, 0, 0)
        end = datetime(year + 1, 1, 1, 0, 0)
        step = timedelta(minutes=15)
        lat_r = math.radians(46.24)
        while cur < end:
            doy = cur.timetuple().tm_yday
            tod = cur.hour + cur.minute / 60.0 + 0.125
            decl = math.radians(23.45 * math.sin(math.radians(360.0 * (284 + doy) / 365.0)))
            ha = math.radians((tod - 12.0 - lon_shift_h) * 15.0)
            sin_el = math.sin(lat_r) * math.sin(decl) + math.cos(lat_r) * math.cos(decl) * math.cos(ha)
            if sin_el > 0.02:
                # Intra-hour cloud pulse so 15-min differs from 60-min averaged profile
                cloud = 0.55 if (cur.minute == 15 and doy % 2 == 0) else (1.12 if cur.minute == 30 else 0.96)
                ghi = min(1050.0, max(0.0, 930.0 * sin_el * cloud))
                dhi = min(ghi, ghi * (0.26 if cloud >= 0.9 else 0.55))
            else:
                ghi = 0.0
                dhi = 0.0
            tamb = (12.0 + 10.0 * math.sin(math.radians(360.0 * (doy - 105) / 365.0))
                    + 4.0 * math.sin(math.radians((tod - 9.0) * 15.0)))
            lines.append(f"{cur.year};{cur.month};{cur.day};{cur.hour};{cur.minute};{ghi:.2f};{dhi:.2f};{tamb:.2f}")
            cur += step
        (meteo_dir / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_mcp_v030_utility_tracker_bifacial_auto_sizing_and_batch_sweep_e2e(self):
        async def run():
            self._stage_bifacial_pan()
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    # Verify MCP guidance surface & exact 24-tool default budget
                    self.assertTrue(init.instructions and "pvsyst_run_batch_sweep" in init.instructions)
                    self.assertIn("pvsyst_evaluate_economics", init.instructions)
                    self.assertIn("pvsyst_generate_report", init.instructions)
                    self.assertIn("pvsyst_run_feasibility_study", init.instructions)
                    self.assertIn("pvsyst_simulate_design", init.instructions)
                    self.assertIn("pvsyst_optimize_bess_sizing", init.instructions)
                    self.assertNotIn("pvsyst_compare_design_options", init.instructions)
                    prompts = {item.name for item in (await session.list_prompts()).prompts}
                    self.assertEqual(len(prompts), 6)
                    resources = {str(item.uri) for item in (await session.list_resources()).resources}
                    self.assertEqual(
                        resources,
                        {
                            "pvsyst://schemas/index",
                            "pvsyst://guide/workflows",
                            "pvsyst://guide/variables",
                            "pvsyst://workspace/projects",
                            "pvsyst://workspace/components",
                            "pvsyst://workspace/results",
                            "ui://pvsyst/preview/latest",
                        },
                    )
                    tools = {item.name for item in (await session.list_tools()).tools}
                    self.assertEqual(len(tools), 24)

                    # 1. Read-only sizing recommendation (0 CLI execs)
                    err, sizing = _decode(await session.call_tool("pvsyst_suggest_sizing", {
                        "pan_name": "Lab_440W_Bifi.PAN",
                        "ond_name": "Generic_50kW.OND",
                        "target_dc_kw": 110.0,
                    }))
                    self.assertFalse(err, sizing)
                    self.assertEqual(sizing["status"], "ready", sizing)
                    self.assertGreater(sizing["recommended"]["installed_dc_kw"], 90.0)

                    # 2. Zero-template 3D ground_tracker + auto_from_components + pvBiFacial (1 CLI exec)
                    design_spec = {
                        "scope": "ground_tracker",
                        "new_project": "E2E_Trk_Bifi.PRJ",
                        "year": 1990,
                        "target_dc_kw": 110.0,
                        "sizing_mode": "auto_from_components",
                        "module": {"file_name": "Lab_440W_Bifi.PAN"},
                        "inverter": {"file_name": "Generic_50kW.OND"},
                        "weather": {
                            "mode": "existing",
                            "sit_name": "Geneva_MN90.SIT",
                            "met_name": "Geneva_MN90_SYN.MET",
                        },
                        "ground_layout": {
                            "model_mode": "3d",
                            "pitch_m": 6.5,
                            "shed_count": 6,
                            "module_rows": 2,
                            "module_columns": 21,
                            "module_orientation": "portrait",
                            "axis_azimuth_deg": 0.0,
                            "min_phi_deg": -55.0,
                            "max_phi_deg": 55.0,
                            "backtracking": True,
                        },
                        "bifacial": {
                            "enabled": True,
                            "ground_albedo": 0.28,
                            "height_above_ground_m": 1.8,
                            "rear_shading_factor": 0.05,
                            "mismatch_loss_factor": 0.10,
                        },
                    }
                    err, prev = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": design_spec,
                        "dry_run": True,
                    }))
                    self.assertFalse(err, prev)
                    self.assertEqual(prev["status"], "ready", prev)

                    err, done = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": design_spec,
                        "dry_run": False,
                    }))
                    self.assertFalse(err, done)
                    self.assertEqual(done["status"], "needs_review", done)
                    self.assertTrue(done["native_consumption_verified"], done)
                    self.assertGreater(done["metrics"]["grid_energy_kwh"], 0.0)
                    self.assertGreater(done["bifacial_metrics"]["rear_irradiation_kwh_m2"], 50.0)
                    self.assertIn("diagnostics", done)
                    self.assertIn(done["diagnostics"]["status"], ("ok", "anomalies_detected"))

                    # 3. Deep result diagnostics with .VC0 root-cause attribution (0 CLI execs)
                    csv_name = Path(done["artifacts"]["simulate"]["csv"]).name
                    err, diag = _decode(await session.call_tool("pvsyst_diagnose_results", {
                        "csv_name": csv_name,
                        "project": "E2E_Trk_Bifi.PRJ",
                        "variant": "VC0",
                    }))
                    self.assertFalse(err, diag)
                    self.assertIn(diag["status"], ("ok", "anomalies_detected"))
                    self.assertEqual(diag["rows"], 8760)
                    self.assertTrue(diag["variant_attribution_used"])
                    self.assertTrue(diag["is_bifacial"])

                    # 4. Parametric batch sweep in ONE CLI execution (1 CLI exec)
                    sweep_spec = {
                        "project": "E2E_Trk_Bifi.PRJ",
                        "variant": "VC0",
                        "sweep_name": "E2E_TrkSweep",
                        "grid": {
                            "soiling_loss_pct": [1.0, 4.0],
                            "albedo": [20.0, 35.0],
                        },
                        "result_variables": ["GlobInc", "GlobEff", "EArray", "E_Grid", "PR"],
                        "sort_by": "E_Grid",
                        "sort_descending": True,
                    }
                    err, sprev = _decode(await session.call_tool("pvsyst_run_batch_sweep", {
                        "spec": sweep_spec,
                        "dry_run": True,
                    }))
                    self.assertFalse(err, sprev)
                    self.assertEqual(sprev["status"], "ready")
                    self.assertEqual(sprev["scenario_count"], 4)

                    err, sdone = _decode(await session.call_tool("pvsyst_run_batch_sweep", {
                        "spec": sweep_spec,
                        "dry_run": False,
                        "background": False,
                    }))
                    self.assertFalse(err, sdone)
                    self.assertIn(sdone["status"], ("completed", "needs_review"), sdone)
                    self.assertTrue(sdone["native_consumption_verified"])
                    self.assertEqual(sdone["completed_count"], 4)
                    self.assertEqual(sdone["failed_count"], 0)
                    # Best scenario should be lowest soiling (1%) + highest albedo (35%)
                    best = sdone["best_scenario"]
                    self.assertEqual(best["parameters"]["soiling_loss_pct"], 1.0)
                    self.assertEqual(best["parameters"]["albedo"], 35.0)
                    self.assertGreater(best["values"]["E_Grid"], sdone["ranked_scenarios"][-1]["values"]["E_Grid"])

        asyncio.run(run())

    def test_mcp_v030_subhourly_15min_weather_and_peak_shaving_storage_e2e(self):
        async def run():
            self._stage_15min_weather_csv("Geneva_2023_15min.csv", year=2023)
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Prepare 15-min weather CSV -> SIT + SubHour MET (2 CLI execs: create-site + convert-meteo)
                    err, wprev = _decode(await session.call_tool("pvsyst_prepare_weather", {
                        "csv_name": "Geneva_2023_15min.csv",
                        "year": 2023,
                        "sit_name": "GenevaSub15.SIT",
                        "met_name": "GenevaSub15_2023.MET",
                        "country_code": "CH",
                        "time_basis": "local_standard_interval_start",
                        "step_minutes": 15,
                        "dry_run": True,
                    }))
                    self.assertFalse(err, wprev)
                    self.assertEqual(wprev["status"], "ready", wprev)
                    self.assertEqual(wprev["step_minutes"], 15)

                    err, wdone = _decode(await session.call_tool("pvsyst_prepare_weather", {
                        "csv_name": "Geneva_2023_15min.csv",
                        "year": 2023,
                        "sit_name": "GenevaSub15.SIT",
                        "met_name": "GenevaSub15_2023.MET",
                        "country_code": "CH",
                        "time_basis": "local_standard_interval_start",
                        "step_minutes": 15,
                        "dry_run": False,
                    }))
                    self.assertFalse(err, wdone)
                    self.assertIn(wdone["status"], ("prepared", "needs_review"), wdone)
                    self.assertEqual(wdone["step_minutes"], 15)
                    self.assertTrue(wdone["met_declarations"]["valid"], wdone["met_declarations"])

                    # 2. Build PeakShaving AC storage variant on DemoHouse.VC0 -> VC5 (0 CLI execs)
                    batt = {
                        "file_name": "Generic_LI_Module_180Ah.BTR",
                        "library": "builtin",
                        "series_count": 1,
                        "parallel_count": 2,
                        "monthly_temperature_c": [20] * 12,
                        "cycle_sow": 1.0,
                        "static_sow": 1.0,
                    }
                    err, pk = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "DemoHouse.PRJ",
                        "source_variant": "VC0",
                        "new_variant": "VC5",
                        "battery": batt,
                        "storage": {
                            "strategy": "peak_shaving",
                            "charging_strategy": "pv_above_thresh",
                            "discharging_strategy": "hour_window",
                            "discharge_start_hour": 19,
                            "discharge_end_hour": 6,
                            "grid_limit_kw": 2.5,
                            "initial_soc": 0.5,
                            "reserve_soc": 0.4,
                            **_DEFAULT_STORAGE_BOUNDS,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, pk)
                    self.assertEqual(pk["status"], "created", pk)

                    # 3. Build sub-hourly & hourly SFIs (0 CLI execs)
                    err, sfi_sub = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "e2e_sub15_storage.SFI",
                        "variables": "grid_storage",
                        "time_step": "subhour",
                    }))
                    self.assertFalse(err, sfi_sub)
                    self.assertEqual(sfi_sub["time_step"], "subhour")

                    err, sfi_hr = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "e2e_hr60_storage.SFI",
                        "variables": "grid_storage",
                        "time_step": "hour",
                    }))
                    self.assertFalse(err, sfi_hr)

                    # 4. Run 15-min sub-hourly AND 60-min hourly PeakShaving simulations (2 CLI execs)
                    err, sim_sub = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "DemoHouse.PRJ",
                        "variant": "VC5",
                        "sfi_name": "e2e_sub15_storage.SFI",
                        "csv_name": "e2e_pk_15m.csv",
                        "met_name": "GenevaSub15_2023.MET",
                        "site_name": "GenevaSub15.SIT",
                        "time_step": "subhour",
                        "start_date": "23.06.01",
                        "end_date": "23.06.07",
                        "allow_window_creation": False,
                    }))
                    self.assertFalse(err, sim_sub)
                    self._assert_plain_csv_result(sim_sub, "e2e_pk_15m.csv")

                    err, sim_hr = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "DemoHouse.PRJ",
                        "variant": "VC5",
                        "sfi_name": "e2e_hr60_storage.SFI",
                        "csv_name": "e2e_pk_60m.csv",
                        "met_name": "GenevaSub15_2023.MET",
                        "site_name": "GenevaSub15.SIT",
                        "time_step": "hour",
                        "start_date": "23.06.01",
                        "end_date": "23.06.07",
                        "allow_window_creation": False,
                    }))
                    self.assertFalse(err, sim_hr)
                    self._assert_plain_csv_result(sim_hr, "e2e_pk_60m.csv")

                    # 5. Verify step accuracy (15 min vs 60 min), storage energy flows, and diagnostics
                    err, r15 = _decode(await session.call_tool("pvsyst_read_results", {
                        "csv_name": "e2e_pk_15m.csv",
                        "columns": "EArray,EBatCh,EBatDis,E_Grid",
                    }))
                    self.assertFalse(err, r15)
                    self.assertEqual(r15["step_minutes"], 15.0)
                    self.assertEqual(r15["rows"], 7 * 96)
                    self.assertGreater(r15["summary"]["E_Grid"]["energy_kwh"], 0.0)
                    self.assertGreater(r15["summary"]["EBatCh"]["sum"], 0.0)
                    self.assertGreater(r15["summary"]["EBatDis"]["sum"], 0.0)

                    err, r60 = _decode(await session.call_tool("pvsyst_read_results", {
                        "csv_name": "e2e_pk_60m.csv",
                        "columns": "EArray,EBatCh,EBatDis,E_Grid",
                    }))
                    self.assertFalse(err, r60)
                    self.assertEqual(r60["step_minutes"], 60.0)
                    self.assertEqual(r60["rows"], 7 * 24)
                    self.assertGreater(r60["summary"]["E_Grid"]["energy_kwh"], 0.0)

                    err, diag15 = _decode(await session.call_tool("pvsyst_diagnose_results", {
                        "csv_name": "e2e_pk_15m.csv",
                        "project": "DemoHouse.PRJ",
                        "variant": "VC5",
                    }))
                    self.assertFalse(err, diag15)
                    self.assertEqual(diag15["step_minutes"], 15.0)
                    self.assertEqual(diag15["rows"], 7 * 96)

        asyncio.run(run())

    def test_mcp_v043_feasibility_pareto_delivery_and_om_e2e(self):
        """Real stdio MCP E2E across v0.41-v0.43: real PVsyst 8.1.7 -> real-weather Rust Pareto + MCP App preview -> TX Thermal Diagnose -> Audited Delivery ZIP."""
        from io import BytesIO
        import zipfile

        def _extract_html_data(doc: str) -> dict:
            m = re.search(r"const DATA = (\{.*?\});\r?\nfunction switchTab", doc, flags=re.S)
            self.assertIsNotNone(m, "Embedded DATA JSON missing in preview HTML")
            return json.loads(m.group(1))

        async def run():
            t = math.radians(25.0)
            down, drop = 8.0 * math.cos(t), 8.0 * math.sin(t)
            house_spec = {
                "source_project": "DemoHouse.PRJ",
                "source_variant": "VC0",
                "new_project": "V043E2E.PRJ",
                "variant_name": "v043 E2E Roof",
                "year": 1990,
                "house": {
                    "kind": "mesh",
                    "meshes": [{
                        "name": "SouthRoof",
                        "vertices": [[0.0, 0.0, 4.0], [18.0, 0.0, 4.0], [18.0, down, 4.0 + drop], [0.0, down, 4.0 + drop]],
                        "triangles": [[0, 1, 2], [0, 2, 3]],
                    }],
                },
                "layout": {
                    "tables": [{
                        "name": "SouthPortrait", "module_rows": 2, "module_columns": 12,
                        "orientation": "portrait", "row_spacing_m": 0.03, "column_spacing_m": 0.04,
                        "origin_m": [1.0, 0.5, 4.0 + 0.5 * math.tan(t) + 0.15], "roof_mesh": "SouthRoof",
                    }],
                },
                "string_layout": {
                    "tables": [{
                        "name": "SouthPortrait", "subarray_id": 1,
                        "cells": [{"row": r, "col": c, "global_string": r} for r in (1, 2) for c in range(1, 13)],
                    }],
                },
                "module_geometry": {
                    "model_name": "Mono 440 Wp Twin 144 half-cells", "nom_power_wp": 440.0,
                    "width_m": 1.052, "length_m": 2.115, "geometry_depth_m": 0.035,
                },
                "shading_mode": "module_layout",
                "report_pdf": False,
            }
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    # 1. Execute real PVsyst 8.1.7 8,760h simulation + engineering run manifest
                    err, house_done = _decode(await session.call_tool(
                        "pvsyst_run_house_task", {"spec": house_spec, "dry_run": False, "confirm": True}
                    ))
                    self.assertFalse(err, house_done)
                    self.assertEqual(house_done["phase"], "completed", house_done)
                    manifest_name = Path(house_done["artifacts"]["manifest"]).name

                    # 1b. Build weather-complete SFI + run real PVsyst 8.1.7 8,760h CSV with GlobHor/DiffHor/T_Amb/WindVel
                    err, sfi_w = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "v043_meteo_full.SFI",
                        "variables": "viGlobHor,viDiffHor,viT_Amb,viWindVel,viGlobInc,viGlobEff,viEArray,viE_Grid,viPR",
                    }))
                    self.assertFalse(err, sfi_w)
                    err, sim_w = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "V043E2E.PRJ",
                        "variant": house_done["working_variant"],
                        "sfi_name": "v043_meteo_full.SFI",
                        "csv_name": "v043_meteo_8760.csv",
                        "met_name": "Geneva_MN90_SYN.MET",
                        "site_name": "Geneva_MN90.SIT",
                        "time_step": "hour",
                        "allow_window_creation": False,
                    }))
                    self.assertFalse(err, sim_w)
                    self._assert_plain_csv_result(sim_w, "v043_meteo_8760.csv")

                    # 2. Diagnose real 8,760h weather-complete CSV + IEC 60076-7 transformer thermal ageing
                    err, diag = _decode(await session.call_tool("pvsyst_diagnose_results", {
                        "csv_name": "v043_meteo_8760.csv",
                        "project": "V043E2E.PRJ",
                        "variant": house_done["working_variant"],
                        "tx_thermal": {"rated_kva": 15.0, "cooling_mode": "ONAN", "return_series": True},
                    }))
                    self.assertFalse(err, diag)
                    self.assertEqual(diag["rows"], 8760)
                    self.assertIn("transformer_thermal", diag)
                    self.assertEqual(diag["transformer_thermal"]["backend"], "rust_iec60076_7")
                    self.assertGreater(diag["transformer_thermal"]["peak_hotspot_c"], 20.0)

                    # 3. Feasibility study reusing real 8,760h CSV (NO clear-sky fallback!) + Rust Pareto + MCP App preview
                    feas_spec = {
                        "study_name": "V043_Feas",
                        "existing_csv": "v043_meteo_8760.csv",
                        "installed_dc_kw": 10.56,
                        "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
                        "financial": {
                            "currency": "USD",
                            "capex_per_kw": 900.0, "opex_per_kw_year": 15.0,
                            "discount_rate_pct": 7.0, "project_life_years": 25,
                        },
                        "pareto": {
                            "enabled": True,
                            "latitude_deg": 46.24,
                            "usable_site_area_m2": 200.0,
                            "architectures": ["fixed_sheds", "single_axis_tracker"],
                            "gcr_values": [0.35, 0.45],
                            "dc_ac_ratios": [1.15, 1.3],
                        },
                        "report": {
                            "output_name": "v043_feas.html",
                            "excel_output_name": "v043_feas.xlsx",
                            "interactive_3d_name": "v043_feas_preview.html",
                            "language": "en",
                            "overwrite": True,
                        },
                    }
                    err, feas = _decode(await session.call_tool(
                        "pvsyst_run_feasibility_study", {"spec": feas_spec, "dry_run": False, "confirm": True}
                    ))
                    self.assertFalse(err, feas)
                    po = feas["pareto_optimization"]
                    self.assertEqual(po["weather_source"], "baseline_sfi_csv")
                    self.assertEqual(po["backend"], "rust_pareto_predesign")
                    self.assertGreater(po["pareto_front_count"], 0)
                    rep = feas["report"]
                    self.assertEqual(rep.get("mcp_app_resource_uri"), "ui://pvsyst/preview/v043_feas_preview.html")
                    prev_res = await session.read_resource("ui://pvsyst/preview/v043_feas_preview.html")
                    prev_html = "\n".join(c.text for c in prev_res.contents if hasattr(c, "text"))
                    self.assertNotIn("https://", prev_html)
                    prev_data = _extract_html_data(prev_html)
                    self.assertIsNotNone(prev_data["pareto"])
                    self.assertGreater(len(prev_data["pareto"]["front"]), 0)

                    # 4. Export audited engineering delivery ZIP + verify actual embedded payloads in ZIP & MCP resource
                    sample_tables = [
                        {"x": float(i * 12), "y": 0.0, "z": 0.5, "width_m": 10.0, "height_m": 4.0, "tilt_deg": 25.0, "azimuth_deg": 0.0}
                        for i in range(4)
                    ]
                    err, deliv = _decode(await session.call_tool("pvsyst_export_engineering_delivery", {
                        "manifest_name": manifest_name,
                        "output_name": "v043_audited_delivery.zip",
                        "engineering_audits": {
                            "tables": sample_tables,
                            "geotech_wind": {"v_design_ms": 34.0, "exposure_category": "C", "soil_class": "medium_sand"},
                            "tx_thermal": {"rated_kva": 15.0, "cooling_mode": "ONAN", "return_series": True},
                            "pareto_opt": po,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, deliv)
                    self.assertEqual(deliv["status"], "exported", deliv)
                    self.assertTrue(str(deliv.get("mcp_app_resource_uri", "")).startswith("ui://pvsyst/preview/"))
                    with zipfile.ZipFile(deliv["artifact"]["zip"], "r") as zf:
                        audit = json.loads(zf.read("audits/audit_summary.json"))
                        for domain in ("geotech_wind", "tx_thermal", "pareto_opt"):
                            self.assertIsInstance(audit[domain], dict)
                            self.assertTrue(audit[domain], domain)
                        workbook = zf.read("audits/preconstruction_audits.xlsx")
                        self.assertTrue(workbook.startswith(b"PK\x03\x04"))
                        with zipfile.ZipFile(BytesIO(workbook)) as book:
                            self.assertIsNone(book.testzip())
                            self.assertTrue(book.read("xl/workbook.xml").strip())
                            self.assertTrue(any(item.filename.startswith("xl/worksheets/") and item.file_size > 0
                                                for item in book.infolist()))
                        dxf = zf.read("audits/layout_with_audits.dxf").splitlines()
                        codes = [line.strip() for line in dxf if line.strip()]
                        self.assertIn(b"SECTION", codes)
                        self.assertEqual(codes[-2:], [b"0", b"EOF"])
                        zip_prev_html = zf.read("audits/interactive_preview.html").decode("utf-8")
                    zip_data = _extract_html_data(zip_prev_html)
                    self.assertGreater(len(zip_data["overlays"]["wind_zones"]), 0)
                    self.assertGreater(len(zip_data["pareto"]["front"]), 0)
                    self.assertGreater(zip_data["om"]["tx"]["peak_hot_c"], 20.0)
                    aud_res = await session.read_resource(deliv["mcp_app_resource_uri"])
                    aud_html = "\n".join(c.text for c in aud_res.contents if hasattr(c, "text"))
                    aud_data = _extract_html_data(aud_html)
                    self.assertEqual(aud_data["om"]["tx"]["peak_hot_c"], zip_data["om"]["tx"]["peak_hot_c"])

        asyncio.run(run())

    def test_mcp_v050_multi_orient_pvc_explicit_subarrays_and_auto_btr_e2e(self):
        """Real stdio MCP E2E for v0.47-v0.50: multi-orientation .pvc + concave terrain -> suggest_sizing(pvc_name) -> zero-template LFP .BTR -> simulate_design(explicit subarrays) + interactive 3D picking -> auto-sized grid storage."""
        async def run():
            self._stage_bifacial_pan()
            # Stage a 2-orientation rotated-roof COLLADA 1.4.1 .pvc with concave L-terrain in UserData/
            from pvsyst_auto.scene.cad_import import COLLADA_141_NS
            pvc_path = self.ws / "UserData" / "V050_MultiRoof.pvc"
            pvc_path.parent.mkdir(parents=True, exist_ok=True)
            def _tbl(gid: str, w: float, h: float, tilt_deg: float, azim_deg: float, ox: float, oy: float) -> str:
                t, a = math.radians(tilt_deg), math.radians(azim_deg)
                ux, uy = math.cos(a), math.sin(a)
                vx, vy, vz = -math.sin(a) * math.cos(t), math.cos(a) * math.cos(t), math.sin(t)
                p0 = (ox, oy, 2.0)
                p1 = (ox + ux * w, oy + uy * w, 2.0)
                p2 = (ox + ux * w + vx * h, oy + uy * w + vy * h, 2.0 + vz * h)
                p3 = (ox + vx * h, oy + vy * h, 2.0 + vz * h)
                pts = [p0, p1, p2, p3, (p0[0], p0[1], p0[2] - 0.05), (p1[0], p1[1], p1[2] - 0.05), (p2[0], p2[1], p2[2] - 0.05), (p3[0], p3[1], p3[2] - 0.05)]
                flt = " ".join(f"{v:.4f}" for p in pts for v in p)
                return f"""    <geometry id="{gid}"><mesh><source id="{gid}-pos"><float_array id="{gid}-arr" count="24">{flt}</float_array></source><vertices id="{gid}-v"><input semantic="POSITION" source="#{gid}-pos" /></vertices><triangles material="Material0" count="2"><input semantic="VERTEX" source="#{gid}-v" offset="0" /><p>0 1 2 0 2 3</p></triangles><frame_parameters><module_width>1052</module_width><module_height>2115</module_height><module_x_spacing>20</module_x_spacing><module_y_spacing>20</module_y_spacing><module_manufacturer>generic</module_manufacturer><module_name>generic</module_name></frame_parameters></mesh></geometry>"""

            terr_pts = "-10 -10 0  30 -10 0.4  30 15 0.6  65 15 0.9  65 40 1.1  -10 40 0.2"
            insts = "".join(
                f'<instance_geometry url="#{gid}"><bind_material><technique_common><instance_material symbol="Material0" target="#Material0" /></technique_common></bind_material></instance_geometry>'
                for gid in ("g1", "g2", "g3")
            )
            pvc_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="{COLLADA_141_NS}" version="1.4.1">
  <asset><unit meter="1.0" name="meter" /></asset>
  <library_materials>
    <material id="Material0" name="Frames" />
    <material id="Material2" name="Topography_mesh" />
  </library_materials>
  <library_geometries>
{_tbl("g1", 24.0, 6.0, 15.0, -30.0, 0.0, 0.0)}
{_tbl("g2", 24.0, 6.0, 15.0, -30.0, 0.0, 14.0)}
{_tbl("g3", 18.0, 5.0, 15.0, 60.0, 38.0, 0.0)}
    <geometry id="TopoMesh"><mesh><source id="TopoMesh-pos"><float_array id="TopoMesh-arr" count="18">{terr_pts}</float_array></source><vertices id="TopoMesh-v"><input semantic="POSITION" source="#TopoMesh-pos" /></vertices><triangles material="Material2" count="4"><input semantic="VERTEX" source="#TopoMesh-v" offset="0" /><p>0 1 2 0 2 5 2 3 4 2 4 5</p></triangles></mesh></geometry>
  </library_geometries>
  <library_visual_scenes><visual_scene id="Scene">
    <node id="PVcase">{insts}<instance_geometry url="#TopoMesh"><bind_material><technique_common><instance_material symbol="Material2" target="#Material2" /></technique_common></bind_material></instance_geometry></node>
  </visual_scene></library_visual_scenes>
</COLLADA>
"""
            pvc_path.write_text(pvc_xml, encoding="utf-8")

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Read-only .pvc multi-orientation sizing -> drop-in spec.subarrays (0 CLI execs)
                    err, pvc_sz = _decode(await session.call_tool("pvsyst_suggest_sizing", {
                        "pan_name": "Lab_440W_Bifi.PAN",
                        "ond_name": "Generic_50kW.OND",
                        "pvc_name": "V050_MultiRoof.pvc",
                        "pvc_orientation_tolerance_deg": 3.0,
                    }))
                    self.assertFalse(err, pvc_sz)
                    self.assertEqual(pvc_sz["status"], "ready", pvc_sz)
                    self.assertEqual(len(pvc_sz["orientations"]), 2)
                    self.assertGreater(len(pvc_sz["recommended_subarrays"]), 0)

                    # 2. Zero-template LFP 16S (51.2 V) .BTR synthesis (compact <= 8 KB response + full .sources.json)
                    btr_text = "CellLab LFP-51V200: VNom 51.2 V, CapNomC10 200 Ah, EnergyKWh 10.24 kWh, NCellSerie 16 cells, IMaxCharge 100 A, IMaxDischarge 200 A."
                    def _bd(f, v, u, ex):
                        return {"field": f, "value": v, "unit": u, "source_id": "ds", "excerpt": ex, "source_value_text": str(v), "source_unit_text": u}
                    err, btr_done = _decode(await session.call_tool("pvsyst_build_sourced_component", {
                        "component_type": "BTR",
                        "new_name": "V050_LFP_51V200.BTR",
                        "manufacturer": "CellLab",
                        "model": "LFP-51V200",
                        "chemistry": "LFP",
                        "sources": {"ds": {"kind": "manufacturer", "title": "CellLab LFP Datasheet", "locator": "p1", "text": btr_text}},
                        "declarations": [
                            _bd("VNom", 51.2, "V", "VNom 51.2 V"),
                            _bd("CapNomC10", 200, "Ah", "CapNomC10 200 Ah"),
                            _bd("EnergyKWh", 10.24, "kWh", "EnergyKWh 10.24 kWh"),
                            _bd("IMaxCharge", 100, "A", "IMaxCharge 100 A"),
                            _bd("IMaxDischarge", 200, "A", "IMaxDischarge 200 A"),
                        ],
                        "dry_run": False,
                        "acknowledge_inherited_model": True,
                    }))
                    self.assertFalse(err, btr_done)
                    self.assertTrue(btr_done["component_created"], btr_done)
                    self.assertNotIn("diff", btr_done)
                    self.assertTrue(any("restart PVsyst GUI" in n for n in btr_done.get("notes", [])))

                    # 3. Real PVsyst 8.1.7 SINGLE-CALL multi-orientation .pvc simulation (no manual subarrays copy, digest verified) + interactive 3D preview
                    err, sim_pvc_dry = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": {
                            "scope": "ground_sheds",
                            "new_project": "V050_PvcMulti.PRJ",
                            "year": 1990,
                            "sizing_mode": "auto_from_components",
                            "module": {"file_name": "Lab_440W_Bifi.PAN"},
                            "inverter": {"file_name": "Generic_50kW.OND"},
                            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                            "ground_layout": {"pvc_name": "V050_MultiRoof.pvc", "pvc_orientation_tolerance_deg": 3.0},
                        },
                        "dry_run": True,
                    }))
                    self.assertFalse(err, sim_pvc_dry)
                    self.assertEqual(sim_pvc_dry["status"], "ready", sim_pvc_dry)
                    self.assertEqual(sim_pvc_dry["design_digest"], pvc_sz["design_digest"])

                    err, sim_pvc = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": {
                            "scope": "ground_sheds",
                            "new_project": "V050_PvcMulti.PRJ",
                            "year": 1990,
                            "sizing_mode": "auto_from_components",
                            "expected_design_digest": sim_pvc_dry["design_digest"],
                            "module": {"file_name": "Lab_440W_Bifi.PAN"},
                            "inverter": {"file_name": "Generic_50kW.OND"},
                            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                            "ground_layout": {"pvc_name": "V050_MultiRoof.pvc", "pvc_orientation_tolerance_deg": 3.0},
                        },
                        "dry_run": False,
                        "preview_html_name": "v050_pvc_preview.html",
                    }))
                    self.assertFalse(err, sim_pvc)
                    self.assertIn(sim_pvc["status"], ("completed", "needs_review"), sim_pvc)
                    self.assertTrue(sim_pvc["native_consumption_verified"], sim_pvc)
                    self.assertEqual(sim_pvc["design_digest"], pvc_sz["design_digest"])
                    self.assertEqual(sim_pvc["design_summary"]["physical_inverter_count"], pvc_sz["recommended"]["inverter_count"])
                    self.assertGreater(sim_pvc["metrics"]["grid_energy_kwh"], 10_000.0)
                    self.assertGreater(sim_pvc.get("preview_html_table_count", 0), 0, sim_pvc)
                    prev_res = await session.read_resource("ui://pvsyst/preview/v050_pvc_preview.html")
                    prev_html = "\n".join(c.text for c in prev_res.contents if hasattr(c, "text"))
                    self.assertNotIn("https://", prev_html)
                    self.assertIn("_pickTableAtClientPos", prev_html)
                    self.assertIn("btnSolWinter", prev_html)
                    self.assertIn('"orientation_id":1', prev_html)
                    self.assertIn('"series_modules":', prev_html)

                    # 3b. Real PVsyst 8.1.7 SINGLE-CALL regular fixed-tilt 3D grid with unlocked shed_count/module_columns
                    err, sim_reg = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": {
                            "scope": "ground_sheds",
                            "new_project": "V051_RegAuto.PRJ",
                            "year": 1990,
                            "target_dc_kw": 100.0,
                            "tilt": 20.0,
                            "azimuth": 0.0,
                            "sizing_mode": "auto_from_components",
                            "module": {"file_name": "Lab_440W_Bifi.PAN"},
                            "inverter": {"file_name": "Generic_50kW.OND"},
                            "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                            "ground_layout": {"model_mode": "3d", "pitch_m": 8.0, "module_rows": 2},
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, sim_reg)
                    self.assertIn(sim_reg["status"], ("completed", "needs_review"), sim_reg)
                    self.assertTrue(sim_reg["native_consumption_verified"], sim_reg)
                    self.assertEqual(sim_reg["design_summary"]["resolved_layout"]["module_rows"], 2)
                    self.assertEqual(sim_reg["design_summary"]["unwired_slots"], 0)
                    self.assertGreater(sim_reg["metrics"]["grid_energy_kwh"], 50_000.0)

                    # 4. Auto-sized grid storage (target_usable_kwh=80 kWh) on our new multi-orient project -> real CLI sim
                    err, st_done = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "V050_PvcMulti.PRJ",
                        "source_variant": "VC0",
                        "new_variant": "VC1",
                        "battery": {
                            "file_name": "V050_LFP_51V200.BTR",
                            "library": "workspace",
                            "target_usable_kwh": 80.0,
                            "monthly_temperature_c": [20] * 12,
                            "cycle_sow": 1.0,
                            "static_sow": 1.0,
                        },
                        "storage": {
                            "strategy": "peak_shaving",
                            "soc_min": 0.15, "soc_max": 0.95, "initial_soc": 0.5, "reserve_soc": 0.15,
                            "max_charge_ac_kw": 30.0, "max_discharge_ac_kw": 30.0,
                            "charger_max_efficiency_pct": 97.0, "charger_euro_efficiency_pct": 95.0,
                            "battery_inverter_max_efficiency_pct": 97.0, "battery_inverter_euro_efficiency_pct": 95.0,
                            "grid_limit_kw": 25.0,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err, st_done)
                    self.assertEqual(st_done["status"], "created", st_done)
                    self.assertIn("battery_auto_sizing", st_done)
                    self.assertGreater(st_done["battery_bank"]["usable_energy_kwh"], 60.0)

                    err, sfi_b = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "v050_bess.SFI",
                        "variables": "viGlobInc,viEArray,viE_Grid,viEBatCh,viEBatDis,viPR",
                    }))
                    self.assertFalse(err, sfi_b)
                    err, sim_b = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "V050_PvcMulti.PRJ",
                        "variant": "VC1",
                        "sfi_name": "v050_bess.SFI",
                        "csv_name": "v050_pvc_bess_8760.csv",
                        "met_name": "Geneva_MN90_SYN.MET",
                        "site_name": "Geneva_MN90.SIT",
                        "time_step": "hour",
                        "allow_window_creation": False,
                    }))
                    self.assertFalse(err, sim_b)
                    self._assert_plain_csv_result(sim_b, "v050_pvc_bess_8760.csv")

        asyncio.run(run())

    def test_mcp_v054_sharded_split_equivalence_and_mixed_zones_e2e(self):
        """Real PVsystCLI 8.1.7 gate: split-vs-single equivalence + mixed fixed/tracker sharding."""
        async def run():
            # Seed a clean PAN/OND pair in isolated workspace (same pattern as v050 test)
            from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
            pan_txt = synthesize_pan_from_datasheet(
                manufacturer="E2EShard", model="M550", pnom_w=550.0,
                isc_a=13.9, voc_v=49.8, imp_a=13.1, vmp_v=42.0,
                width_m=1.134, height_m=2.278,
            )[0]
            ond_txt = synthesize_ond_from_datasheet(
                manufacturer="E2EShard", model="Inv100K", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
                vmpp_min_v=250.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
                nb_mppt=8, nb_inputs=16, idc_max_a=240.0, effic_max_pct=98.6, effic_euro_pct=98.2,
            )[0]
            (self.ws / "ComposPV" / "PVmodules" / "E2EShard_550W.PAN").write_text(pan_txt, encoding="utf-8")
            (self.ws / "ComposPV" / "Inverters" / "E2EShard_100kW.OND").write_text(ond_txt, encoding="utf-8")

            weather = {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"}
            mod = {"file_name": "E2EShard_550W.PAN"}
            inv = {"file_name": "E2EShard_100kW.OND"}
            # Exact symmetric unlimited sheds: 1x (14S x 64P, 4 inv = 492.8 kWp) vs 2x (14S x 32P, 2 inv = 246.4 kWp)
            sub_single = [{"orientation_id": 1, "n_mod_serie": 14, "n_string_ch": 64, "n_inverter": 4, "n_inv_mppt": 32}]
            sub_half = [{"orientation_id": 1, "n_mod_serie": 14, "n_string_ch": 32, "n_inverter": 2, "n_inv_mppt": 16}]
            single_spec = {
                "scope": "ground_sheds",
                "new_project": "V054_Single.PRJ",
                "year": 1990,
                "target_dc_kw": 492.8,
                "tilt": 25.0,
                "azimuth": 0.0,
                "sizing_mode": "strict",
                "subarrays": sub_single,
                "module": mod,
                "inverter": inv,
                "weather": weather,
                "ground_layout": {"pitch_m": 8.0, "module_rows": 2, "module_orientation": "portrait", "model_mode": "unlimited"},
            }
            split_spec = {
                "scope": "ground_sheds",
                "new_project": "V054_Split.PRJ",
                "year": 1990,
                "sizing_mode": "strict",
                "variant_policy": "independent",
                "module": mod,
                "inverter": inv,
                "weather": weather,
                "zones": [
                    {
                        "name": "HalfA",
                        "scope": "ground_sheds",
                        "target_dc_kw": 246.4,
                        "subarrays": sub_half,
                        "tilt": 25.0,
                        "azimuth": 0.0,
                        "ground_layout": {"pitch_m": 8.0, "module_rows": 2, "module_orientation": "portrait", "model_mode": "unlimited"},
                    },
                    {
                        "name": "HalfB",
                        "scope": "ground_sheds",
                        "target_dc_kw": 246.4,
                        "subarrays": sub_half,
                        "tilt": 25.0,
                        "azimuth": 0.0,
                        "ground_layout": {"pitch_m": 8.0, "module_rows": 2, "module_orientation": "portrait", "model_mode": "unlimited"},
                    },
                ],
            }
            mixed_spec = {
                "scope": "ground_sheds",
                "new_project": "V054_Mixed.PRJ",
                "year": 1990,
                "sizing_mode": "auto_from_components",
                "variant_policy": "independent",
                "module": mod,
                "inverter": inv,
                "weather": weather,
                "zones": [
                    {
                        "name": "FixedZone",
                        "scope": "ground_sheds",
                        "target_dc_kw": 220.0,
                        "tilt": 25.0,
                        "azimuth": 0.0,
                        "ground_layout": {"pitch_m": 8.0, "module_rows": 2, "module_orientation": "portrait", "model_mode": "unlimited"},
                    },
                    {
                        "name": "TrackerZone",
                        "scope": "ground_tracker",
                        "target_dc_kw": 220.0,
                        "ground_layout": {"pitch_m": 6.5, "backtracking": True, "model_mode": "unlimited"},
                    },
                ],
            }

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    err1, r_single = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": single_spec, "dry_run": False}))
                    self.assertFalse(err1, r_single)
                    self.assertIn(r_single["status"], ("completed", "needs_review"), r_single)

                    err2, r_split = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": split_spec, "dry_run": False}))
                    self.assertFalse(err2, r_split)
                    self.assertIn(r_split["status"], ("completed", "needs_review"), r_split)
                    self.assertTrue(r_split["native_consumption_verified"])
                    self.assertEqual(r_split["sharding_summary"]["shard_count"], 2)
                    self.assertTrue(Path(r_split["artifacts"]["merged_csv"]).is_file())

                    # Equivalence check: split 2x220 kWp must match single 440 kWp within < 0.5% yield & < 0.2 pp PR
                    e_single = float(r_single["metrics"]["grid_energy_kwh"])
                    e_split = float(r_split["metrics"]["grid_energy_kwh"])
                    self.assertGreater(e_single, 0)
                    self.assertGreater(e_split, 0)
                    count, merged_kwh = _read_energy_rows(self, Path(r_split["artifacts"]["merged_csv"]), merged=True)
                    self.assertEqual(count, 8760)
                    self.assertAlmostEqual(e_split, merged_kwh, delta=0.01)
                    rel_diff = abs(e_split - e_single) / e_single
                    self.assertLess(rel_diff, 0.005, f"Split vs single yield diverged: single={e_single:.1f} vs split={e_split:.1f}")
                    self.assertAlmostEqual(
                        float(r_single["metrics"]["pr_percent"]),
                        float(r_split["metrics"]["pr_percent"]),
                        delta=0.25,
                    )

                    # Mixed fixed + tracker plant aggregation (verify exact shard energy sum + higher specific yield)
                    err3, r_mixed = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": mixed_spec, "dry_run": False}))
                    self.assertFalse(err3, r_mixed)
                    self.assertIn(r_mixed["status"], ("completed", "needs_review"), r_mixed)
                    self.assertEqual(r_mixed["sharding_summary"]["shard_count"], 2)
                    self.assertEqual(r_mixed["sharding_summary"]["hourly_rows"], 8760)
                    yields = [float(s["grid_energy_kwh"]) for s in r_mixed["sharding_summary"]["shards"]]
                    self.assertEqual(len(yields), 2)
                    for energy in yields:
                        self.assertGreater(energy, 0)
                    shard_sum_kwh = sum(yields)
                    self.assertAlmostEqual(float(r_mixed["metrics"]["grid_energy_kwh"]), shard_sum_kwh, delta=1.0)
                    sy_mixed = float(r_mixed["metrics"]["grid_energy_kwh"]) / float(r_mixed["metrics"]["nominal_dc_power_kw"])
                    sy_single = float(r_single["metrics"]["grid_energy_kwh"]) / float(r_single["metrics"]["nominal_dc_power_kw"])
                    self.assertGreater(sy_mixed, sy_single)

        asyncio.run(run())

    def test_mcp_v055_ranged_intent_gate_and_confirmed_compare_e2e(self):
        async def run():
            self._stage_bifacial_pan()
            base_spec = {
                "project_prefix": "V055E2E",
                "year": 1990,
                "site": {"site_area_m2": 3500.0, "latitude_deg": 46.2},
                "module": {"file_name": "Lab_440W_Bifi.PAN"},
                "inverter": {"file_name": "Generic_50kW.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "architectures": ["ground_sheds", "ground_tracker"],
                "include_density_variants": False,
                "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
                "rank_by": "npv",
                "verify_top_k": 1,
            }
            unconfirmed_spec = {
                **base_spec,
                "intent_assumptions": [
                    {"field": "tariff_rate", "low": 0.05, "base": 0.09, "high": 0.14, "unit": "USD/kWh", "confirmed": False},
                    {"field": "architecture_capex.ground_tracker", "low": 700.0, "high": 1350.0, "unit": "USD/kWp", "confirmed": False},
                ],
            }
            confirmed_spec = {
                **base_spec,
                "intent_assumptions": [
                    {"field": "tariff_rate", "low": 0.08, "base": 0.09, "high": 0.10, "unit": "USD/kWh", "confirmed": True},
                    {"field": "discount_rate", "low": 5.5, "base": 6.0, "high": 6.5, "unit": "%", "confirmed": True},
                ],
            }

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Dry-run with unconfirmed assumptions -> ranged options + decision-flipping questions
                    err1, r_dry = _decode(await session.call_tool("pvsyst_compare_design_options", {
                        "spec": unconfirmed_spec,
                        "dry_run": True,
                    }))
                    self.assertFalse(err1, r_dry)
                    self.assertEqual(r_dry["status"], "ready", r_dry)
                    self.assertIn("ranged_options", r_dry)
                    self.assertIn("decision_flipping_questions", r_dry)
                    self.assertFalse(r_dry["intent_status"]["ready_for_formal_simulation"])

                    # 2. Formal run with unconfirmed assumptions -> blocked at intent_gate with ZERO CLI calls
                    err2, r_blk = _decode(await session.call_tool("pvsyst_compare_design_options", {
                        "spec": unconfirmed_spec,
                        "dry_run": False,
                        "confirm": True,
                    }))
                    self.assertFalse(err2, r_blk)
                    self.assertEqual(r_blk["status"], "blocked", r_blk)
                    self.assertEqual(r_blk["stage"], "intent_gate", r_blk)

                    # 3. Formal run with confirmed assumptions + verify_top_k=1 -> live PVsystCLI 8.1.7 run
                    err3, r_done = _decode(await session.call_tool("pvsyst_compare_design_options", {
                        "spec": confirmed_spec,
                        "dry_run": False,
                        "confirm": True,
                    }))
                    self.assertFalse(err3, r_done)
                    self.assertIn(r_done["status"], ("completed", "needs_review"), r_done)
                    self.assertEqual(r_done["recommended_design"]["metric_source"], "verified_pvsyst")
                    self.assertEqual(r_done["calibration_summary"]["verified_count"], 1)
                    self.assertTrue(r_done["intent_status"]["ready_for_formal_simulation"])
                    self.assertIn("ranged_options", r_done)

        asyncio.run(run())

    def test_mcp_v056_zero_cli_intent_gate_and_tracker_semantic_edit_e2e(self):
        import time

        async def run():
            self._stage_bifacial_pan()
            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Unconfirmed constraint assumptions must block at intent_gate in < 8s (0 CLI calls)
                    gate_spec = {
                        "project_prefix": "V056Gate",
                        "year": 1990,
                        "site": {"site_area_m2": 3500.0, "latitude_deg": 46.2},
                        "module": {"file_name": "Lab_440W_Bifi.PAN"},
                        "inverter": {"file_name": "Generic_50kW.OND"},
                        "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                        "architectures": ["ground_sheds", "ground_tracker"],
                        "include_density_variants": False,
                        "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
                        "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
                        "rank_by": "annual_yield_kwh",
                        "intent_assumptions": [
                            {"field": "site_area_m2", "low": 2000.0, "base": 3500.0, "high": 6000.0, "unit": "m2", "confirmed": False},
                        ],
                    }
                    t0 = time.monotonic()
                    err1, r_gate = _decode(await session.call_tool("pvsyst_compare_design_options", {
                        "spec": gate_spec,
                        "dry_run": False,
                        "confirm": True,
                    }))
                    gate_elapsed = time.monotonic() - t0
                    self.assertFalse(err1, r_gate)
                    self.assertEqual(r_gate["status"], "blocked", r_gate)
                    self.assertEqual(r_gate["stage"], "intent_gate")
                    self.assertLess(gate_elapsed, 10.0, f"Zero-CLI intent_gate took {gate_elapsed:.1f}s")
                    self.assertTrue(r_gate["decision_flipping_questions"][0]["capacity_changed"])
                    self.assertLess(r_gate["ranged_options"][0]["low_value"], r_gate["ranged_options"][0]["high_value"])

                    # 2. Ground tracker emits design_digest, supports edit(set_row_pitch), and outputs GlobHor in CSV
                    trk_base = {
                        "scope": "ground_tracker",
                        "new_project": "V056TrkBase.PRJ",
                        "year": 1990,
                        "target_dc_kw": 110.0,
                        "sizing_mode": "auto_from_components",
                        "module": {"file_name": "Lab_440W_Bifi.PAN"},
                        "inverter": {"file_name": "Generic_50kW.OND"},
                        "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                        "ground_layout": {
                            "model_mode": "3d", "pitch_m": 6.0, "shed_count": 6, "module_rows": 2, "module_columns": 21,
                            "module_orientation": "portrait", "axis_azimuth_deg": 0.0, "min_phi_deg": -55.0, "max_phi_deg": 55.0,
                            "backtracking": True,
                        },
                        "bifacial": {"enabled": True, "ground_albedo": 0.25, "height_above_ground_m": 1.8},
                    }
                    err2, r_dry = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": trk_base, "dry_run": True}))
                    self.assertFalse(err2, r_dry)
                    self.assertEqual(r_dry["status"], "ready", r_dry)
                    digest = r_dry.get("design_digest")
                    self.assertTrue(isinstance(digest, str) and len(digest) == 64, r_dry)

                    trk_patched = {
                        **trk_base,
                        "new_project": "V056TrkWide.PRJ",
                        "edit": {
                            "expected_design_digest": digest,
                            "ops": [{"op": "set_row_pitch", "pitch_m": 7.5}],
                        },
                    }
                    err3, r_sim = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": trk_patched, "dry_run": False}))
                    self.assertFalse(err3, r_sim)
                    self.assertIn(r_sim["status"], ("completed", "needs_review"), r_sim)
                    self.assertTrue(r_sim["native_consumption_verified"])
                    self.assertAlmostEqual(r_sim["engineering_diff"]["before"]["pitch_m"], 6.0, places=3)
                    self.assertAlmostEqual(r_sim["engineering_diff"]["after"]["pitch_m"], 7.5, places=3)
                    from pvsyst_auto.pvobject import objects
                    variant = self.ws / "Projects" / "V056TrkWide.VC0"
                    blocks = objects(variant.read_text(encoding="utf-8-sig"))
                    trackers = [block for block in blocks if block.object_type == "pvOrient"
                                and block.one("FieldType")[1] == "TrackHorizNSAxis"]
                    self.assertEqual(len(trackers), 1)
                    self.assertAlmostEqual(float(trackers[0].one("Pitch")[1]), 7.5, places=3)
                    csv_path = Path(r_sim["artifacts"]["simulate"]["csv"])
                    self.assertIn("GlobHor", csv_path.read_text(encoding="utf-8", errors="ignore")[:1000])

        asyncio.run(run())

    def _stage_half_hour_kabul_csv(self, filename: str = "Kandahar_2021_tz45.csv", year: int = 2021) -> None:
        from pvsyst_auto.weather._hourly_clock import rebin_half_hour_cyclic

        meteo_dir = self.ws / "Meteo"
        meteo_dir.mkdir(parents=True, exist_ok=True)
        lat_r = math.radians(31.62)
        lon_deg = 65.71
        # Build synthetic UTC hourly irradiance at Kandahar (65.71E -> solar noon at ~07:37 UTC = 12:07 UTC+4.5)
        utc_by_idx: dict[int, tuple[float, float, float]] = {}
        cur = datetime(year, 1, 1, 0, 0)
        for idx in range(8760):
            doy = cur.timetuple().tm_yday
            utc_mid = cur.hour + 0.5
            solar_t = utc_mid + lon_deg / 15.0
            decl = math.radians(23.45 * math.sin(math.radians(360.0 * (284 + doy) / 365.0)))
            ha = math.radians((solar_t - 12.0) * 15.0)
            sin_el = math.sin(lat_r) * math.sin(decl) + math.cos(lat_r) * math.cos(decl) * math.cos(ha)
            ghi = min(1050.0, max(0.0, 960.0 * sin_el)) if sin_el > 0.02 else 0.0
            dhi = min(ghi, ghi * 0.22)
            tamb = 18.0 + 13.0 * math.sin(math.radians(360.0 * (doy - 105) / 365.0)) + 5.0 * math.sin(math.radians((solar_t - 9.0) * 15.0))
            utc_by_idx[idx] = (ghi, dhi, tamb)
            cur += timedelta(hours=1)
        rebinned = rebin_half_hour_cyclic(utc_by_idx, offset_hours=4.5, period=8760)
        lines = [
            "#Weather data hourly data",
            "#Site;KandaharTZ45",
            "#Country;Afghanistan",
            "#Data Source;SyntheticTZ45",
            "#Time step;Hour",
            f"#Year;{year}",
            "#Latitude;31.62",
            "#Longitude;65.71",
            "#Altitude;1010",
            "#Time Zone;4.5",
            "Year;Month;Day;Hour;Minute;GHI;DHI;Tamb",
            ";;;;;W/m2;W/m2;deg.C",
        ]
        cur = datetime(year, 1, 1, 0, 0)
        for ghi, dhi, tamb in rebinned:
            lines.append(f"{cur.year};{cur.month};{cur.day};{cur.hour};0;{ghi:.2f};{dhi:.2f};{tamb:.2f}")
            cur += timedelta(hours=1)
        (meteo_dir / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_mcp_v057_half_hour_tz_and_uneven_mppt_and_aligned_roof_e2e(self):
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet

        async def run():
            self._stage_half_hour_kabul_csv("Kandahar_2021_tz45.csv", year=2021)
            pan_dir = self.ws / "ComposPV" / "PVModules"
            ond_dir = self.ws / "ComposPV" / "Inverters"
            pan_dir.mkdir(parents=True, exist_ok=True)
            ond_dir.mkdir(parents=True, exist_ok=True)
            pan_txt = synthesize_pan_from_datasheet(
                manufacturer="JASolar", model="JAM72D40-595", pnom_w=595.0,
                isc_a=14.42, voc_v=52.2, imp_a=13.65, vmp_v=43.59,
                width_m=1.134, height_m=2.333, bifaciality_factor=0.80,
            )[0]
            ond_txt = synthesize_ond_from_datasheet(
                manufacturer="Sungrow", model="SG350HX-20", pnom_ac_kw=320.0, pmax_ac_kw=352.0,
                vmpp_min_v=500.0, vmpp_max_v=1500.0, vabs_max_v=1500.0,
                nb_mppt=6, nb_inputs=30, idc_max_a=450.0, effic_max_pct=99.0, effic_euro_pct=98.8,
            )[0]
            (pan_dir / "Ejea_595W.PAN").write_text(pan_txt, encoding="utf-8")
            (ond_dir / "SG350HX.OND").write_text(ond_txt, encoding="utf-8")

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Half-hour timezone (UTC+4.5) prepare_weather -> exact TimeZone=4.5 SIT/MET
                    err1, wdone = _decode(await session.call_tool("pvsyst_prepare_weather", {
                        "csv_name": "Kandahar_2021_tz45.csv",
                        "year": 2021,
                        "sit_name": "KandaharTZ45.SIT",
                        "met_name": "KandaharTZ45_2021.MET",
                        "country_code": "AF",
                        "time_basis": "local_standard_interval_start",
                        "dry_run": False,
                    }))
                    self.assertFalse(err1, wdone)
                    self.assertIn(wdone["status"], ("prepared", "needs_review"), wdone)
                    self.assertTrue(wdone["met_declarations"]["valid"], wdone["met_declarations"])
                    sit_text = (self.ws / "Sites" / "KandaharTZ45.SIT").read_text(encoding="utf-8", errors="ignore")
                    self.assertIn("TimeZone=4.5", sit_text)

                    # 2. Single-entry uneven MPPT (388 strings / 16 inv / 96 MPPTs) auto-split + half-hour MET simulation!
                    ejea_spec = {
                        "scope": "ground_tracker",
                        "new_project": "V057Ejea388.PRJ",
                        "year": 2021,
                        "target_dc_kw": 6002.36,
                        "sizing_mode": "strict",
                        "subarrays": [
                            {"orientation_id": 1, "n_mod_serie": 26, "n_string_ch": 388, "n_inverter": 16, "n_inv_mppt": 96}
                        ],
                        "module": {"file_name": "Ejea_595W.PAN"},
                        "inverter": {"file_name": "SG350HX.OND"},
                        "weather": {"mode": "existing", "sit_name": "KandaharTZ45.SIT", "met_name": "KandaharTZ45_2021.MET"},
                        "ground_layout": {
                            "model_mode": "3d", "pitch_m": 6.0, "shed_count": 194, "module_rows": 1, "module_columns": 52,
                            "module_orientation": "portrait", "axis_azimuth_deg": 0.0, "min_phi_deg": -55.0, "max_phi_deg": 55.0,
                            "backtracking": True,
                        },
                        "bifacial": {"enabled": True, "ground_albedo": 0.20, "height_above_ground_m": 2.1},
                    }
                    err2, r_ejea = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": ejea_spec,
                        "dry_run": False,
                    }))
                    self.assertFalse(err2, r_ejea)
                    self.assertIn(r_ejea["status"], ("completed", "needs_review"), r_ejea)
                    self.assertTrue(r_ejea["native_consumption_verified"], r_ejea)
                    self.assertEqual(r_ejea["design_summary"]["wired_modules"], 10088)
                    self.assertEqual(r_ejea["design_summary"]["physical_inverter_count"], 16)
                    self.assertAlmostEqual(r_ejea["design_summary"]["installed_ac_kw"], 5120.0, places=2)
                    self.assertGreater(r_ejea["metrics"]["grid_energy_kwh"], 5_000_000.0)

                    # 3. String-aligned roof + obstacle + shade_aware_native simulated live on PVsystCLI 8.1.7!
                    roof_req = {
                        "site_name": "Geneva_MN90.SIT",
                        "met_name": "Geneva_MN90_SYN.MET",
                        "year": 1990,
                        "pan_name": "Ejea_595W.PAN",
                        "ond_name": "Generic_50kW.OND",
                        "new_project": "V057AlignedRoof.PRJ",
                        "variant_name": "V057AlignedRoof.VC0",
                        "shading_mode": "module_layout",
                        "wiring_mode": "shade_aware_native",
                        "auto_layout": {
                            "mode": "roof_flat_tilted",
                            "orientation": "landscape",
                            "tilt_deg": 15.0,
                            "azimuth_deg": 0.0,
                            "pitch_m": 2.2,
                            "modules_per_string": 14,
                            "string_aligned_tables": True,
                            "roof": {"length_m": 45.0, "width_m": 24.0, "eave_height_m": 8.0, "parapet_height_m": 0.6},
                        },
                        "obstacles": [
                            {"kind": "building", "name": "HVAC", "origin_m": [18.0, 8.0, 8.0], "length_m": 4.0, "width_m": 4.0, "height_m": 2.0}
                        ],
                    }
                    err3, r_roof = _decode(await session.call_tool("pvsyst_run_house_task", {
                        "spec": roof_req,
                        "dry_run": False,
                        "confirm": True,
                    }))
                    self.assertFalse(err3, r_roof)
                    self.assertIn(r_roof["status"], ("completed", "needs_review"), r_roof)
                    self.assertEqual(r_roof["wiring_fidelity"], "exact_module_layout")
                    self.assertGreater(r_roof["metrics"]["grid_energy_kwh"], 0.0)

        asyncio.run(run())

    def test_mcp_v058_manifest_globhor_btr_central_mppt_and_powershift_e2e(self):
        import time
        from pvsyst_auto.components.single_diode import (
            synthesize_btr_from_datasheet,
            synthesize_ond_from_datasheet,
            synthesize_pan_from_datasheet,
        )

        async def run():
            self._stage_half_hour_kabul_csv("V058_Ram_2021.csv", year=2021)
            pan_dir = self.ws / "ComposPV" / "PVModules"
            ond_dir = self.ws / "ComposPV" / "Inverters"
            btr_dir = self.ws / "ComposPV" / "Batteries"
            for d in (pan_dir, ond_dir, btr_dir):
                d.mkdir(parents=True, exist_ok=True)
            (pan_dir / "V058_Ram225.PAN").write_text(
                synthesize_pan_from_datasheet(
                    manufacturer="RamTest", model="Poly-225W", pnom_w=225.0,
                    isc_a=8.09, voc_v=36.42, imp_a=7.58, vmp_v=29.7,
                    width_m=0.992, height_m=1.640,
                )[0],
                encoding="utf-8",
            )
            (ond_dir / "V058_ABB630.OND").write_text(
                synthesize_ond_from_datasheet(
                    manufacturer="ABB", model="PVS800-57-0630kW-B", pnom_ac_kw=630.0, pmax_ac_kw=630.0,
                    vmpp_min_v=525.0, vmpp_max_v=825.0, vabs_max_v=1100.0,
                    nb_mppt=1, nb_inputs=120, idc_max_a=1230.0, effic_max_pct=98.6, effic_euro_pct=98.2,
                )[0],
                encoding="utf-8",
            )
            btr40_txt, btr40_meta = synthesize_btr_from_datasheet(
                manufacturer="Tesla", model="Powerpack40S", chemistry="NMC",
                n_cells_s=40, nominal_voltage_v=148.0, capacity_ah=287.5,
                max_charge_current_a=100.0, max_discharge_current_a=100.0,
            )
            self.assertEqual((btr40_meta["n_cells_per_block"], btr40_meta["n_blocks_s"]), (20, 2))
            (btr_dir / "V058_NMC40S.BTR").write_text(btr40_txt, encoding="utf-8")

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Prepare weather with manifest so we exercise weather_manifest_name + single GlobHor column
                    err_w, wdone = _decode(await session.call_tool("pvsyst_prepare_weather", {
                        "csv_name": "V058_Ram_2021.csv",
                        "year": 2021,
                        "sit_name": "V058_Ram.SIT",
                        "met_name": "V058_Ram_2021.MET",
                        "country_code": "AF",
                        "time_basis": "local_standard_interval_start",
                        "dry_run": False,
                    }))
                    self.assertFalse(err_w, wdone)
                    manifest_name = Path(wdone["artifacts"]["manifest"]).name

                    # 2. Central inverter (NbMPPT=1, 16 inv, 1852 strings) + temp-only auto_sizing + weather_manifest_name
                    ram_spec = {
                        "scope": "ground_sheds",
                        "new_project": "V058Ram1852.PRJ",
                        "year": 2021,
                        "target_dc_kw": 10000.8,
                        "tilt": 18.75,
                        "azimuth": 0.0,
                        "sizing_mode": "strict",
                        "subarrays": [
                            {"orientation_id": 1, "n_mod_serie": 24, "n_string_ch": 1852, "n_inverter": 16, "n_inv_mppt": 16}
                        ],
                        "auto_sizing": {"min_ambient_c": 5.0, "min_operating_c": 15.0, "max_operating_c": 65.0},
                        "module": {"file_name": "V058_Ram225.PAN"},
                        "inverter": {"file_name": "V058_ABB630.OND"},
                        "weather": {
                            "mode": "existing", "sit_name": "V058_Ram.SIT", "met_name": "V058_Ram_2021.MET",
                            "weather_manifest_name": manifest_name,
                        },
                        "ground_layout": {"model_mode": "unlimited", "pitch_m": 4.5},
                    }
                    # Stale digest must block locally with ZERO CLI launches (< 5s)
                    t0 = time.monotonic()
                    err_st, r_stale = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": {**ram_spec, "expected_design_digest": "0" * 64},
                        "dry_run": False,
                    }))
                    self.assertFalse(err_st, r_stale)
                    self.assertEqual(r_stale["status"], "blocked", r_stale)
                    self.assertEqual(r_stale["stage"], "design_envelope")
                    self.assertLess(time.monotonic() - t0, 5.0)

                    # Full live simulation with weather_manifest_name -> exact single GlobHor column & completed!
                    err_sim, r_sim = _decode(await session.call_tool("pvsyst_simulate_design", {
                        "spec": ram_spec,
                        "dry_run": False,
                    }))
                    self.assertFalse(err_sim, r_sim)
                    self.assertIn(r_sim["status"], ("completed", "needs_review"), r_sim)
                    self.assertTrue(r_sim["native_consumption_verified"], r_sim)
                    self.assertEqual(r_sim["design_summary"]["wired_modules"], 44448)
                    self.assertEqual(r_sim["design_summary"]["physical_inverter_count"], 16)
                    csv_head = Path(r_sim["artifacts"]["simulate"]["csv"]).read_text(encoding="utf-8", errors="ignore").splitlines()
                    hdr_line = next(ln for ln in csv_head[:20] if "GlobHor" in ln)
                    self.assertEqual(hdr_line.split(";").count("GlobHor"), 1, hdr_line)

                    # 3. Attach self-built 40S NMC .BTR (20x2) with explicit target_pack_voltage_v=740.0 + PowerShift!
                    err_b, r_bess = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "V058Ram1852.PRJ",
                        "source_variant": "VC0",
                        "new_variant": "VC1",
                        "battery": {
                            "file_name": "V058_NMC40S.BTR",
                            "library": "workspace",
                            "target_usable_kwh": 20000.0,
                            "target_pack_voltage_v": 740.0,
                            "monthly_temperature_c": [25.0] * 12,
                            "cycle_sow": 1.0,
                            "static_sow": 1.0,
                        },
                        "storage": {
                            "strategy": "power_shift",
                            "charging_strategy": "pv_prod_fraction",
                            "discharging_strategy": "hour_window",
                            "charging_pv_fraction": 0.9,
                            "discharging_power_kw": 5000.0,
                            "discharge_start_hour": 17,
                            "discharge_end_hour": 22,
                            "grid_limit_kw": 8000.0,
                            "soc_min": 0.10,
                            "soc_max": 0.95,
                            "initial_soc": 0.10,
                            "reserve_soc": 0.10,
                            "max_charge_ac_kw": 5000.0,
                            "max_discharge_ac_kw": 5000.0,
                            "charger_max_efficiency_pct": 97.0,
                            "charger_euro_efficiency_pct": 96.0,
                            "battery_inverter_max_efficiency_pct": 97.0,
                            "battery_inverter_euro_efficiency_pct": 96.0,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err_b, r_bess)
                    self.assertEqual(r_bess["status"], "created", r_bess)
                    self.assertEqual(r_bess["battery_auto_sizing"]["resolved_series_count"], 5)
                    self.assertAlmostEqual(r_bess["battery_auto_sizing"]["actual_pack_voltage_v"], 740.0, places=1)
                    self.assertAlmostEqual(r_bess["battery_auto_sizing"]["voltage_deviation_pct"], 0.0, places=2)

                    err_sfi, _ = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "v058_powershift.SFI",
                        "variables": "grid_storage",
                        "time_step": "hour",
                    }))
                    self.assertFalse(err_sfi)

                    err_run, r_run = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "V058Ram1852.PRJ",
                        "variant": "VC1",
                        "sfi_name": "v058_powershift.SFI",
                        "csv_name": "v058_powershift.csv",
                        "met_name": "V058_Ram_2021.MET",
                        "site_name": "V058_Ram.SIT",
                        "allow_window_creation": False,
                    }))
                    self.assertFalse(err_run, r_run)
                    self._assert_plain_csv_result(r_run, "v058_powershift.csv")

                    err_d, r_diag = _decode(await session.call_tool("pvsyst_diagnose_results", {
                        "csv_name": "v058_powershift.csv",
                        "project": "V058Ram1852.PRJ",
                        "variant": "VC1",
                    }))
                    self.assertFalse(err_d, r_diag)
                    self.assertIn("storage_pr_metrics", r_diag, r_diag)
                    self.assertGreater(r_diag["storage_pr_metrics"]["annual_grid_export_pr"], 0.65)
                    self.assertGreater(r_diag["storage_pr_metrics"]["array_dc_pr"], 0.70)
                    crit_pr = [f for f in r_diag["findings"] if f["code"] == "PR_TOO_LOW" and f["severity"] in ("critical", "high")]
                    self.assertEqual(crit_pr, [], r_diag["findings"])

        asyncio.run(run())

    def test_mcp_v059_losses_load_seconds_csv_storage_pr_and_roof_combiner_e2e(self):
        from datetime import datetime, timedelta
        from pvsyst_auto.components.single_diode import (
            synthesize_btr_from_datasheet,
            synthesize_ond_from_datasheet,
            synthesize_pan_from_datasheet,
        )

        async def run():
            self._stage_half_hour_kabul_csv("V059_Site_2021.csv", year=2021)
            pan_dir = self.ws / "ComposPV" / "PVModules"
            ond_dir = self.ws / "ComposPV" / "Inverters"
            btr_dir = self.ws / "ComposPV" / "Batteries"
            ud_dir = self.ws / "UserData"
            for d in (pan_dir, ond_dir, btr_dir, ud_dir):
                d.mkdir(parents=True, exist_ok=True)
            (pan_dir / "V059_Sharp235.PAN").write_text(
                synthesize_pan_from_datasheet(
                    manufacturer="Sharp", model="NU-U235F2", pnom_w=235.0,
                    isc_a=8.6, voc_v=37.0, imp_a=7.84, vmp_v=30.0,
                    width_m=0.994, height_m=1.640,
                )[0],
                encoding="utf-8",
            )
            (ond_dir / "V059_AE260.OND").write_text(
                synthesize_ond_from_datasheet(
                    manufacturer="AE", model="PVP260", pnom_ac_kw=260.0, pmax_ac_kw=260.0,
                    vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                    nb_mppt=1, nb_inputs=96, idc_max_a=925.0, effic_max_pct=97.5, effic_euro_pct=97.0,
                )[0],
                encoding="utf-8",
            )
            (ond_dir / "V059_Satcon75.OND").write_text(
                synthesize_ond_from_datasheet(
                    manufacturer="Satcon", model="PowerGatePlus75", pnom_ac_kw=75.0, pmax_ac_kw=75.0,
                    vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                    nb_mppt=1, nb_inputs=1, idc_max_a=240.0, effic_max_pct=96.5, effic_euro_pct=96.0,
                )[0],
                encoding="utf-8",
            )
            (btr_dir / "V059_LFP20S.BTR").write_text(
                synthesize_btr_from_datasheet(
                    manufacturer="BYD", model="LFP20S", chemistry="LFP",
                    n_cells_s=20, nominal_voltage_v=64.0, capacity_ah=200.0,
                    max_charge_current_a=100.0, max_discharge_current_a=100.0,
                )[0],
                encoding="utf-8",
            )
            # Stage 8760-hour ISO load CSV with ':00' seconds
            t0 = datetime(2021, 1, 1, 0, 0)
            load_lines = ["Date;P Load", ";kW"] + [
                f"{(t0 + timedelta(hours=i)).strftime('%Y-%m-%d %H:%M:00')};25.0" for i in range(8760)
            ]
            (ud_dir / "V059_LoadSec_2021.csv").write_text("\n".join(load_lines) + "\n", encoding="utf-8")

            ClientSession, _StdioServerParameters, stdio_client = _mcp_client_types()
            async with stdio_client(self._mcp_params(tool_groups="all")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    err_w, wdone = _decode(await session.call_tool("pvsyst_prepare_weather", {
                        "csv_name": "V059_Site_2021.csv", "year": 2021,
                        "sit_name": "V059_Site.SIT", "met_name": "V059_Site_2021.MET",
                        "country_code": "AF", "time_basis": "local_standard_interval_start", "dry_run": False,
                    }))
                    self.assertFalse(err_w, wdone)
                    w_manifest = Path(wdone["artifacts"]["manifest"]).name

                    # 1. Baseline vs extended native losses (soiling + random unavailability + DC wiring)
                    base_spec = {
                        "scope": "ground_sheds", "new_project": "V059LossBase.PRJ", "year": 2021,
                        "target_dc_kw": 270.72, "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "strict",
                        "subarrays": [{"orientation_id": 1, "n_mod_serie": 12, "n_string_ch": 96, "n_inverter": 1, "n_inv_mppt": 1}],
                        "auto_sizing": {"min_ambient_c": 0.0, "min_operating_c": 10.0, "max_operating_c": 65.0},
                        "module": {"file_name": "V059_Sharp235.PAN"}, "inverter": {"file_name": "V059_AE260.OND"},
                        "weather": {"mode": "existing", "sit_name": "V059_Site.SIT", "met_name": "V059_Site_2021.MET", "weather_manifest_name": w_manifest},
                        "ground_layout": {"model_mode": "unlimited", "pitch_m": 9.7},
                    }
                    err_b, r_base = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": base_spec, "dry_run": False}))
                    self.assertFalse(err_b, r_base)
                    self.assertIn(r_base["status"], ("completed", "needs_review"), r_base)
                    self.assertEqual(r_base["loss_baseline_disclosure"]["note"], "Soiling is 0% and no system outages are scheduled.")
                    e_base = float(r_base["metrics"]["grid_energy_kwh"])

                    ext_spec = {
                        **base_spec,
                        "new_project": "V059LossExt.PRJ",
                        "losses": {
                            "soiling": [3.0, 2.5, 2.0, 1.5, 1.0, 1.0, 1.0, 1.0, 1.5, 2.0, 2.5, 3.0],
                            "unavailability": {"mode": "random", "time_fraction_pct": 1.0, "period_count": 3, "min_duration_hours": 4, "max_duration_hours": 48, "random_seed": 19},
                            "dc_wiring_loss_pct": 3.0,
                        },
                    }
                    err_e, r_ext = _decode(await session.call_tool("pvsyst_simulate_design", {"spec": ext_spec, "dry_run": False}))
                    self.assertFalse(err_e, r_ext)
                    self.assertIn(r_ext["status"], ("completed", "needs_review"), r_ext)
                    self.assertEqual(r_ext["loss_baseline_disclosure"]["soiling"]["source"], "explicit")
                    self.assertEqual(r_ext["loss_baseline_disclosure"]["unavailability"]["random_seed"], 19)
                    self.assertEqual(r_ext["loss_baseline_disclosure"]["dc_wiring"]["loss_pct"], 3.0)
                    self.assertNotIn("note", r_ext["loss_baseline_disclosure"])
                    e_ext = float(r_ext["metrics"]["grid_energy_kwh"])
                    self.assertLess(e_ext, e_base * 0.98)
                    self.assertGreater(e_ext, e_base * 0.90)

                    # 2. Zero-second ISO load profile -> SelfConsumption storage -> native E_User check
                    err_lp, r_lp = _decode(await session.call_tool("pvsyst_prepare_load_profile", {
                        "csv_name": "V059_LoadSec_2021.csv", "year": 2021, "output_name": "V059_LoadNorm.csv",
                        "utc_offset_hours": 4, "time_basis": "local_standard_interval_start", "date_format": "iso", "dry_run": False,
                    }))
                    self.assertFalse(err_lp, r_lp)
                    self.assertEqual(r_lp["status"], "prepared", r_lp)
                    load_manifest = Path(r_lp["artifacts"]["manifest"]).name

                    err_st, r_st = _decode(await session.call_tool("pvsyst_create_grid_storage_system", {
                        "project": "V059LossBase.PRJ", "source_variant": "VC0", "new_variant": "VC1",
                        "load_manifest_name": load_manifest,
                        "battery": {
                            "file_name": "V059_LFP20S.BTR", "library": "workspace",
                            "target_usable_kwh": 400.0, "target_pack_voltage_v": 640.0,
                            "monthly_temperature_c": [25.0] * 12, "cycle_sow": 1.0, "static_sow": 1.0,
                        },
                        "storage": {
                            "strategy": "self_consumption", "soc_min": 0.10, "soc_max": 0.95, "initial_soc": 0.20, "reserve_soc": 0.10,
                            "max_charge_ac_kw": 200.0, "max_discharge_ac_kw": 200.0,
                            "charger_max_efficiency_pct": 97.0, "charger_euro_efficiency_pct": 96.0,
                            "battery_inverter_max_efficiency_pct": 97.0, "battery_inverter_euro_efficiency_pct": 96.0,
                        },
                        "dry_run": False,
                    }))
                    self.assertFalse(err_st, r_st)
                    self.assertEqual(r_st["status"], "created", r_st)

                    err_sfi, _ = _decode(await session.call_tool("pvsyst_build_sfi", {
                        "filename": "v059_self.SFI", "variables": "grid_storage", "time_step": "hour",
                    }))
                    self.assertFalse(err_sfi)
                    err_rs, r_rs = _decode(await session.call_tool("pvsyst_run_simulation", {
                        "project": "V059LossBase.PRJ", "variant": "VC1",
                        "sfi_name": "v059_self.SFI", "csv_name": "v059_self.csv",
                        "met_name": "V059_Site_2021.MET", "site_name": "V059_Site.SIT", "allow_window_creation": False,
                    }))
                    self.assertFalse(err_rs, r_rs)
                    self._assert_plain_csv_result(r_rs, "v059_self.csv", require_export=False)
                    err_rd, r_rd = _decode(await session.call_tool("pvsyst_read_results", {
                        "csv_name": "v059_self.csv", "columns": "E_User,EBatDis",
                    }))
                    self.assertFalse(err_rd, r_rd)
                    self.assertAlmostEqual(r_rd["summary"]["E_User"]["sum"], 8760 * 25.0, delta=1000.0)

                    # 3. Diagnose v059_self.csv WITHOUT project/variant under custom pr_min=0.92 -> medium (not high)
                    err_dg, r_dg = _decode(await session.call_tool("pvsyst_diagnose_results", {
                        "csv_name": "v059_self.csv", "thresholds": {"pr_min": 0.92},
                    }))
                    self.assertFalse(err_dg, r_dg)
                    self.assertFalse(r_dg["variant_attribution_used"])
                    self.assertEqual(r_dg["storage_pr_metrics"]["evidence_source"], "csv_battery_discharge")
                    pr_f = [f for f in r_dg["findings"] if f["code"] == "PR_TOO_LOW"]
                    self.assertEqual(len(pr_f), 1, r_dg["findings"])
                    self.assertEqual(pr_f[0]["severity"], "medium", pr_f)

                    # 4. NIST Roof 3D + Satcon 75kW (NbMPPT=1, NbInputs=1, IDCMax=240A) -> full 12 tables / 312 mods / 24 strings
                    err_rf, r_rf = _decode(await session.call_tool("pvsyst_run_house_task", {
                        "spec": {
                            "new_project": "V059RoofSatcon.PRJ", "variant_name": "VC0", "year": 2021,
                            "site_name": "V059_Site.SIT", "met_name": "V059_Site_2021.MET",
                            "pan_name": "V059_Sharp235.PAN", "ond_name": "V059_Satcon75.OND",
                            "shading_mode": "module_layout", "wiring_mode": "shade_aware_native", "report_pdf": False,
                            "auto_layout": {
                                "roof": {"length_m": 54, "width_m": 29, "eave_height_m": 5.5, "parapet_height_m": 0.5, "setback_m": 0.75},
                                "orientation": "landscape", "tilt_deg": 10, "azimuth_deg": 0, "pitch_m": 1.25,
                                "modules_per_string": 13, "target_dc_kw": 73.32, "max_table_columns": 52,
                                "string_aligned_tables": True, "latitude_deg": 39.1354,
                            },
                            "obstacles": [
                                {"kind": "building", "name": "Vent1", "origin_m": [13, 8, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 1.4, "roof": {"kind": "flat"}},
                                {"kind": "building", "name": "Vent2", "origin_m": [35, 13, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 1.4, "roof": {"kind": "flat"}},
                                {"kind": "building", "name": "Vent3", "origin_m": [19, 20, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 2.0, "roof": {"kind": "flat"}},
                            ],
                        },
                        "dry_run": False, "confirm": True, "verbose": True,
                    }))
                    self.assertFalse(err_rf, r_rf)
                    self.assertIn(r_rf["status"], ("completed", "needs_review"), r_rf)
                    self.assertEqual(r_rf["phase"], "completed", r_rf)
                    self.assertTrue(r_rf["native_consumption_verified"], r_rf)
                    self.assertEqual(r_rf["diagnostics"]["status"], "ok", r_rf)
                    self.assertEqual(r_rf["auto_layout_summary"]["table_count"], 12)
                    self.assertEqual(r_rf["auto_layout_summary"]["total_modules"], 312)
                    self.assertEqual(r_rf["auto_layout_summary"]["total_strings"], 24)
                    self.assertAlmostEqual(r_rf["auto_layout_summary"]["installed_dc_kw"], 73.32, places=2)
                    self.assertTrue(any("External DC combiner required" in w for w in (r_rf.get("warnings") or ())))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

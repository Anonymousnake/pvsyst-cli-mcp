"""Wire regressions for BLIND-019b: weather evidence, delivery discovery, and sizing."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import stat
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto.api import engineering, weather
from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.engineering import _sizing_rust, sizing, wiring_search
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


class WeatherResourceAndSizingPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(Path.cwd())}):
            cls.server = create_mcp_server()

    def call_tool(self, name, args):
        response = asyncio.run(self.server.call_tool(name, args))
        blocks = response[0] if isinstance(response, tuple) else getattr(response, "content", response)
        return json.loads("".join(block.text for block in blocks))

    def resource(self, uri):
        block, = asyncio.run(self.server.read_resource(uri))
        return json.loads(block.content)

    def test_prepared_weather_compact_and_verbose(self):
        acquired = {"status": "prepared", "year": 2020, "provider": "pvgis_tmy", "location": {"country_code": "CH"},
                    "artifacts": {"csv": "met.csv"}, "issues": [], "warnings": ["provider note"]}
        months = [{"month": i, "GHI": {"observed_kwh_m2": 10.0}, "DHI": {"observed_kwh_m2": 4.0}}
                  for i in range(1, 13)]
        raw = {"status": "needs_review", "stage": "prepared", "conversion_status": "succeeded",
               "issues": [], "warnings": ["review the conversion"], "created_files": {"met": {"sha256": "a" * 64}},
               "artifacts": {"manifest": r"C:\ws\Results\met_weather.json", "sit": "met.SIT", "met": "met.MET"},
               "inspection": {"valid": True, "rows": 8784, "months": months, "missing_hours": 0},
               "verification": {"annual": {"ghi_kwh_m2": 120}, "monthly": months},
               "met_declarations": {"valid": True, "unchecked_checks": ["check a shift"], "issues": [],
                                    "root": {"PasAccum": [{"value": "60", "line": 5}]},
                                    "site": {"HLeg": [{"line": 7}, {"line": 11}]}},
               "site_creation": {"sit": "met.SIT", "diagnostics": "site ok"},
               "conversion": {"met": "met.MET", "warnings": ["review the conversion"],
                              "stdout": "log\n" * 200, "stderr": "", "diagnostics": "log\n" * 200}}
        args = {"csv_name": "met.csv", "prepare": True, "dry_run": False}
        with patch.object(weather, "cli", return_value=SimpleNamespace(workspace=Path.cwd(), _lock=RLock())), \
                patch.object(weather, "download_weather", side_effect=lambda *a, **kw: deepcopy(acquired)), \
                patch.object(weather, "prepare_weather", return_value=raw):
            default = self.call_tool("pvsyst_acquire_weather", args)
            self.assertEqual(default, self.call_tool("pvsyst_acquire_weather", dict(args, verbose=False)))
            verbose = self.call_tool("pvsyst_acquire_weather", dict(args, verbose=True))
        self.assertEqual(verbose["preparation"], raw)
        self.assertEqual(default["weather_manifest_name"], "met_weather.json")
        self.assertEqual(default["artifacts"], {"csv": "met.csv", "weather_manifest": "met_weather.json"})
        self.assertEqual((default["status"], default["stage"]), ("needs_review", "preparation"))
        self.assertEqual({k: v for k, v in default.items() if k != "preparation"},
                         {k: v for k, v in verbose.items() if k != "preparation"})
        p = default["preparation"]
        for key in ("status", "artifacts", "created_files", "conversion_status", "warnings", "issues"):
            self.assertEqual(p[key], raw[key])
        self.assertEqual(p["verification"], {"annual": {"ghi_kwh_m2": 120}, "monthly_row_count": 12})
        self.assertEqual(p["inspection"], {"rows": 8784, "missing_hours": 0, "valid": True, "monthly_row_count": 12,
                                           "annual_ghi_kwh_m2": 120.0, "annual_dhi_kwh_m2": 48.0})
        self.assertEqual(p["met_declarations"], {"valid": True, "met_declaration_count": 3,
                                                 "issues": [], "unchecked_checks": ["check a shift"]})
        self.assertEqual(p["conversion"], {"met": "met.MET", "warnings": ["review the conversion"],
                                          "stdout_line_count": 200, "stderr_line_count": 0,
                                          "diagnostics_line_count": 200})
        self.assertTrue(p["details_omitted"])
        self.assertLess(len(json.dumps(default)), len(json.dumps(verbose)) // 2)

    def test_results_resource_includes_zip_and_preserves_filters(self):
        # Simulate directory entries only; use the actual resource, suffix filter, and serializer.
        ws = Path.cwd()
        files = ["annual.csv", "report.pdf", "report.html", "manifest.json", "handover.ZIP", "notes.txt"]
        entries = [ws / "Results" / name for name in files]
        regular = SimpleNamespace(st_mode=stat.S_IFREG, st_mtime=10.0, st_size=50)
        previous_lstat = Path.lstat
        with patch.object(Path, "iterdir", lambda folder: iter(entries if folder == ws / "Results" else [])), \
                patch.object(Path, "lstat", lambda path: regular if path in entries else previous_lstat(path)):
            result = self.resource("pvsyst://workspace/results")
        self.assertTrue(result["configured"])
        self.assertEqual({item["name"] for item in result["files"]}, set(files[:-1]))
        self.assertTrue(all(item["folder"] == "Results" for item in result["files"]))

    def test_ground_dome_hint_on_deferred_resource(self):
        schema = self.resource("pvsyst://schemas/GroundLayoutRequest")["definition"]
        description = schema["properties"]["model_mode"]["description"]
        self.assertIn("scope='ground_dome' requires '3d'", description)

    def assert_positive_zero(self, value):
        self.assertGreater(math.copysign(1.0, value), 0)
        self.assertEqual(json.dumps(value), "0.0")

    def test_sizing_tool_rounds_tiny_underfill_but_preserves_real_underfill(self):
        components = {"PAN": UTILITY_PAN, "OND": UTILITY_OND}

        def lookup(store, kind, name):
            return Path(name), "workspace", components[kind]

        args = {"pan_name": "Bifi440.PAN", "ond_name": "Inv50.OND", "capacity_tolerance_pct": 0.5}
        with patch.object(engineering, "variant_store", return_value=SimpleNamespace(components=None)), \
                patch.object(sizing, "_resolve_loose_component", side_effect=lookup):
            for target in (56.32, 56.32000001):
                result = self.call_tool("pvsyst_suggest_sizing", dict(args, target_dc_kw=target))
                self.assertEqual(result["status"], "ready", result["issues"])
                self.assert_positive_zero(result["recommended"]["capacity_error_pct"])
            result = self.call_tool("pvsyst_suggest_sizing", dict(args, target_dc_kw=56.4))
            self.assertLess(result["recommended"]["capacity_error_pct"], 0)

    def test_wiring_tool_normalizes_rounded_error(self):
        equipment = dict(ports=1, module_kw=0.5, ac_kw=10, hot_vmp=36, cold_vmp=42, cold_voc=50,
                         v_min=300, v_max=900, v_abs=1000, i_mppt=12, isc_mppt=15, idc=20,
                         hot_imp=10, hot_isc=11, connectors=1)
        with patch.object(engineering, "variant_store"), patch.object(wiring_search, "_equipment", return_value=equipment):
            result = self.call_tool("pvsyst_suggest_sizing", {"pan_name": "P.PAN", "ond_name": "O.OND",
                                    "target_dc_kw": 10.00000001, "wiring": {"modules_per_string": 20}})
        self.assertEqual(result["status"], "ready", result["issues"])
        self.assert_positive_zero(result["recommended"]["capacity_error_pct"])

    def test_both_rust_adapters_normalize_signed_zero(self):
        shared = dict(pnom_w=500, target_dc_kw=10, target_dc_ac=1, min_dc_ac_ratio=0.9, max_dc_ac_ratio=1.2,
                      capacity_tolerance_pct=1, orientation_count=1, voc_cold=45, vmp_hot=35, vmp_cold=42,
                      imp_eff=10, isc_eff=12)
        with patch.object(_sizing_rust, "require_rust_core") as core:
            core.return_value.find_best_ond_config_rs.return_value = (1, 20, 1, 10., 10., 1., -0., 0.)
            one = _sizing_rust.find_best_ond_config(**shared, n_inv_min=1, n_inv_max=1, n_series_min=20,
                  n_series_max=20, max_strings_per_inv=1, nb_mppt=1, pnom_ac_kw=10, vmp_v=40, vnom_eff=800,
                  max_str_per_mppt=1)
            core.return_value.search_catalog_inverter_sizing_rs.return_value = [(0, 1, 20, 1, 10., 10., 1., -0.001, 0., 1)]
            batch, _ = _sizing_rust.search_catalog_inverter_sizing_batch(**shared, candidates=[], vmp_stc=40, vmax_std=1000)
        for hit in (one, batch[0]):
            self.assert_positive_zero(hit["capacity_error_pct"])

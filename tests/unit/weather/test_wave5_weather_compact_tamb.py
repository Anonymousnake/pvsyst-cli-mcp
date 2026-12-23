"""Wave 5 regressions for BLIND-023c (compact annual_mean_tamb_c) and BLIND-024c (schema/variant hints)."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import inspect
import json
import math
import os
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api import projects, weather
from pvsyst_auto.api.context import create_mcp_server


NON_LEAP_HOURS = (744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744)
LEAP_HOURS = (744, 696, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744)


def _month_rows(hours_by_month, tamb_by_month, *, ghi=100.0, dhi=40.0):
    return [
        {
            "month": idx + 1,
            "rows": hours,
            "GHI": {"finite_samples": hours, "observed_kwh_m2": ghi},
            "DHI": {"finite_samples": hours, "observed_kwh_m2": dhi},
            "Tamb": {"finite_samples": hours, "observed_mean_degC": tamb},
        }
        for idx, (hours, tamb) in enumerate(zip(hours_by_month, tamb_by_month))
    ]


class Wave5WeatherCompactTambTests(unittest.TestCase):
    def test_compact_preparation_computes_hours_weighted_annual_mean_tamb_non_leap_and_leap(self):
        # Distinct February temperature proves sample-count weighting differs from simple 12-month mean
        # and reflects the 29-day leap February (8,784 h) vs 28-day non-leap February (8,760 h).
        monthly_tamb = [20.0, -10.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0]
        unweighted_mean = sum(monthly_tamb) / 12.0
        self.assertEqual(unweighted_mean, 17.5)

        for label, hours, expected_total_h, expected_tamb in (
            ("non_leap_8760", NON_LEAP_HOURS, 8760, round((8088 * 20.0 + 672 * -10.0) / 8760, 3)),
            ("leap_8784", LEAP_HOURS, 8784, round((8088 * 20.0 + 696 * -10.0) / 8784, 3)),
        ):
            with self.subTest(label=label):
                self.assertEqual(sum(hours), expected_total_h)
                prepared = {
                    "status": "prepared",
                    "inspection": {
                        "valid": True,
                        "rows": expected_total_h,
                        "months": _month_rows(hours, monthly_tamb, ghi=125.5, dhi=50.25),
                    },
                }
                compact = weather._compact_preparation(prepared)
                insp = compact["inspection"]
                self.assertNotIn("months", insp)
                self.assertEqual(insp["monthly_row_count"], 12)
                self.assertEqual(insp["annual_ghi_kwh_m2"], 125.5 * 12)
                self.assertEqual(insp["annual_dhi_kwh_m2"], 50.25 * 12)
                self.assertEqual(insp["annual_mean_tamb_c"], expected_tamb)
                self.assertNotEqual(insp["annual_mean_tamb_c"], unweighted_mean)
                self.assertTrue(compact["details_omitted"])
                # Original prepared dict must not be mutated.
                self.assertIn("months", prepared["inspection"])

    def test_compact_preparation_acquire_weather_chain_and_negative_zero_normalization(self):
        # Mean rounds to -0.0 -> normalized to +0.0.
        monthly_tamb = [0.0] * 11 + [-1e-5]
        raw = {
            "status": "prepared",
            "artifacts": {"manifest": r"C:\ws\Results\site_weather.json", "sit": "site.SIT", "met": "site.MET"},
            "inspection": {
                "valid": True,
                "rows": 8760,
                "months": _month_rows(NON_LEAP_HOURS, monthly_tamb, ghi=150.0, dhi=60.0),
            },
        }
        acquired = {"status": "prepared", "year": 2023, "location": {"country_code": "US"}, "artifacts": {"csv": "site.csv"}}
        with patch.object(weather, "cli", return_value=SimpleNamespace(workspace=Path.cwd(), _lock=RLock())), \
                patch.object(weather, "download_weather", side_effect=lambda *a, **kw: deepcopy(acquired)), \
                patch.object(weather, "prepare_weather", return_value=raw):
            res = weather.pvsyst_acquire_weather(csv_name="site.csv", prepare=True, dry_run=False, verbose=False)
        insp = res["preparation"]["inspection"]
        self.assertEqual(insp["annual_ghi_kwh_m2"], 1800.0)
        self.assertEqual(insp["annual_dhi_kwh_m2"], 720.0)
        self.assertEqual(insp["annual_mean_tamb_c"], 0.0)
        self.assertGreater(math.copysign(1.0, insp["annual_mean_tamb_c"]), 0.0)

    def test_compact_preparation_preserves_existing_annual_mean_tamb_and_skips_invalid_rows(self):
        base_rows = _month_rows(NON_LEAP_HOURS, [15.0] * 12)
        existing = {
            "inspection": {"valid": True, "annual_mean_tamb_c": 12.345, "months": deepcopy(base_rows)},
        }
        self.assertEqual(weather._compact_preparation(existing)["inspection"]["annual_mean_tamb_c"], 12.345)

        bad_cases = {
            "missing_tamb_key": lambda rows: rows[0].pop("Tamb"),
            "none_tamb": lambda rows: rows[3].__setitem__("Tamb", None),
            "non_dict_tamb": lambda rows: rows[2].__setitem__("Tamb", [744, 15.0]),
            "zero_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", 0),
            "negative_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", -5),
            "bool_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", True),
            "float_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", 672.0),
            "none_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", None),
            "nan_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("nan")),
            "inf_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("inf")),
            "neg_inf_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("-inf")),
            "bool_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", False),
            "str_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", "15.0"),
        }
        for name, mutate in bad_cases.items():
            with self.subTest(case=name):
                rows = deepcopy(base_rows)
                mutate(rows)
                compact = weather._compact_preparation({"inspection": {"valid": True, "months": rows}})
                insp = compact["inspection"]
                self.assertNotIn("annual_mean_tamb_c", insp)
                self.assertEqual(insp["monthly_row_count"], 12)
                self.assertEqual(insp["annual_ghi_kwh_m2"], 1200.0)
                self.assertEqual(insp["annual_dhi_kwh_m2"], 480.0)

        # Bool GHI/DHI values are also rejected safely.
        bool_ghi_rows = deepcopy(base_rows)
        bool_ghi_rows[0]["GHI"]["observed_kwh_m2"] = True
        compact_bool = weather._compact_preparation({"inspection": {"valid": True, "months": bool_ghi_rows}})
        self.assertNotIn("annual_ghi_kwh_m2", compact_bool["inspection"])
        self.assertEqual(compact_bool["inspection"]["annual_mean_tamb_c"], 15.0)

        # Non-valid inspection or fewer than 12 months must not emit annual_mean_tamb_c.
        for report in (
            {"valid": False, "months": deepcopy(base_rows)},
            {"valid": None, "months": deepcopy(base_rows)},
            {"valid": True, "months": deepcopy(base_rows[:11])},
        ):
            compact = weather._compact_preparation({"inspection": report})
            self.assertNotIn("annual_mean_tamb_c", compact["inspection"])


class Wave5SchemaAndVariantHintTests(unittest.TestCase):
    def test_weather_and_project_docstrings_and_wire_budget(self):
        acq_doc = inspect.getdoc(weather.pvsyst_acquire_weather) or ""
        self.assertIn("country_code", acq_doc)
        self.assertIn("ISO alpha-2", acq_doc)
        for code in ("US", "IN", "AU"):
            self.assertIn(code, acq_doc)

        prep_doc = inspect.getdoc(weather.pvsyst_prepare_weather) or ""
        self.assertIn("country_code", prep_doc)
        self.assertIn("ISO alpha-2", prep_doc)

        var_doc = inspect.getdoc(projects.pvsyst_get_variant_parameters) or ""
        self.assertIn("VC0-VZZ", var_doc)
        self.assertIn("'VC0'", var_doc)
        self.assertIn("'Project.VC0'", var_doc)

        with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(Path.cwd())}):
            server = create_mcp_server()
            dumped = [t.model_dump(by_alias=True) for t in asyncio.run(server.list_tools())]
        wire_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(wire_bytes, 51_014, f"MCP default tools wire budget exceeded: {wire_bytes} > 51014")

    def test_get_variant_parameters_prefixed_filename_gives_actionable_bare_hint(self):
        for bad_variant, expected_bare in (
            ("MyProj.VC0", "VC0"),
            ("Blind90_Canopy243.vc2", "VC2"),
            ("Projects/SiteA.VD1", "VD1"),
        ):
            with self.subTest(variant=bad_variant):
                with self.assertRaises(ValueError) as ctx:
                    projects.pvsyst_get_variant_parameters("MyProj.PRJ", bad_variant)
                msg = str(ctx.exception)
                self.assertIn("VC0-VZZ", msg)
                self.assertIn(f"'{expected_bare}'", msg)
                self.assertIn("without project prefix or extension", msg)

        # Verify the MCP wire wrapper surfaces the exact same actionable hint as ToolError.
        with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(Path.cwd())}):
            server = create_mcp_server()
            with self.assertRaises(ToolError) as err_ctx:
                asyncio.run(server.call_tool(
                    "pvsyst_get_variant_parameters",
                    {"project": "MyProj.PRJ", "variant": "MyProj.VC0"},
                ))
        self.assertIn("'VC0'", str(err_ctx.exception))
        self.assertIn("without project prefix or extension", str(err_ctx.exception))

        # Valid bare variant passes straight through to variant_call untouched.
        with patch.object(projects, "variant_call", return_value={"ok": True}) as vc:
            out = projects.pvsyst_get_variant_parameters("MyProj.PRJ", "VC0")
        self.assertEqual(out, {"ok": True})
        vc.assert_called_once_with(
            "inspect_parameters",
            "MyProj.PRJ",
            "VC0",
            include_saved_results=False,
            include_economics=False,
            include_topology=False,
        )


if __name__ == "__main__":
    unittest.main()

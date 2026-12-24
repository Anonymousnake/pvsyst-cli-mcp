"""External meter comparison contracts exercised through the MCP client."""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.integration._session import decode_reply, mcp_session


class MeterComparisonContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.results = self.root / "Results"
        self.user_hourly = self.root / "UserHourly"
        self.results.mkdir()
        self.user_hourly.mkdir()
        self.cli = self.root / "PVsystCLI.exe"
        self.cli.touch()
        self.simulation = self.results / "native.csv"
        self.meter = self.user_hourly / "meter.csv"
        self.options = dict(csv_name="meter.csv", boundary="grid_ac", timestamp_column="time",
                            value_column="value", unit="kWh", step_minutes=60,
                            timestamp_label="start", timezone="UTC", simulation_timezone="UTC")

    async def compare(self, session, **settings):
        args = {"csv_name": "native.csv", "meter_comparison": {**self.options, **settings}}
        error, payload = decode_reply(await session.call_tool("pvsyst_read_results", args))
        self.assertFalse(error, payload)
        return payload["meter_comparison"]

    async def test_physical_control_and_generation_boundaries(self):
        header = ("Simulation:;Hourly values\ndate;GlobHor;GlobInc;GlobEff;EArray;EOutInv;E_Grid;IL_Vmin;IL_Oper;EArrNom;EArrRef\n"
                  ";W/m2;W/m2;W/m2;kW;kW;kW;kW;kW;kW;kW\n")
        rows = ("01/01/25 10:00;700;800;750;5;0;-0.01;0.3;-0.15;9;8\n"
                "01/01/25 11:00;700;800;750;0;0;-0.01;0.2;0;9;8\n")
        self.simulation.write_text(header + rows)
        control = self.results / 'base.csv'
        control.write_text(header + rows)
        async with mcp_session(self.root, self.cli, tool_groups='all') as session:
            params = dict(effects=['grid_limit'], grid_limit_kw=10, grid_limit_point='injection',
                          control_csv=control.name, control_basis='Same project with limit disabled',
                          monofacial_nameplate_kw=10)
            async def read_effects():
                error, reply = decode_reply(await session.call_tool('pvsyst_read_results',
                    dict(csv_name=self.simulation.name, physical_effects=params)))
                self.assertFalse(error, reply)
                return reply['physical_effects']
            matched = await read_effects()
            self.assertEqual(matched['effects']['grid_limit']['status'], 'no_excitation')
            self.assertEqual(matched['nameplate_check']['status'], 'suspect')
            self.assertAlmostEqual(matched['nameplate_check']['nominal_delta_pct'], 20)
            self.assertAlmostEqual(matched['nameplate_check']['reference_delta_pct'], 0)
            control.write_text(header + rows.replace(';750;', ';740;'))
            rejected = (await read_effects())['effects']['grid_limit']
            self.assertEqual(rejected['status'], 'unobservable')
            self.assertIn('GlobEff', rejected['control']['issue'])
            error, diag = decode_reply(await session.call_tool('pvsyst_diagnose_results', {'csv_name':self.simulation.name}))
            self.assertFalse(error, diag)
            bounds = diag['generation_boundaries']
            self.assertEqual(bounds['columns']['EArray']['nonpositive_samples'], 1)
            self.assertEqual(bounds['columns']['EOutInv']['nonpositive_samples'], 2)
            self.assertEqual(bounds['positive_dc_nonpositive_ac_samples'], 1)
            self.assertEqual(bounds['negative_samples']['IL_Oper'], 1)
            self.assertEqual(bounds['concurrent_inverter_losses']['IL_Vmin'], 2)

    async def test_declared_ac_balance_preserves_print_precision_and_missing_terms(self):
        self.simulation.write_text("Simulation:;Hourly values\ndate;EOutInv;E_Grid;EMVTrfL\n;kW;kW;kW\n"
                                   "01/01/25 00:00;-0.010;-0.310;0.300\n01/01/25 01:00;5.00;4.69;0.305\n")
        async with mcp_session(self.root, self.cli) as session:
            async def balance(terms):
                error, body = decode_reply(await session.call_tool("pvsyst_read_results", {
                    "csv_name": self.simulation.name, "ac_balance_losses": terms}))
                self.assertFalse(error, body)
                return body["ac_balance"]
            self.assertEqual((await balance([]))["status"], "not_comparable")
            self.assertEqual((await balance(["EMVTrfL", "EMVOhmL"]))["missing"], ["EMVOhmL"])
            measured = await balance(["EMVTrfL"])
            self.assertEqual(measured["status"], "within_print_precision")
            self.assertEqual(measured["residual_kwh"], 0.005)
            self.assertFalse(measured["complete_year"])
            self.simulation.write_text(self.simulation.read_text().replace("4.69", "4.60"))
            self.assertEqual((await balance(["EMVTrfL"]))["rows_above_rounding_bound"], 1)

    async def test_boundaries_and_legacy_compare_are_independent(self):
        header = "Simulation:;Hourly values\ndate;E_Grid;EOutInv;EArray;PR\n;kW;kW;kW;ratio\n"
        self.simulation.write_text(header + "01/01/25 00:00;8;10;12;0.8\n01/01/25 01:00;-1;-1;0;0\n")
        (self.results / "baseline.csv").write_text(header + "01/01/25 00:00;7;10;12;0.7\n01/01/25 01:00;-1;-1;0;0\n")
        self.meter.write_text("time,grid_meter,inverter_meter,array_meter\n"
                              "2025-01-01T00:00Z,8,9,10\n2025-01-01T01:00:00.0+0000,-1,-1,0\n")
        original = {path: path.read_bytes() for path in (self.simulation, self.meter)}
        async with mcp_session(self.root, self.cli) as session:
            cases = (("grid_ac", "E_Grid", "grid_meter", 7, 7, 0),
                     ("inverter_ac", "EOutInv", "inverter_meter", 9, 8, math.sqrt(0.5)),
                     ("array_dc", "EArray", "array_meter", 12, 10, math.sqrt(2)))
            for boundary, column, value_column, predicted, measured, rmse in cases:
                with self.subTest(boundary=boundary):
                    result = await self.compare(session, boundary=boundary, value_column=value_column)
                    self.assertEqual(result["simulation"]["column"], column)
                    self.assertEqual(result["paired_intervals"], 2)
                    self.assertEqual(result["metrics"]["simulation_kwh"], predicted)
                    self.assertEqual(result["metrics"]["meter_kwh"], measured)
                    self.assertEqual(result["metrics"]["bias_kwh"], (predicted - measured) / 2)
                    self.assertAlmostEqual(result["metrics"]["rmse_kwh"], rmse)
            self.assertEqual(result["physical_coverage"]["status"], "unverified")
            array = {"kind": "project", "id": "F4"}
            branch = {"kind": "string", "id": "CM1"}
            result = await self.compare(session, boundary="array_dc", value_column="array_meter",
                                        simulation_scope=array, meter_scope=array)
            self.assertEqual(result["physical_coverage"], {"status": "declared_match", **array})
            mismatch = await self.compare(session, boundary="array_dc", value_column="array_meter",
                                          simulation_scope=array, meter_scope={**array, "id": "F"})
            self.assertEqual(mismatch["physical_coverage"]["status"], "unverified")
            self.assertEqual(mismatch["field_validation"]["status"], "descriptive_only")
            self.assertFalse(mismatch["field_validation_eligible"])
            for sim, meas in ((array, branch), (branch, branch), (None, branch)):
                query = dict(self.options, boundary="array_dc", value_column="array_meter", simulation_scope=sim, meter_scope=meas)
                error, payload = decode_reply(await session.call_tool(
                    "pvsyst_read_results", {"csv_name": "native.csv", "meter_comparison": query}))
                self.assertTrue(error, payload)
            bad_cadence = {**self.options, "simulation_step_minutes": 30, "value_column": "grid_meter"}
            error, payload = decode_reply(await session.call_tool(
                "pvsyst_read_results", {"csv_name": "native.csv", "meter_comparison": bad_cadence}))
            self.assertTrue(error, payload)
            self.assertIn("Native SFI declares hourly", payload)
            args = {"csv_name": "native.csv", "compare_to": "baseline.csv", "columns": "E_Grid"}
            error, payload = decode_reply(await session.call_tool("pvsyst_read_results", args))
            self.assertFalse(error, payload)
            self.assertEqual(payload["baseline"]["folder"], "Results")
            self.assertNotIn("meter_comparison", payload)
            args["meter_comparison"] = self.options
            error, payload = decode_reply(await session.call_tool("pvsyst_read_results", args))
            self.assertTrue(error, payload)
            self.assertIn("compare_to", payload)
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    async def test_end_labels_quality_duplicates_and_full_interval_coverage(self):
        self.simulation.write_text("date;E_Grid\n;Wh\n" + "".join(
            f"01/01/25 {hour:02}:00;{value}\n" for hour, value in enumerate((-1000, 0, 2000, 3000, 4000))))
        self.options.update(unit="W", step_minutes=30, timestamp_label="end", timezone="UTC+05:30",
                            quality_column="state", quality_min=0, invalid_quality_values=["bad"], missing_values=[-999])
        self.meter.write_text("time;value;state\n" + "".join(f"2025-01-01T{stamp}+05:30;{value};{quality}\n" for stamp, value, quality in (
            ("06:00", -1000, 1), ("06:00", "-1000.0", 1), ("06:30", -1000, 1),
            ("07:00", 0, 0), ("07:30", 0, 0),
            ("08:00", -999, 1), ("08:30", 2000, -1),
            ("09:00", 3000, 1), ("09:00", 3001, 1), ("09:30", 3000, "bad"),
            ("10:30", 4000, 1),
        )))
        async with mcp_session(self.root, self.cli) as session:
            data = await self.compare(session)
        self.assertEqual((data["expected_intervals"], data["paired_intervals"], data["coverage_fraction"]), (5, 2, 0.4))
        self.assertEqual(data["metrics"], {"simulation_kwh": -1, "meter_kwh": -1,
                                           "mae_kwh": 0, "rmse_kwh": 0, "bias_kwh": 0})
        meter = data["meter"]
        self.assertEqual((meter["rows_read"], meter["duplicate_rows"], meter["missing_samples"], meter["valid_samples"]), (11, 2, 1, 5))
        self.assertEqual(meter["excluded_samples_by_reason"], {"missing_value": 1, "quality_below_min": 1,
                                                                "duplicate_conflict": 1, "invalid_quality_value": 1})
        self.assertEqual(meter["first_sample_start"], "2025-01-01T05:30+05:30")
        self.assertEqual(meter["last_sample_end_utc_exclusive"], "2025-01-01T05:00+00:00")
        self.assertEqual(data["paired_gaps"]["ranges"], [{"start_utc": "2025-01-01T02:00+00:00",
                                                           "end_utc_exclusive": "2025-01-01T05:00+00:00", "intervals": 3}])

    async def test_dst_offsets_subhourly_comparison_and_invalid_requests(self):
        self.simulation.write_text("date;E_Grid\n;kW\n02/11/25 05:30;2\n02/11/25 06:00;4\n02/11/25 06:30;6\n")
        self.options.update(timezone="America/New_York", simulation_step_minutes=30, step_minutes=30, interval_minutes=30)
        self.meter.write_text("time,value\n2025-11-02T01:30-04:00,1\n2025-11-02T01:00-05:00,2\n2025-11-02T01:30-05:00,3\n")
        async with mcp_session(self.root, self.cli) as session:
            data = await self.compare(session)
            self.assertEqual(data["paired_intervals"], 3)
            self.assertEqual(data["metrics"]["meter_kwh"], 6)
            self.assertEqual(data["metrics"]["mae_kwh"], 0)
            for settings, text in (({"boundary": "inverter_ac"}, "EOutInv"),
                                   ({"csv_name": "../meter.csv"}, "filename without directories"),
                                   ({"step_minutes": "30"}, "valid integer"),
                                   ({"quality_min": 0}, "quality_column"),
                                   ({"extra_option": True}, "extra_option")):
                with self.subTest(settings=settings):
                    request = {"csv_name": "native.csv", "meter_comparison": {**self.options, **settings}}
                    error, payload = decode_reply(await session.call_tool("pvsyst_read_results", request))
                    self.assertTrue(error, payload)
                    self.assertIn(text, payload)
            for stamp, text in (("2025-11-02T01:30", "ambiguous"), ("2025-03-09T02:00", "nonexistent"),
                                ("2025-11-02T01:30-03:00", "offset disagrees"),
                                ("2025-11-02T01:45-04:00", "off the declared 30-minute grid"),
                                ("2025-11-02", "invalid timestamp")):
                with self.subTest(stamp=stamp):
                    self.meter.write_text(f"time,value\n{stamp},2\n")
                    request = {"csv_name": "native.csv", "meter_comparison": self.options}
                    error, payload = decode_reply(await session.call_tool("pvsyst_read_results", request))
                    self.assertTrue(error, payload)
                    self.assertIn(text, payload)

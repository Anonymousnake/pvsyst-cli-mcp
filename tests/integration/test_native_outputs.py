"""Native SFI summary and launch preflight contracts through MCP."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.integration._session import decode_reply, mcp_session


class NativeOutputsContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.results = self.root / "Results"
        self.results.mkdir()
        self.cli = self.root / "PVsystCLI.exe"
        self.cli.touch()

    async def test_native_summary_preserves_signed_interval_energy_and_missing_slots(self):
        path = self.results / "subhour.csv"
        path.write_text("date;EArray;EOutInv;E_Grid\n;kW;Wh;kWh\n"
                        "01/01/25 00:00;4;-1000;-2\n"
                        "01/01/25 00:15;-2;;1\n"
                        "01/01/25 00:30;2;500;0\n"
                        "01/01/25 01:00;-2;500;-1\n", encoding="utf-8")
        async with mcp_session(self.root, self.cli) as session:
            error, result = decode_reply(await session.call_tool(
                "pvsyst_read_results", {"csv_name": path.name, "columns": "EArray,EOutInv,E_Grid"}))
        self.assertFalse(error, result)
        self.assertEqual((result["step_minutes"], result["rows"], result["expected_samples"],
                          result["missing_timestamp_samples"], result["file_complete"], result["annual_complete"]),
                         (15, 4, 5, 1, False, False))
        for name, observed, missing, max_value in (("EArray", 0.5, 1, 4), ("EOutInv", 0, 2, 500), ("E_Grid", -2, 1, 1)):
            with self.subTest(column=name):
                column = result["summary"][name]
                self.assertEqual((column["observed_energy_kwh"], column["missing_samples"], column["max"]),
                                 (observed, missing, max_value))
                self.assertAlmostEqual(column["coverage"], (5 - missing) / 5)
                self.assertIsNone(column["energy_kwh"])

    async def test_pdf_window_conflicts_fail_before_native_launch(self):
        async with mcp_session(self.root, self.cli) as session:
            for csv_name in ("", "run.csv"):
                with self.subTest(csv_name=csv_name):
                    error, result = decode_reply(await session.call_tool("pvsyst_run_simulation", {
                        "project": "Input.PRJ", "variant": "VC0", "csv_name": csv_name,
                        "pdf_name": "run.pdf", "allow_window_creation": False,
                    }))
                    self.assertTrue(error, result)
                    self.assertIn("Simulation preflight: native PDF requires", result)
        self.assertEqual(list(self.results.iterdir()), [])

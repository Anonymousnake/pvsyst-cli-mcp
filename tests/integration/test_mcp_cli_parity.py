"""Exercise transport parity and real stdio without a native provider."""

import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mcp import Client

import pvsyst_auto
from pvsyst_auto.surface import REGISTRY, StudyOperations
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server


class SurfaceParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_operation_reaches_one_identical_service_call_and_response(self):
        cases = {
            "pv_status": ("status", {}),
            "pv_catalog": ("catalog", {"kind": "projects"}),
            "pv_inspect": ("inspect_files", {"paths": ["roof.csv", "site.json"]}),
            "pv_component": ("component", {"action": "inspect", "kind": "OND", "source": "I50.OND"}),
            "pv_design": ("design", {"base_run": "old", "design": {"export_limit_kw": 0}, "pdf": True}),
            "pv_compare": ("compare", {"candidates": [dict(name=n, run_id=n) for n in ("old", "new")]}),
            "pv_run": ("run_native", {"artifact": "input.zip", "preview_only": True, "pdf": {"language": "en"}}),
            "pv_results": ("results", {"run_id": "new", "view": "bom", "routes": [{"kind": "ac"}]}),
            "pv_price": ("reprice", {"study_id": "roof", "pricing": "rate.json",
                                     "bess": {"energy_kwh": 10, "power_kw": 5}}),
            "pv_export": ("export", {"run_id": "old", "destination": "report.md"}),
            "pv_verify": ("verify", {"artifact": "output.zip", "mode": "recompute"}),
        }
        self.assertEqual(cases.keys(), REGISTRY.keys())
        service = Mock()
        with TemporaryDirectory() as root:
            operations = StudyOperations(service, Path(root))
            async with Client(create_server(operations)) as client:
                for name, (method, args) in cases.items():
                    with self.subTest(tool=name):
                        service.reset_mock()
                        getattr(service, method).return_value = dict(status="ok", result=method)
                        result = await client.call_tool(name, args)
                        self.assertFalse(result.is_error)
                        output = StringIO()
                        with patch("sys.stdin", StringIO(json.dumps(args))), redirect_stdout(output):
                            code = main(operations, [name[3:], "--json", "-"])
                        self.assertEqual((code, json.loads(output.getvalue())), (0, result.structured_content))
                        mcp, cli = service.method_calls
                        self.assertEqual(mcp[0], method)
                        self.assertEqual(mcp, cli)


STDIO_FAKE = """
from pvsyst_auto.surface.cli import main

class Service:
    def __init__(self):
        self.calls = 0

    def invoke(self, name, **arguments):
        self.calls += 1
        return dict(status="ok", message=f"{self.calls}:{name}")

raise SystemExit(main(Service()))
"""


class StdioBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, process, frame):
        process.stdin.write(frame + b"\n")
        await process.stdin.drain()
        raw = await asyncio.wait_for(process.stdout.readline(), timeout=30)
        self.assertTrue(raw, "server closed the stream without a reply")
        return json.loads(raw)

    async def test_real_stdio_rejects_duplicate_keys_and_recovers(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        source = Path(pvsyst_auto.__file__).resolve().parents[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", STDIO_FAKE, "mcp-serve", cwd=workspace.name,
            env=dict(os.environ, PYTHONPATH=str(source)), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            hello = await self.exchange(process, (
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25",'
                b'"capabilities":{},"clientInfo":{"name":"offline","version":"1"}}}'
            ))
            self.assertIn("tools", hello["result"]["capabilities"])
            process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            ambiguous = await self.exchange(process, (
                b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"pv_catalog",'
                b'"arguments":{"query":"a","query":"b"}}}'
            ))
            self.assertEqual((ambiguous["id"], ambiguous["error"]["code"]), (2, -32600))
            repeated_id = await self.exchange(process, b'{"jsonrpc":"2.0","id":2,"id":5,"method":"tools/list"}')
            self.assertEqual((repeated_id["id"], repeated_id["error"]["code"]), (None, -32600))
            invalid = await self.exchange(process, b'{"jsonrpc":"2.0","method":"tools/call","id":"\xff"}')
            self.assertEqual(invalid["error"]["code"], -32700)
            valid = await self.exchange(process, (
                b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"pv_status"}}'
            ))
            self.assertEqual(valid["result"]["structuredContent"]["message"], "1:pv_status")
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=15)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                raise
        self.assertEqual(process.returncode, 0)

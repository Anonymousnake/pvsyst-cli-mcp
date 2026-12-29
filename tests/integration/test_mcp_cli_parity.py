"""The SDK, product command and Python adapter must agree at the injected service seam."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from random import Random
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import Client

import pvsyst_auto
from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.domain import ConflictRecord, Hold, HoldSet, Withheld
from pvsyst_auto.surface import REGISTRY, invoke
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from scripts import arch_report


EVIDENCE = "a" * 64
RUN = "b" * 64
STUDY = "c" * 64
PLAN = "d" * 64
BINDING = {"evidence_id": EVIDENCE, "case_id": "case", "authority_id": "owner", "budget": 2}
PLAN_FLAGS = ["--evidence-id", EVIDENCE, "--case-id", "case", "--authority-id", "owner", "--budget", "2"]
VARIANT = {"project": "roof", "variant": "VC0", "year": 2024}
VARIANT_FLAGS = ["--project", "roof", "--variant", "VC0", "--year", "2024"]
CHANGE = {"key": "equipment", "authorization_id": "permit", "change_sha256": "e" * 64}
DIRECT = dict(VARIANT, evidence_id=EVIDENCE, request_id="single", allow_single_launch=True)
REPLAY = {"mode": "replay", "artifact": "study.zip", "run_id": RUN, "request_id": "receiver",
          "allow_single_launch": True}
MULTIPLE = {"mode": "plan_replay", "artifact": "study.zip", "run_ids": [RUN, "e" * 64],
            "case_id": "case", "authority_id": "owner", "budget": 2}

CASES = (
    ("pv_status", {}, ["status"]),
    ("pv_catalog", {"kind": "projects", "query": "roof"}, ["catalog", "--kind", "projects", "--query", "roof"]),
    ("pv_inspect", {"sources": ["survey", "register"]}, ["inspect", "--sources", "survey", "--sources", "register"]),
    ("pv_component", {"action": "qualify", "kind": "PAN", "model": "panel", "evidence_id": EVIDENCE},
     ["component", "--action", "qualify", "--kind", "PAN", "--model", "panel", "--evidence-id", EVIDENCE]),
    ("pv_weather", {"action": "bind", "site": "site", "source": "station", "year": 2024},
     ["weather", "--action", "bind", "--site", "site", "--source", "station", "--year", "2024"]),
    ("pv_load", {"source": "meter", "weather_id": EVIDENCE}, ["load", "--source", "meter", "--weather-id", EVIDENCE]),
    ("pv_plan_design", dict(BINDING, family="fixed_ground", purpose="as_built"),
     ["plan-design", *PLAN_FLAGS, "--family", "fixed_ground", "--purpose", "as_built"]),
    ("pv_plan_revision", dict(BINDING, **VARIANT, changes=[CHANGE]),
     ["plan-revision", *PLAN_FLAGS, *VARIANT_FLAGS, "--changes", "equipment", "permit", CHANGE["change_sha256"]]),
    ("pv_plan_comparison", dict(BINDING, candidate_ids=["one", "two"], policy_id=STUDY),
     ["plan-comparison", *PLAN_FLAGS, "--candidate-ids", "one", "--candidate-ids", "two", "--policy-id", STUDY]),
    ("pv_run", DIRECT, ["run", *VARIANT_FLAGS, "--evidence-id", EVIDENCE, "--request-id", "single", "--allow-single-launch"]),
    ("pv_execute", {"plan_sha256": PLAN}, ["execute", "--plan-sha256", PLAN]),
    ("pv_job", {"job_id": "job"}, ["job", "--job-id", "job"]),
    ("pv_results", {"study_id": STUDY, "detail": "full"}, ["results", "--study-id", STUDY, "--detail", "full"]),
    ("pv_price", {"run_id": RUN, "tariff_id": EVIDENCE}, ["price", "--run-id", RUN, "--tariff-id", EVIDENCE]),
    ("pv_export", {"study_id": STUDY, "destination": "out"}, ["export", "--study-id", STUDY, "--destination", "out"]),
    ("pv_verify", {"artifact": "study.zip", "mode": "integrity"}, ["verify", "--artifact", "study.zip", "--mode", "integrity"]),
)


class FakeStudyService:
    def __init__(self):
        self.calls = []
        self.starts = 0
        self.preview = None

    def invoke(self, name, **arguments):
        self.calls.append((name, arguments))
        result = {"status": "ok", "holds": HoldSet(()), "conflicts": (), "message": name}
        if name.startswith("pv_plan_") or (name == "pv_verify" and arguments["mode"] == "plan_replay"):
            self.preview = PLAN
            return dict(result, status="planned", plan_sha256=PLAN, required_starts=2)
        if name == "pv_execute":
            if arguments["plan_sha256"] != self.preview:
                return dict(result, status="blocked", remedy="Approve the preview hash")
            self.starts += 2
            return dict(result, status="withheld", study_id=STUDY, outcome=Withheld(("meter",)))
        if name == "pv_run" or (name == "pv_verify" and arguments["mode"] == "replay"):
            self.starts += 1
            return dict(result, run_id=RUN)
        if name == "pv_inspect":
            hold = Hold("sensitivity_only", "roof", "plane", ("recommend", "quote", "construct"), ("drawing",), "Survey")
            conflict = ConflictRecord("ref", "installed_contradiction", ("drawing",), ("launch",), "Reconcile")
            return dict(result, status="conflict", evidence_id=EVIDENCE, scope="roof", remedy="Survey",
                        holds=HoldSet((hold,)), conflicts=(conflict,))
        if name == "pv_results":
            return dict(result, tables=({"title": "energy", "columns": ("kWh",), "rows": ((8.25,),)},))
        return result


def cli_call(service, argv, payload=None):
    output = StringIO()
    errors = StringIO()
    with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", StringIO(json.dumps(payload))):
        code = main(service, argv)
    if errors.getvalue():
        raise AssertionError(errors.getvalue())
    return code, json.loads(output.getvalue())


STDIO_FAKE = """
from pvsyst_auto.domain import HoldSet
from pvsyst_auto.surface.cli import main

class Service:
    def __init__(self):
        self.calls = 0

    def invoke(self, name, **arguments):
        self.calls += 1
        return dict(status="ok", holds=HoldSet(()), conflicts=(), message=f"{self.calls}:{name}")

raise SystemExit(main(Service()))
"""


class StdioBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, process, frame):
        process.stdin.write(frame + b"\n")
        await process.stdin.drain()
        raw = await asyncio.wait_for(process.stdout.readline(), timeout=30)
        self.assertTrue(raw, "server closed the stream without a reply")
        return json.loads(raw)

    async def test_installed_cli_evidence_is_reused_by_real_mcp_stdio(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        source = Path(pvsyst_auto.__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(source), PVSYST_WORKSPACE=str(root))
        (root / "survey.txt").write_text("Site: Mesa", encoding="utf-8")
        command = [sys.executable, "-B", "-m", "pvsyst_auto"]
        cli = await asyncio.create_subprocess_exec(*command, "inspect", "--sources", "survey.txt", cwd=root,
                                                   env=env, stdout=asyncio.subprocess.PIPE)
        output, _ = await asyncio.wait_for(cli.communicate(), timeout=30)
        self.assertEqual(cli.returncode, 0, output)
        inspected = json.loads(output)
        self.assertEqual(inspected["facts"][0]["normalized"], "Mesa")
        process = await asyncio.create_subprocess_exec(*command, "mcp-serve", cwd=root, env=env,
                                                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            await self.exchange(process, (
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25",'
                b'"capabilities":{},"clientInfo":{"name":"integration","version":"1"}}}'
            ))
            process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            listing = await self.exchange(process, b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}')
            metrics = arch_report.evaluate_mcp(listing["result"])
            self.assertEqual(metrics["findings"], [])
            self.assertEqual(len(metrics["tools"]), 16)
            self.assertLessEqual(metrics["bytes"], 30000)
            self.assertLessEqual(metrics["schema_depth"], 10)
            params = {"name": "pv_inspect", "arguments": {"evidence_id": inspected["evidence_id"]}}
            request = json.dumps(dict(jsonrpc="2.0", id=3, method="tools/call", params=params)).encode()
            reply = await self.exchange(process, request)
            self.assertEqual(reply["result"]["structuredContent"], inspected)
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), timeout=20)
        self.assertEqual(process.returncode, 0)

    def test_real_service_rejects_paths_outside_the_workspace(self):
        with TemporaryDirectory() as temporary:
            operations = build_operations(root=temporary)
            for name in ("../other.txt", ".pvsyst/cache.txt", "/outside.txt", "sub/../../other.txt"):
                result = invoke(operations, "pv_inspect", dict(sources=[name]))
                self.assertEqual(result["status"], "blocked", name)

    async def test_real_stdio_rejects_ambiguous_approval_and_recovers(self):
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
                b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"pv_status",'
                b'"arguments":{"action":"license","action":"deactivate"}}}'
            ))
            self.assertEqual((ambiguous["id"], ambiguous["error"]["code"]), (2, -32600))
            repeated_id = await self.exchange(process, b'{"jsonrpc":"2.0","id":2,"id":5,"method":"tools/list"}')
            self.assertEqual((repeated_id["id"], repeated_id["error"]["code"]), (None, -32600))
            invalid = await self.exchange(process, b'{"jsonrpc":"2.0","method":"tools/call","id":"\xff"}')
            self.assertEqual(invalid["error"]["code"], -32700)
            listing = await self.exchange(process, b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}')
            self.assertEqual(arch_report.evaluate_mcp(listing["result"])["findings"], [])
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


class SurfaceParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_files_preserve_authority_restrictions_and_stale_remedies(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        order = root / "authorization.txt"
        order.write_bytes(b"Signed owner instruction\nProject: tidal\nInstruction: Design the proposed roof.\n"
                          b"Zero loss comparison basis: Independent meter check")
        (root / "outline.txt").write_bytes(b"Signed owner instruction\nProject: tidal\nStudy only planes: Loft")
        (root / "purchases.txt").write_bytes(b"Export rate: 114 USD/MWh")
        sources = ["outline.txt", "authorization.txt", "purchases.txt"]
        Random(853).shuffle(sources)
        command = ["inspect", "--json", "-"]
        code, inspected = await asyncio.to_thread(cli_call, build_operations(root=root), command,
                                                 dict(project="tidal", sources=sources))
        self.assertEqual(code, 0, inspected.get("remedy"))
        facts = {item["field"]: item for item in inspected["facts"]}
        self.assertEqual(facts["authorization"]["source_id"], order.name)
        self.assertEqual(facts["authorization"]["applicability"], "tidal")
        self.assertEqual(facts["tariff"]["normalized"], 0.114)
        self.assertEqual(len(inspected["holds"]), 4)
        for hold in inspected["holds"]:
            self.assertIn(facts["study_only_authority"]["fact_id"], hold["evidence_ids"])
        binding = dict(evidence_id=inspected["evidence_id"])
        async with Client(create_server(build_operations(root=root))) as client:
            resumed = await client.call_tool("pv_inspect", binding)
            self.assertEqual(resumed.structured_content, inspected)
            reordered = await client.call_tool("pv_inspect", dict(project="tidal", sources=list(reversed(sources))))
            self.assertEqual(reordered.structured_content, inspected)
            wrong = dict(binding, case_id="tidal", authority_id=facts["zero_loss_comparison_basis"]["fact_id"],
                         family="ci_roof", purpose="design", budget=1)
            blocked = await client.call_tool("pv_plan_design", wrong)
            self.assertEqual(blocked.structured_content["status"], "blocked")
            self.assertIn("owner authorization", blocked.structured_content["remedy"])
            correct = dict(wrong, authority_id=facts["authorization"]["fact_id"])
            missing = await client.call_tool("pv_plan_design", correct)
            self.assertEqual(missing.structured_content["status"], "blocked")
            self.assertIn("PAN", missing.structured_content["remedy"])
            for request, detail in ((dict(binding, project="elsewhere"), "scope"), (binding, "stale")):
                if detail == "stale":
                    order.write_bytes(order.read_bytes() + b"\n")
                response = await client.call_tool("pv_inspect", request)
                cli = await asyncio.to_thread(cli_call, build_operations(root=root), command, request)
                self.assertEqual(cli, (3, response.structured_content))
                self.assertIn(detail, response.structured_content["remedy"])

    async def test_revision_without_client_changes_and_comparison_parent_reach_both_transports(self):
        requests = (("pv_plan_revision", dict(BINDING, **VARIANT, baseline_run_id=RUN)),
                    ("pv_plan_comparison", dict(BINDING, candidate_ids=["Amber", "Beryl"], policy_id=STUDY,
                                                baseline_run_id=RUN)))
        sdk, cli = FakeStudyService(), FakeStudyService()
        async with Client(create_server(sdk)) as client:
            for name, payload in requests:
                result = await client.call_tool(name, payload)
                command = [REGISTRY[name].command, "--json", "-"]
                direct = await asyncio.to_thread(cli_call, cli, command, payload)
                self.assertEqual(direct, (0, result.structured_content))
                self.assertEqual(sdk.calls[-1], cli.calls[-1])
                self.assertEqual(sdk.calls[-1][1]["baseline_run_id"], RUN)
                self.assertNotIn("changes", sdk.calls[-1][1])
        self.assertEqual((sdk.starts, cli.starts), (0, 0))

    async def test_every_operation_reaches_one_identical_service_call_and_response(self):
        self.assertEqual(tuple(name for name, _, _ in CASES), tuple(REGISTRY))
        sdk, flags, stdin, python = (FakeStudyService() for index in range(4))
        async with Client(create_server(sdk)) as client:
            for count, (name, arguments, argv) in enumerate(CASES, 1):
                with self.subTest(name=name):
                    response = await client.call_tool(name, arguments)
                    self.assertFalse(response.is_error)
                    expected = invoke(python, name, arguments)
                    code = 3 if name in ("pv_inspect", "pv_execute") else 0
                    self.assertEqual(response.structured_content, expected)
                    self.assertEqual(json.loads(response.content[0].text), expected)
                    self.assertEqual(await asyncio.to_thread(cli_call, flags, argv), (code, expected))
                    command = [argv[0], "--json", "-"]
                    self.assertEqual(await asyncio.to_thread(cli_call, stdin, command, arguments), (code, expected))
                    for service in (sdk, flags, stdin, python):
                        self.assertEqual(len(service.calls), count)
                        self.assertEqual(service.calls[-1], sdk.calls[-1])
                        self.assertEqual(service.calls[-1][0], name)
                        self.assertNotIn("detail", service.calls[-1][1])
                    if name == "pv_results":
                        self.assertEqual(expected["tables"][0]["rows"], [[8.25]])
        self.assertEqual([service.starts for service in (sdk, flags, stdin, python)], [3] * 4)

    async def test_all_preview_paths_wait_for_exact_hash_and_return_the_conclusion(self):
        previews = [(name, arguments) for name, arguments, _ in CASES if name.startswith("pv_plan_")]
        for name, arguments in [*previews, ("pv_verify", MULTIPLE)]:
            with self.subTest(name=name):
                service = FakeStudyService()
                async with Client(create_server(service)) as client:
                    preview = (await client.call_tool(name, arguments)).structured_content
                    self.assertEqual(preview["status"], "planned")
                    self.assertEqual(service.starts, 0)
                    self.assertEqual(len(service.calls), 1)
                    stale = ["execute", "--plan-sha256", "f" * 64]
                    code, blocked = await asyncio.to_thread(cli_call, service, stale)
                    self.assertEqual((code, blocked["status"], service.starts), (3, "blocked", 0))
                    approved = ["execute", "--plan-sha256", preview["plan_sha256"]]
                    code, result = await asyncio.to_thread(cli_call, service, approved)
                    self.assertEqual((code, service.starts), (3, preview["required_starts"]))
                    self.assertEqual(result["outcome"], {"type": "Withheld", "required_evidence": ["meter"]})
                    self.assertEqual([item[0] for item in service.calls], [name, "pv_execute", "pv_execute"])

    async def test_only_explicit_single_launches_spend_without_preview(self):
        service = FakeStudyService()
        async with Client(create_server(service)) as client:
            for name, arguments, _ in CASES:
                if name not in ("pv_run", "pv_execute"):
                    await client.call_tool(name, arguments)
                    self.assertEqual(service.starts, 0)
            for count, (name, arguments) in enumerate((("pv_run", DIRECT), ("pv_verify", REPLAY)), 1):
                result = await client.call_tool(name, arguments)
                self.assertEqual(result.structured_content["run_id"], RUN)
                self.assertEqual(service.starts, count)
                self.assertEqual(service.calls[-1], (name, arguments))

    async def test_invalid_inputs_never_dispatch_on_either_transport(self):
        service = FakeStudyService()
        probes = (
            ("pv_run", dict(DIRECT, allow_single_launch=1)), ("pv_run", dict(DIRECT, budget=1)),
            ("pv_verify", dict(REPLAY, run_ids=[RUN])), ("pv_verify", dict(MULTIPLE, allow_single_launch=True)),
            ("pv_verify", dict(MULTIPLE, budget="2")), ("pv_execute", {"plan_sha256": "bad"}),
            ("pv_inspect", {"sources": ["file"], "evidence_id": EVIDENCE}),
        )
        async with Client(create_server(service)) as client:
            for name, arguments in probes:
                with self.subTest(name=name):
                    response = await client.call_tool(name, arguments)
                    self.assertTrue(response.is_error)
                    argv = [REGISTRY[name].command, "--json", "-"]
                    result = await asyncio.to_thread(cli_call, service, argv, arguments)
                    self.assertEqual(result, (2, response.structured_content))
        self.assertEqual(service.calls, [])
        self.assertEqual(service.starts, 0)

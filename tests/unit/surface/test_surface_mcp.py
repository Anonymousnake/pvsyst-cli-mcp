"""Mechanical checks on the actual SDK listing and direct study requests."""

from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mcp import Client

from pvsyst_auto.surface import REGISTRY, StudyOperations, invoke
from pvsyst_auto.surface.mcp_server import SERVER_INSTRUCTIONS, create_server
from pvsyst_auto.service import _failure
from scripts import arch_report


FORBIDDEN = """
sha256 authority_id owner_grant policy_id evidence_id weather_id load_id tariff_id
allow_single_launch start_limit bind.v1 review.v1 offer_status roof_authority grid_permit
authorizedchange remaining_budget budget_used plan_sha256
""".split()


class SdkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.service = Mock()
        self.root = Path(workspace.name).resolve()
        self.operations = StudyOperations(self.service, self.root)

    async def test_real_default_listing_respects_frozen_policy(self):
        """Gate A measures the full tools/list result, including descriptions and metadata."""
        try:
            expected_version = version("pvsyst-cli-mcp")
        except PackageNotFoundError:
            expected_version = "0.0.0-dev"
        async with Client(create_server(self.operations)) as client:
            self.assertEqual(client.server_info.version, expected_version)
            self.assertEqual(client.instructions, SERVER_INSTRUCTIONS)
            for term in ("pv_catalog", "pv_inspect", "pv_design", "pv_compare", "routing", "provenance",
                         "facts", "assumptions", "defaults", "unverified_items", "厂家官方规格书",
                         'pv_component(action="create")', "无法联网", "现场照片", "遮挡", "azimuth_deg=0", "南半球正北", "pitch_m"):
                self.assertIn(term, SERVER_INSTRUCTIONS)
            listing = await client.list_tools()
        wire = listing.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
        measured = arch_report.evaluate_mcp(json.loads(wire))
        self.assertEqual(measured["tools"], list(REGISTRY))
        self.assertEqual(len(listing.tools), 11)
        self.assertEqual(len(wire), measured["bytes"])
        self.assertLessEqual(len(wire), 14_500)
        self.assertLessEqual(measured["schema_depth"], 8)
        self.assertFalse(measured["findings"])
        public = (wire.decode() + SERVER_INSTRUCTIONS).casefold()
        self.assertEqual([token for token in FORBIDDEN if token in public], [])
        for tool in listing.tools:
            self.assertEqual(tool.input_schema, REGISTRY[tool.name].request.model_json_schema())
            self.assertIs(tool.input_schema["additionalProperties"], False)
        with patch("pvsyst_auto.surface.mcp_server.version", side_effect=PackageNotFoundError):
            self.assertEqual(create_server(self.operations).version, "0.0.0-dev")

    async def test_direct_engineering_scenarios(self):
        """Gate B covers a roof, a tilt comparison, component sourcing and tariff-only pricing."""
        roof = dict(family="ci_roof", site="Mesa.SIT", weather="weather.csv", module="M580", inverter="I50",
                    geometry={"width_m": 40, "depth_m": 30, "tilt_deg": 10}, target_kwp=60,
                    obstacles=[], horizon={"enabled": False}, bifacial={"enabled": False},
                    subarrays=[{"id": "A", "plane_id": "plane-1", "target_kwp": 60}], storage={"battery": "BTR", "energy_kwh": 100})
        options = [{"name": f"south-{tilt}", "design": {"geometry": {"tilt_deg": tilt}}} for tilt in (10, 15)]
        options[0]["routing"] = {"mode": "centralized"}
        plate = dict(model="M580", manufacturer="Example", pmax_w=580, voc_v=51.5, isc_a=14.1,
                     vmp_v=43.3, imp_a=13.4, length_m=2.278, width_m=1.134)
        origins = dict(facts=["weather.csv"], assumptions=["tilt 10°"], defaults=["mismatch 2%"])
        risks = ["Check roof bearing capacity"]
        scenarios = (
            ("pv_design", self.service.design,
             {"design": roof, "pdf": True, "bess": {"energy_kwh": 100}, "routing": {"mode": "centralized"}},
             {"preview_only": False}),
            ("pv_compare", self.service.compare, dict(base=roof, candidates=options),
             dict(preview_only=False)),
            ("pv_catalog", self.service.catalog, dict(kind="batteries", query="BTR"),
             dict(source="all", limit=50, offset=0)),
            ("pv_component", self.service.component, dict(action="create", kind="BTR",
                                                          nameplate=dict(model="LFP-100", manufacturer="Demo", energy_kwh=100)), {}),
            ("pv_price", self.service.reprice, dict(run_id="south-10", pricing={"export_rate": 0.42},
                                                    bess={"energy_kwh": 100}), {}),
            ("pv_results", self.service.results, dict(run_id="south-10", view="bom", routes=[{"kind": "ac"}]),
             dict(offset=0, limit=50)),
            ("pv_export", self.service.export, dict(run_id="south-10", format="pdf"), {}),
        )
        async with Client(create_server(self.operations)) as client:
            for name, method, request, defaults in scenarios:
                with self.subTest(tool=name):
                    method.return_value = dict(status="ok", provenance=origins, unverified_items=risks,
                                               internal_sha256="a" * 64, notes=["ref=" + "B" * 64])
                    result = await client.call_tool(name, request)
                    expected = dict(request, **defaults)
                    if name == "pv_compare":
                        expected["candidates"] = tuple(options)
                    method.assert_called_once_with(self.root, **expected)
                    self.assertFalse(result.is_error)
                    data = result.structured_content
                    self.assertEqual((data["provenance"], data["unverified_items"]), (origins, risks))
                    self.assertEqual(json.loads(result.content[0].text), data)
                    self.assertNotRegex(result.content[0].text, r"[0-9a-fA-F]{64}")

    async def test_all_bad_fields_and_service_failures_are_actionable(self):
        self.service.status.side_effect = TimeoutError("Runtime busy at C:\\private folder\\profile\ntrace")
        async with Client(create_server(self.operations)) as client:
            bad = await client.call_tool("pv_results", dict(offset=-1, limit=0, unknown=True))
            self.assertTrue(bad.is_error)
            self.assertEqual(bad.structured_content["status"], "invalid")
            self.assertCountEqual([item["field"] for item in bad.structured_content["errors"]],
                                  ["run_id", "offset", "limit", "unknown"])
            self.assertFalse(self.service.mock_calls)
            failure = await client.call_tool("pv_status", {})
            self.assertTrue(failure.is_error)
            self.assertEqual(failure.structured_content["status"], "error")
            self.assertEqual(failure.structured_content["errors"], [
                dict(code="TimeoutError", stage="status", field="request", message="Runtime busy at [path]",
                     retryable=True)])
            self.service.status.assert_called_once_with(self.root)
            self.service.inspect_files.return_value = dict(status="error", errors=[
                dict(code="missing", stage="inspect_files", field="paths.0", message="Missing file at /private/input")])
            missing = await client.call_tool("pv_inspect", {"paths": ["input"]})
            item, = missing.structured_content["errors"]
            self.assertEqual((item["message"], item["retryable"]), ("Missing file at [path]", False))
            self.service.status.side_effect = None
            self.service.status.return_value = _failure(ConnectionError("HTTP 302 maintenance"), "design")
            upstream = await client.call_tool("pv_status", {})
            self.assertEqual(upstream.structured_content["errors"][0]["retryable"], True)
            self.assertEqual(upstream.structured_content["errors"][0]["code"], "upstream_unavailable")

    def test_invalid_targets_and_ambiguous_candidates_never_dispatch(self):
        for name, args in (
            ("pv_results", {}), ("pv_results", dict(run_id="r", view="invalid")),
            ("pv_export", dict(study_id="s", run_id="r")),
            ("pv_export", dict(run_id="r", format="invalid")),
            ("pv_component", dict(action="edit", kind="PAN")), ("pv_inspect", {"paths": []}),
            ("pv_design", {"design": {"target_kwp": -1}}),
            ("pv_compare", {"candidates": [{"name": "one", "run_id": "r"}]}),
            ("pv_compare", {"candidates": [{"name": "one"}, {"name": "two", "design": {}, "run_id": "r"}]}),
        ):
            with self.subTest(tool=name):
                self.assertEqual(invoke(self.operations, name, args)["status"], "invalid")
        self.assertFalse(self.service.mock_calls)

    def test_workspace_rejects_escape_linked_files_and_overwrite(self):
        workspace = self.operations.workspace
        target = workspace.root / ".pvsyst/studies/屋顶-1/summary.json"
        with patch("os.link", side_effect=OSError("hard links unavailable")):
            workspace.write_study("屋顶-1", "summary.json", b"{}")
            with self.assertRaises(FileExistsError):
                workspace.write_study("屋顶-1", "summary.json", b"changed")
        self.assertEqual(target.read_bytes(), b"{}")
        self.assertEqual(list(target.parent.iterdir()), [target])
        regular = workspace.root / "regular.json"
        regular.write_bytes(b"public")
        (workspace.root / "link.json").hardlink_to(regular)
        self.assertEqual(workspace.path("link.json").read_bytes(), b"public")
        cloud = Mock(st_mode=regular.stat().st_mode, st_nlink=0, st_file_attributes=0x400, st_reparse_tag=0x9000001A)
        with patch.object(Path, "lstat", return_value=cloud):
            self.assertEqual(workspace.path("regular.json"), regular)
            for tag in (0xA000000C, 0xA0000003):
                cloud.st_reparse_tag = tag
                self.assertRaises(ValueError, workspace.path, "link/file")
        for path in ("../file", "C:/file", "folder/../file", "a:stream", ".pvsyst/file", "nul.txt"):
            with self.subTest(path=path):
                self.assertEqual(invoke(self.operations, "pv_inspect", dict(paths=[path]))["status"], "invalid")
        with self.assertRaises(ValueError):
            workspace.study_path("east/west", "summary.json")
        self.assertFalse(self.service.mock_calls)

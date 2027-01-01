"""CLI flag conversion and exit codes with an isolated service."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from pvsyst_auto.surface import OPERATIONS, StudyOperations
from pvsyst_auto.surface.cli import main


class ProductCliTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.service = Mock()
        self.root = Path(workspace.name).resolve()
        self.operations = StudyOperations(self.service, self.root)

    def command(self, *argv, stdin=""):
        output = StringIO()
        errors = StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", StringIO(stdin)):
            code = main(self.operations, argv)
        return code, output.getvalue(), errors.getvalue()

    def test_help_tracks_the_registry(self):
        for operation in OPERATIONS:
            code, text, errors = self.command(operation.command, "--help")
            self.assertEqual((code, errors), (0, ""))
            for field in operation.request.model_fields:
                self.assertIn("--" + field.replace("_", "-"), text)

    def test_flags_preserve_objects_paths_lists_and_preview(self):
        self.service.design.return_value = {"status": "ok", "run_id": "roof"}
        code, text, errors = self.command("design", "--design", '{"export_limit_kw":0}', "--pricing", "rates.json")
        self.assertEqual((code, json.loads(text)["run_id"], errors), (0, "roof", ""))
        self.service.design.assert_called_once_with(
            self.root, design={"export_limit_kw": 0}, pricing="rates.json", preview_only=False)
        self.service.compare.return_value = {"status": "preview"}
        candidates = [dict(name=n, run_id=n) for n in ("east", "west")]
        code, _, _ = self.command("compare", "--preview-only", "--pricing", '{"export_rate":0.45}',
                                  "--candidates", json.dumps(candidates[0]), "--candidates", json.dumps(candidates[1]))
        self.assertEqual(code, 0)
        self.service.compare.assert_called_once_with(
            self.root, candidates=tuple(candidates), pricing={"export_rate": 0.45},
            objective="energy", preview_only=True)

    def test_pdf_bess_bom_and_pdf_export_flags(self):
        self.service.design.return_value = {"status": "ok"}
        for flag in ((), ("false",), ('{"language":"en"}',)):
            self.assertEqual(self.command("design", "--design", "{}", "--pdf", *flag)[0], 0)
        self.assertEqual([item.kwargs for item in self.service.design.call_args_list], [
            dict(design={}, pdf=value, preview_only=False) for value in (True, False, {"language": "en"})])
        self.service.reset_mock()
        self.assertEqual(self.command("design", "--design", "{}", "--bess", '{"energy_kwh":100}')[0], 0)
        self.service.design.assert_called_once_with(self.root, design={}, bess={"energy_kwh": 100}, preview_only=False)
        self.service.results.return_value = {"status": "ok"}
        self.assertEqual(self.command("results", "--run-id", "r", "--view", "bom", "--routes", '{"kind":"ac"}')[0], 0)
        self.service.results.assert_called_once_with(self.root, run_id="r", view="bom", routes=[{"kind": "ac"}], offset=0, limit=50)
        self.service.export.return_value = {"status": "ok"}
        self.assertEqual(self.command("export", "--run-id", "r", "--format", "pdf")[0], 0)
        self.service.export.assert_called_once_with(self.root, run_id="r", format="pdf")
        self.assertEqual(self.command("design", "--design", "{}", "--pdf", "--pdf")[0], 2)

    def test_battery_and_padded_pdf_cli_flags(self):
        self.service.catalog.return_value = self.service.component.return_value = self.service.design.return_value = {"status": "ok"}
        for args in (("catalog", "--kind", "batteries"), ("component", "--action", "create", "--kind", "BTR", "--nameplate", '{"model":"LFP"}'), ("design", "--design", "{}", "--pdf", " true ")):
            self.assertEqual(self.command(*args)[0], 0)
        self.assertEqual(self.service.mock_calls, [call.catalog(self.root, kind="batteries", source="all", limit=50, offset=0), call.component(self.root, action="create", kind="BTR", nameplate={"model": "LFP"}), call.design(self.root, design={}, pdf=True, preview_only=False)])

    def test_no_overrides_or_ambiguous_json(self):
        for body in ("[]", "{}{}", '{"design":{"x":1,"x":2}}', '{"design":{"target_kwp":NaN}}'):
            self.assertEqual(self.command("design", "--json", "-", stdin=body)[0], 2)
        for flags in (("--query", "a", "--query", "b"), ("--offset", "02"), ("--lim", "1"),
                      ("--json", "-", "--kind", "modules")):
            self.assertEqual(self.command("catalog", *flags, stdin="{}")[0], 2)
        self.assertFalse(self.service.mock_calls)

    def test_runtime_failure_is_structured_and_not_retried(self):
        self.service.run_native.side_effect = RuntimeError("Variant failed to load")
        code, text, _ = self.command("run", "--project", "demo", "--variant", "VC0", "--year", "2026")
        self.assertEqual((code, json.loads(text)["errors"][0]["message"]), (4, "Variant failed to load"))
        self.service.run_native.assert_called_once_with(
            self.root, project="demo", variant="VC0", year=2026, preview_only=False)

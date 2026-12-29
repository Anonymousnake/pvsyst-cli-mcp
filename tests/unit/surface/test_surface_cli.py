"""Product command parsing, presentation and process behavior, with no native runtime."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import runpy
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.domain import HoldSet
from pvsyst_auto.surface import OPERATIONS
from pvsyst_auto.surface.cli import main


class ProductCliTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.invoke.return_value = {"status": "ok", "holds": HoldSet(()), "conflicts": ()}

    def command(self, argv, stdin=""):
        output = StringIO()
        errors = StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", StringIO(stdin)):
            code = main(self.service, argv)
        return code, output.getvalue(), errors.getvalue()

    def test_help_is_generated_for_every_operation(self):
        code, output, errors = self.command(["--help"])
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("pvsyst", output)
        self.assertIn("mcp-serve", output)
        for operation in OPERATIONS:
            self.assertIn(operation.command, output)
            code, help_text, errors = self.command([operation.command, "--help"])
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("--json", help_text)
            for key in operation.request.model_fields:
                self.assertIn("--" + key.replace("_", "-"), help_text)
        self.service.invoke.assert_not_called()

    def test_flags_bind_strict_types_and_repeatable_records(self):
        argv = [
            "plan-revision", "--sources", "drawing", "--sources", "register", "--project", "roof",
            "--variant", "VC0", "--year", "2025", "--case-id", "case", "--authority-id", "owner", "--budget", "2",
            "--changes", "equipment", "permit", "a" * 64, "--changes", "wiring", "consent", "b" * 64,
            "--detail", "full",
        ]
        code, output, errors = self.command(argv)
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(json.loads(output)["status"], "ok")
        self.service.invoke.assert_called_once_with(
            "pv_plan_revision", sources=("drawing", "register"), project="roof", variant="VC0", year=2025,
            case_id="case", authority_id="owner", budget=2,
            changes=({"key": "equipment", "authorization_id": "permit", "change_sha256": "a" * 64},
                     {"key": "wiring", "authorization_id": "consent", "change_sha256": "b" * 64}),
        )

    def test_json_is_a_single_strict_object_not_an_override(self):
        for text in ("", "[]", "null", "{}{}", '{"detail":"full","detail":"compact"}',
                     '{"nested":{"id":1,"id":2}}', '{"foo":NaN}', '{"action":true}'):
            with self.subTest(text=text):
                self.assertEqual(self.command(["status", "--json", "-"], text)[0], 2)
        for extra in (["--detail", "full"], ["--json", "-"], ["--action", "sync"]):
            self.assertEqual(self.command(["status", "--json", "-", *extra], "{}")[0], 2)
        self.service.invoke.assert_not_called()

    def test_integer_flags_use_decimal_json_syntax_not_python_integer_literals(self):
        for value in ("1_00", " 20", "+2", "02", "\u0662"):
            with self.subTest(value=value):
                code, output, errors = self.command(["weather", "--action", "bind", "--source", "source",
                                                     "--site", "site", "--year", value])
                self.assertEqual((code, output), (2, ""))
                self.assertIn("decimal integer", errors)
        self.service.invoke.assert_not_called()

    def test_duplicate_approval_cannot_be_hidden_by_json_escaping(self):
        text = r'{"action":"license","\u0061ction":"activate"}'
        code, output, errors = self.command(["status", "--json", "-"], text)
        self.assertEqual((code, output), (2, ""))
        self.assertIn("duplicate JSON key", errors)
        self.service.invoke.assert_not_called()

    def test_no_legacy_aliases_ambiguous_flags_or_single_value_overrides(self):
        for argv in ([], ["pv_status"], ["audit"], ["size"], ["prepare-series"], ["plan_revision"],
                     ["status", "--det", "full"], ["status", "--detail", "compact", "--detail", "full"],
                     ["inspect", "--json", "file"], ["verify", "--allow-single-launch", "--allow-single-launch"],
                     ["run", "--year", "1.0"], ["execute", "--plan-sha256", "a" * 64, "--budget", "2"]):
            with self.subTest(argv=argv):
                code, output, errors = self.command(argv)
                self.assertEqual((code, output), (2, ""))
                self.assertIn("pvsyst", errors)
        self.service.invoke.assert_not_called()

    def test_dispositions_determine_exit_status_without_reinterpreting_holds(self):
        for status, expected in (("ok", 0), ("pending", 0), ("planned", 0), ("blocked", 3),
                                 ("withheld", 3), ("conflict", 3), ("error", 4)):
            with self.subTest(status=status):
                self.service.invoke.return_value.update(status=status, job_id="job", plan_sha256="a" * 64, required_starts=1)
                code, output, errors = self.command(["status"])
                self.assertEqual((code, errors), (expected, ""))
                self.assertEqual(json.loads(output)["status"], status)

    def test_failed_service_is_not_a_usage_error_or_retried(self):
        self.service.invoke.side_effect = ValueError("internal service detail")
        code, output, errors = self.command(["execute", "--plan-sha256", "f" * 64])
        self.assertEqual((code, errors), (4, ""))
        self.assertEqual(json.loads(output)["status"], "error")
        self.assertNotIn("internal service detail", output)
        self.service.invoke.assert_called_once_with("pv_execute", plan_sha256="f" * 64)

    def test_mcp_serve_reserves_stdout_for_sdk_and_uses_injected_service(self):
        with patch("pvsyst_auto.surface.mcp_server.serve_stdio") as serve:
            self.assertEqual(self.command(["mcp-serve"]), (0, "", ""))
            serve.assert_awaited_once_with(self.service)
            serve.side_effect = OSError("transport failure")
            code, output, errors = self.command(["mcp-serve"])
            self.assertEqual((code, output), (4, ""))
            self.assertIn("OSError", errors)
        self.service.invoke.assert_not_called()

    def test_module_propagates_bootstrap_exit_code(self):
        with patch("pvsyst_auto.bootstrap.main", return_value=3) as bootstrap:
            with self.assertRaises(SystemExit) as exit_request:
                runpy.run_module("pvsyst_auto.__main__", run_name="__main__")
        bootstrap.assert_called_once_with()
        self.assertEqual(exit_request.exception.code, 3)

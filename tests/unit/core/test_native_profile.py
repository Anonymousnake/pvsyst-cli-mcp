"""Tests for PVsyst release profile matching, fallback warnings, and re-exported constants."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from unittest.mock import MagicMock

from pvsyst_auto import validation
from pvsyst_auto.native import headless, profile
from pvsyst_auto.workflows import design
from tests._fixtures import init_workspace
from tests.unit.workflows.test_design_flow import spec as valid_design_spec


class NativeProfileTests(unittest.TestCase):
    def test_verified_81_workspace_and_cli_resolve_without_warning(self):
        for raw in ("PVsyst8.1_Data", Path("C:/work/PVsyst8.1_Data"), "8.1.7", "PVsystCLI 8.1.6 (rev. 49278)"):
            matched, warning = profile.resolve_profile(raw)
            self.assertEqual(matched.family, "8.1")
            self.assertTrue(matched.verified)
            self.assertIsNone(warning)

    def test_unverified_80_and_future_versions_fallback_with_explicit_warning(self):
        p80, warn80 = profile.resolve_profile("PVsyst8.0_Data")
        self.assertEqual(p80.family, "8.0")
        self.assertFalse(p80.verified)
        self.assertIsNotNone(warn80)
        self.assertIn("8.0", warn80)

        p82, warn82 = profile.resolve_profile("PVsyst8.2_Data")
        self.assertEqual(p82.family, "8.1")
        self.assertIsNotNone(warn82)
        self.assertIn("8.2", warn82)

        p74, warn74 = profile.resolve_profile("v8.2.1")
        self.assertEqual(p74.family, "8.1")
        self.assertIsNotNone(warn74)
        self.assertIn("8.2", warn74)

    def test_custom_nonstandard_workspace_falls_back_with_warning_and_fails_basename_check(self):
        for raw in ("PVsyst8.1_Data_backup", r"C:\releases\8.1\custom", Path("C:/releases/8.1/custom")):
            matched, warn = profile.resolve_profile(raw)
            self.assertEqual(matched.family, "8.1")
            self.assertIsNotNone(warn, raw)
        self.assertFalse(profile.is_standard_workspace_basename("PVsyst8.1_Data_backup"))
        self.assertFalse(profile.is_standard_workspace_basename("PVsyst7.4_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.0_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.1_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.2_Data"))

    def test_backward_compatible_constants_stay_in_sync(self):
        self.assertEqual(validation.NATIVE_TEXT, profile.DEFAULT_PROFILE.native_text)
        self.assertEqual(validation.NATIVE_TEXT_OR_SEED, profile.DEFAULT_PROFILE.native_text_or_seed)
        self.assertEqual(validation.HEADLESS_RECORD_VERSION, profile.DEFAULT_PROFILE.headless_record_version)
        self.assertEqual(validation.SYNTH_VERSION, profile.DEFAULT_PROFILE.synth_version)
        self.assertEqual(design.EXPECTED_WORKSPACE_BASENAME, "PVsyst8.1_Data")
        self.assertEqual(headless.SHADING_FLAGS, dict(profile.DEFAULT_PROFILE.shading_flags))

    def test_readonly_layout_allows_pvsyst80_with_warning_and_blocks_v7_and_backup_suffix(self):
        class _Cli:
            def __init__(self, ws: Path, ver: str = "8.2.1") -> None:
                self.workspace = ws
                self._ver = ver

            def version(self, allow_window_creation=None):
                return self._ver

            def license_info(self, allow_window_creation=None):
                return {"status": "TRIAL", "remaining_executions": 0}

            def capabilities(self, allow_window_creation=None):
                return {"run-simulation": True}

            def _require(self, *args, **kwargs):
                return True

            def command_help(self, *args, **kwargs):
                return ""

            def _redact(self, text):
                return text

        with tempfile.TemporaryDirectory() as td:
            ws80 = init_workspace(Path(td) / "PVsyst8.0_Data")
            issues_80, layout_80 = design._readonly_layout(_Cli(ws80))
            self.assertEqual(issues_80, [], issues_80)
            self.assertEqual(layout_80["profile_family"], "8.0")
            self.assertTrue(layout_80["profile_warnings"])

            ws7 = init_workspace(Path(td) / "PVsyst7.4_Data")
            issues_v7, _ = design._readonly_layout(_Cli(ws7))
            self.assertTrue(any(i.get("field") == "workspace" for i in issues_v7), issues_v7)

            ws81 = init_workspace(Path(td) / "PVsyst8.1_Data")
            store = MagicMock()
            store._root.return_value = ws81 / "Projects"
            res = design._design_flow(
                _Cli(ws81, ver="PVsystCLI v8.2.1"),
                store,
                valid_design_spec(new_project="Test82.PRJ"),
                dry_run=True,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["stage"], "native_preflight")
            self.assertTrue(any("8.2" in w for w in res["warnings"]), res["warnings"])

        issues_bad, _ = design._readonly_layout(_Cli(Path("C:/tmp/PVsyst8.1_Data_backup")))
        self.assertTrue(any(i.get("field") == "workspace" for i in issues_bad), issues_bad)


if __name__ == "__main__":
    unittest.main()

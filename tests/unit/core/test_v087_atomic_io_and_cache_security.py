from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.native import _winlaunch_guard as guard
from pvsyst_auto.project import paths as project_paths
from pvsyst_auto.project import transactions
from pvsyst_auto.workflows import _sweep_cache as sweep


class SweepCacheFingerprintTests(unittest.TestCase):
    def test_invalid_fingerprints_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            for fp in ("../" + "a" * 61, "A" * 64, "g" * 64, "abc", "..\\evil" + "a" * 57):
                self.assertIsNone(sweep.load_cached_scenario(workspace, fp))
                with self.assertRaisesRegex(ValueError, "64-character lowercase SHA-256"):
                    sweep.store_cached_scenario(
                        workspace, fingerprint=fp, metrics={"score": 1.0}, scenario_params={}
                    )

    def test_valid_fingerprint_round_trips(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            fp = "a" * 64
            sweep.store_cached_scenario(workspace, fingerprint=fp, metrics={"score": 1.0}, scenario_params={})
            self.assertEqual(sweep.load_cached_scenario(workspace, fp)["metrics"]["score"], 1.0)


class AtomicPublishTests(unittest.TestCase):
    def _make_store(self, root: Path):
        class Store:
            lock = contextlib.nullcontext()
            def _validate_display_name(self, *args): pass
            def _check_project(self, project): pass
            def _path(self, project, variant):
                return root / f"{project}.{variant}"
            def _read(self, path): return b"Comment=old\n"
            def _text(self, raw): return raw.decode(), raw.decode().splitlines(True)
            def _display_name_prefix(self, *args, **kwargs): return b""
        return Store()

    def test_transaction_fsync_failure_leaves_no_partial_variant_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = self._make_store(root)
            (root / "P.VC0").write_bytes(b"Comment=old\n")
            with patch.object(project_paths.os, "fsync", side_effect=OSError("disk full")):
                failed = transactions.run_new_variant_transaction(
                    store, project="P", source_variant="VC0", new_variant="VC1",
                    dry_run=False, build=lambda **kw: {"candidate_text": "Comment=new\n"},
                )
            self.assertEqual(failed["status"], "failed")
            self.assertFalse(failed["variant_created"])
            self.assertEqual([p.name for p in root.iterdir()], ["P.VC0"])

            retried = transactions.run_new_variant_transaction(
                store, project="P", source_variant="VC0", new_variant="VC1",
                dry_run=False, build=lambda **kw: {"candidate_text": "Comment=new\n"},
            )
            self.assertEqual(retried["status"], "created")
            self.assertTrue(retried["variant_created"])
            self.assertEqual((root / "P.VC1").read_bytes(), b"Comment=new\n")

    def test_preserve_workspace_settings_failure_leaves_no_stale_journal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ini_path = root / "PVsystCLI.ini"
            ini_path.write_bytes(b"[System]\r\nDataPath=old\r\n")
            fake_exe = root / "PVsystCLI.exe"
            fake_exe.write_bytes(b"stub")
            policy = type("Policy", (), {"protection": None})()
            token = guard._queue.set(policy)
            self.addCleanup(guard._queue.reset, token)

            with patch.object(guard, "_is_supported", return_value=True), \
                 patch.object(guard, "_profile_ini", return_value=ini_path), \
                 patch.object(guard, "_profile_lock", return_value=contextlib.nullcontext()):
                with patch.object(guard, "_merge", side_effect=UnicodeError("bad encode")):
                    with self.assertRaises(guard.WorkspaceSettingsError):
                        with guard.preserve_workspace_settings(fake_exe, restore=True):
                            pass
                self.assertEqual([p.name for p in root.iterdir() if p.name != "PVsystCLI.exe"], ["PVsystCLI.ini"])

                with patch.object(project_paths.os, "fsync", side_effect=OSError("fsync failed")):
                    with self.assertRaises(guard.WorkspaceSettingsError):
                        with guard.preserve_workspace_settings(fake_exe, restore=True):
                            pass
                self.assertEqual([p.name for p in root.iterdir() if p.name != "PVsystCLI.exe"], ["PVsystCLI.ini"])

                with guard.preserve_workspace_settings(fake_exe, restore=True):
                    self.assertTrue(ini_path.with_suffix(".workspace-recovery").is_file())
                self.assertFalse(ini_path.with_suffix(".workspace-recovery").exists())


if __name__ == "__main__":
    unittest.main()

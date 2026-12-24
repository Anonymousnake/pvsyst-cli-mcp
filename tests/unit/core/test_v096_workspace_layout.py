"""Offline native layout and launch boundary tests."""
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.native.cli import PVsystCLI, PVsystError
from pvsyst_auto.project._workspace_layout import provision_services
from pvsyst_auto.project.paths import create_isolated_workspace, native_workspace_layout


class NativeLayoutTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.ws = create_isolated_workspace(self.root)

    def test_isolated_working_folders_are_not_native_replay_requirements(self):
        for name in ("Other", "Templates", "UserBatch", "UserData", "UserHourly", "UserHourlyParams",
                     "UserImages", "UserOptimization", "UserRecycleBin"):
            (self.ws / name).rmdir()
        self.assertEqual(native_workspace_layout(self.ws)["missing_markers"], [])

    def test_marker_omissions_and_authorized_service_provision(self):
        leaves = ("Projects Sites Meteo Models Results Shadings DataMeas".split() + [
            "ComposPV/" + name for name in "Inverters PVmodules Batteries Clients Gensets Pumps Regulators RegulPmp Sellers".split()])
        self.assertEqual(native_workspace_layout(self.ws)["missing_markers"], [])
        for name in leaves:
            with self.subTest(name=name):
                path = self.ws / name
                path.rmdir()
                if name == "Projects":
                    with self.assertRaisesRegex(ValueError, "Projects directory is missing"):
                        native_workspace_layout(self.ws)
                else:
                    self.assertEqual(native_workspace_layout(self.ws)["missing_markers"], [name])
                self.assertFalse(path.exists())
                path.mkdir()
        for name in ("Sites", "Shadings", "ComposPV/PVmodules", "ComposPV/Sellers"):
            (self.ws / name).rmdir()
        self.assertEqual(set(provision_services(self.ws)), {"Shadings", "ComposPV/Sellers"})
        self.assertEqual(native_workspace_layout(self.ws)["missing_markers"], ["Sites", "ComposPV/PVmodules"])
        self.assertFalse(any(path.is_file() for path in self.ws.rglob("*")))

    def test_workspace_alias_is_canonicalized_after_parent_checks(self):
        with TemporaryDirectory(prefix="Native workspace alias ") as parent:
            workspace = create_isolated_workspace(Path(parent))
            alias = workspace / "Projects" / ".."
            if os.name == "nt":
                import ctypes
                buffer = ctypes.create_unicode_buffer(32768)
                length = ctypes.windll.kernel32.GetShortPathNameW(parent, buffer, len(buffer))
                self.assertTrue(0 < length < len(buffer))
                alias = Path(buffer.value) / workspace.name
            self.assertTrue(alias.samefile(workspace))
            self.assertEqual(PVsystCLI(sys.executable, alias).workspace, workspace.resolve())
            (workspace / "DataMeas").rmdir()
            self.assertEqual(provision_services(alias), ["DataMeas"])
            self.assertEqual(native_workspace_layout(alias)["missing_markers"], [])

    def test_conflict_checked_before_any_provision(self):
        (self.ws / "DataMeas").rmdir()
        bad = self.ws / "ComposPV/RegulPmp"
        bad.rmdir()
        bad.write_text("existing")
        with self.assertRaisesRegex(ValueError, "RegulPmp"):
            provision_services(self.ws)
        self.assertFalse((self.ws / "DataMeas").exists())
        self.assertEqual(bad.read_text(), "existing")

    def test_existing_library_is_not_repaired(self):
        (self.ws / "Projects/Existing.PRJ").write_text("unrelated")
        (self.ws / "Shadings").rmdir()
        self.assertEqual(provision_services(self.ws), [])
        self.assertFalse((self.ws / "Shadings").exists())

    def test_parent_and_leaf_junction_rejected(self):
        target = self.root / "unrelated"
        target.mkdir()
        for folder in ("ComposPV/Batteries", "ComposPV"):
            path = self.ws / folder
            path.rename(path.with_name(path.name + "_saved"))
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(path))
            else:
                path.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "junction"):
                provision_services(self.ws)
            with self.assertRaisesRegex(ValueError, "junction"):
                create_isolated_workspace(path)
            with self.assertRaisesRegex(ValueError, "junction"):
                PVsystCLI(sys.executable, path)
            self.assertEqual(list(target.iterdir()), [])

    def test_exit_zero_workspace_failure_keeps_inventory_even_with_output(self):
        (self.ws / "ComposPV/Clients").rmdir()
        cli = PVsystCLI(sys.executable, self.ws)
        output = self.ws / "Results/out.csv"

        def fake(*args, **kwargs):
            output.write_text("partial")
            return subprocess.CompletedProcess([], 0, "Loading workspace example failed\nSimulation done in 0min 1sec", "")

        with patch.object(cli, "list_projects", return_value=["Run.PRJ"]), \
                patch.object(cli, "list_variants", return_value=["VC0"]), patch.object(cli, "_checked_run", side_effect=fake):
            cli.preflight_run_simulation("Run.PRJ", "VC0", out_csv=output)
            self.assertFalse(output.exists())
            with self.assertRaisesRegex(PVsystError, "ComposPV/Clients") as caught:
                cli.run_simulation("Run.PRJ", "VC0", out_csv=output)
        record = caught.exception.launch_diagnostics[-1]
        self.assertEqual(record["exit_code"], 0)
        self.assertIn("ComposPV/Clients", record["workspace_markers"]["missing_markers"])
        self.assertFalse((self.ws / "ComposPV/Clients").exists())

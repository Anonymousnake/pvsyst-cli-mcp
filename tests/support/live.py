"""Licensed test workspace, profile checks and isolated replay of a single exported run."""

from dataclasses import asdict
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.bootstrap import build_service
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.native.engine import WindowsEngine
from pvsyst_auto.verify import read_runs
from tests.support import plant


class LiveStudy(unittest.TestCase):
    extensions = ()

    def setUp(self):
        self.assert_no_process()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.executable = Path(os.environ["ProgramFiles"]) / "PVsyst8.1.7" / "PVsystCLI.exe"
        engine = WindowsEngine(self.executable, self.root / "designer")
        self.service = build_service(engine, extensions=self.extensions)
        self.profile = engine.transport.profile
        self.original_profile = self.profile_settings()
        self.addCleanup(self.check_profile)
        self.addCleanup(self.assert_no_process)
        self.launched = []
        dispatch = PVsystCLI.dispatch

        def record(transport, simulation, resumed):
            self.launched.append(simulation.workspace)
            return dispatch(transport, simulation, resumed)

        dispatch_patch = patch.object(PVsystCLI, "dispatch", record)
        dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)

    def assert_no_process(self):
        listing = subprocess.check_output(["tasklist", "/FI", "IMAGENAME eq PVsystCLI.exe", "/FO", "CSV", "/NH"])
        self.assertNotIn(b'"pvsystcli.exe"', listing.lower())

    def profile_settings(self):
        return re.sub(r"(?m)^NRun=\d+\r?$", "NRun=", self.profile.read_text(encoding="utf-16"))

    def check_profile(self):
        self.assertFalse(self.profile.with_suffix(".ini.pending").exists())
        self.assertTrue(self.profile_settings() == self.original_profile, "Admin profile was not restored")

    def check_receipt(self, receipt, *, devices, tilt):
        model = receipt.execution.model
        self.assertEqual(receipt.saved_model.model_id, model.model_id)
        self.assertEqual(receipt.saved_model.topology, model.spec.wiring.topology)
        self.assertEqual(len(receipt.saved_model.inverters), devices)
        self.assertEqual(len(receipt.saved_model.topology.strings), devices * 3)
        self.assertEqual(receipt.saved_model.losses, model.losses)
        self.assertEqual(model.spec.planes[0].tilt_deg, tilt)
        self.assertEqual(model.spec.planes[0].azimuth_deg, 0)
        self.assertEqual(receipt.readback.sfi_variables.count("viWindVel"), 1)
        series = {channel.variable: channel for channel in receipt.readback.series}
        for variable, unit in (("E_Grid", "kWh"), ("EOutInv", "kWh"), ("WindVel", "m/s")):
            self.assertEqual(series[variable].unit, unit)
            self.assertEqual(len(series[variable].samples), 8760)
            self.assertEqual(series[variable].timestamps_utc, series["E_Grid"].timestamps_utc)
        self.assertEqual(series["WindVel"].samples, (2., 3., 4.) * 2920)
        grid = series["E_Grid"].samples
        excess = sum(export > output + 0.001 or output > 20 * devices + 0.001
                     for export, output in zip(grid, series["EOutInv"].samples, strict=True))
        self.assertEqual(excess, 0)
        self.assertGreater(math.fsum(grid), 0)

    def design_inputs(self, *, roof=False):
        for doc in plant.documents(roof=roof):
            (self.root / doc.name).write_bytes(doc.data)
        project = plant.design(roof=roof)
        geometry = {k: v for k, v in asdict(project.geometry[0]).items() if v is not None and v != ()}
        return dict(family=project.family, geometry=geometry, site="Station.json",
                    module="Panel.PAN", inverter="Grid.OND", weather="Weather.csv", documents=["Wiring.csv"])

    def ok(self, result):
        self.assertEqual(result["status"], "ok", result.get("errors"))
        return result

    def export_run(self, result, *, destination=None):
        key = self.ok(result)["run_id"]
        exported = self.ok(self.service.export(self.root, run_id=key, format="zip", destination=destination))
        archive = (self.root / exported["path"]).read_bytes()
        run, = read_runs(archive)
        self.assertEqual(run.metadata["run_id"], key)
        self.assertEqual(run.inputs["Field.SFI"].count(b"viWindVel"), 1)
        return archive, run

    def replay(self, archive, run):
        receiver = self.root / ("receiver-" + run.metadata["run_id"])
        receiver.mkdir()
        (receiver / "input.zip").write_bytes(archive)
        service = build_service(WindowsEngine(self.executable, receiver / "native"))
        starts = len(self.launched)
        audit = self.ok(service.verify(receiver, artifact="input.zip", mode="recompute"))
        self.assertEqual((audit["archive_integrity"], audit["engineering_recomputation"]), ("passed", "passed"))
        self.assertEqual(len(self.launched), starts)
        result = self.ok(service.run_native(receiver, artifact="input.zip", study_id="replay"))
        self.assertEqual(len(self.launched), starts + 1)
        self.assertTrue(self.launched[-1].is_relative_to(receiver / "native"))
        self.assertEqual(len(set(self.launched)), len(self.launched))
        exported = self.ok(service.export(receiver, run_id=result["run_id"], format="zip"))
        repeated, = read_runs((receiver / exported["path"]).read_bytes())
        self.assertEqual(repeated.receipt.saved_model, run.receipt.saved_model)
        self.assertTrue(repeated.receipt.readback == run.receipt.readback, "replayed intervals changed")
        self.check_profile()

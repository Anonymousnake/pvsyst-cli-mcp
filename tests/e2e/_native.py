"""Isolated Windows workspace and inputs for opt-in native workflow cases."""
from __future__ import annotations

import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from tests.e2e import test_mcp_full_workflows_e2e as workflows


class NativeWorkflowCase(unittest.TestCase):
    _restore_inis = workflows.RealMcpServerWorkflowsE2E._restore_inis

    def setUp(self):
        setup = workflows.RealMcpServerWorkflowsE2E.setUp
        if os.getenv("PVSYST_CLI") and not (os.getenv("PVSYST_E2E_CLI") or os.getenv("PVSYST_CONTRACT_CLI")):
            with patch.dict(os.environ, PVSYST_E2E_CLI=os.environ["PVSYST_CLI"]):
                setup(self)
        else:
            setup(self)

        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        runtime = Runtime(ServerConfig(cli_path=self.cli, workspace=self.ws,
                                       builtin_components=self.dataro / "ComposPV"))
        self.addCleanup(current_runtime.reset, current_runtime.set(runtime))
        self.client = runtime.client()

    def seed_components(self, tag: str, model_suffix: str, *, three_mppt: bool = False) -> tuple[str, str]:
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet

        pan = synthesize_pan_from_datasheet(
            manufacturer="E2E", model="Mod550" + model_suffix, pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        if three_mppt:
            power, trackers, inputs, current, peak, euro = 30.0, 3, 6, 90.0, 98.4, 98.0
        else:
            power, trackers, inputs, current, peak, euro = 50.0, 4, 8, 120.0, 98.5, 98.1
        inverter = f"Inv{power:g}"
        ond = synthesize_ond_from_datasheet(
            manufacturer="E2E", model=inverter + model_suffix, pnom_ac_kw=power, pmax_ac_kw=power,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=trackers, nb_inputs=inputs, idc_max_a=current, effic_max_pct=peak, effic_euro_pct=euro,
        )[0]
        pan_name, ond_name = f"Mod550_{tag}.PAN", f"{inverter}_{tag}.OND"
        for folder, name, text in (("PVModules", pan_name, pan), ("Inverters", ond_name, ond)):
            directory = self.ws / "ComposPV" / folder
            directory.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(text, encoding="utf-8")
        return pan_name, ond_name


def poll_until_done(poll_fn, job_id: str, *, timeout_s: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        last = poll_fn(job_id)
        status = last.get("job_status") or last.get("status")
        if status in ("completed", "failed", "needs_attention"):
            return last
        time.sleep(0.5)
    raise TimeoutError(f"Background job {job_id} did not finish within {timeout_s}s; last={last}")


def lwpolyline_dxf(layer: str, points: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1"]
    for east, north in points:
        lines.extend(["10", f"{east:.4f}", "20", f"{north:.4f}"])
    return "\n".join(lines)


def write_gable_dxf(path: Path) -> None:
    entities = "\n".join([
        lwpolyline_dxf("ROOF_EAST", [(16.0, 0.0), (32.0, 0.0), (32.0, 24.0), (16.0, 24.0)]),
        lwpolyline_dxf("ROOF_EAST", [(22.0, 10.0), (26.0, 10.0), (26.0, 14.0), (22.0, 14.0)]),
        lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")

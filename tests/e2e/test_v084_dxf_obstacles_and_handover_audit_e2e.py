"""Opt-in live Windows PVsystCLI E2E acceptance for v0.84.0 DXF obstacle/exclusion multi-plane roofs and delivery audit ledgers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tests.e2e import test_mcp_full_workflows_e2e as workflows


def _lwpolyline_dxf(layer: str, points: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1"]
    for x, y in points:
        lines.extend(["10", f"{x:.4f}", "20", f"{y:.4f}"])
    return "\n".join(lines)


def _write_gable_with_obstacles_dxf(path: Path) -> None:
    entities = "\n".join([
        _lwpolyline_dxf("ROOF_EAST", [(16.0, 0.0), (32.0, 0.0), (32.0, 24.0), (16.0, 24.0)]),
        _lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
        # Rooftop HVAC obstacle on EastSlope + maintenance walkway exclusion across WestSlope
        _lwpolyline_dxf("HVAC_OBS", [(22.0, 10.0), (25.0, 10.0), (25.0, 13.0), (22.0, 13.0)]),
        _lwpolyline_dxf("WALKWAY", [(6.0, 10.0), (10.0, 10.0), (10.0, 14.0), (6.0, 14.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


class RealV084DxfObstaclesAndHandoverAuditE2E(unittest.TestCase):
    _restore_inis = workflows.RealMcpServerWorkflowsE2E._restore_inis

    def setUp(self):
        setup = workflows.RealMcpServerWorkflowsE2E.setUp
        if os.getenv("PVSYST_CLI") and not (os.getenv("PVSYST_E2E_CLI") or os.getenv("PVSYST_CONTRACT_CLI")):
            with patch.dict(os.environ, PVSYST_E2E_CLI=os.environ["PVSYST_CLI"]):
                setup(self)
        else:
            setup(self)

        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        runtime = Runtime(ServerConfig(
            cli_path=self.cli, workspace=self.ws,
            builtin_components=self.dataro / "ComposPV",
        ))
        self.addCleanup(current_runtime.reset, current_runtime.set(runtime))
        self.client = runtime.client()

    def _seed_pan_ond(self) -> tuple[str, str]:
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet

        pan_txt = synthesize_pan_from_datasheet(
            manufacturer="E2E", model="Mod550V84", pnom_w=550.0, vmp_v=41.8, imp_a=13.16,
            voc_v=49.8, isc_a=13.95, width_m=1.134, height_m=2.278, depth_m=0.030,
            n_cells_s=72, n_cells_p=2, vmax_iec_v=1500.0,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="E2E", model="Inv50V84", pnom_ac_kw=50.0, pmax_ac_kw=50.0,
            vmpp_min_v=200.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
            nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        pan_dir = self.ws / "ComposPV" / "PVModules"
        ond_dir = self.ws / "ComposPV" / "Inverters"
        pan_dir.mkdir(parents=True, exist_ok=True)
        ond_dir.mkdir(parents=True, exist_ok=True)
        (pan_dir / "Mod550_v084.PAN").write_text(pan_txt, encoding="utf-8")
        (ond_dir / "Inv50_v084.OND").write_text(ond_txt, encoding="utf-8")
        return "Mod550_v084.PAN", "Inv50_v084.OND"

    def test_v084_dxf_obstacles_gable_house_and_delivery_audit_e2e(self):
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.workflows.engineering_delivery import build_delivery

        pan_name, ond_name = self._seed_pan_ond()
        user_data = self.ws / "UserData"
        user_data.mkdir(parents=True, exist_ok=True)
        _write_gable_with_obstacles_dxf(user_data / "v084_gable_obs.dxf")

        house_spec = HouseTaskRequest(
            new_project="V084DxfObs.PRJ",
            variant_name="V084 DXF Gable Obstacles",
            site_name="Geneva_MN90.SIT",
            met_name="Geneva_MN90_SYN.MET",
            year=1990,
            pan_name=pan_name,
            ond_name=ond_name,
            shading_mode="module_layout",
            report_pdf=False,
            auto_layout={
                "mode": "roof_flush",
                "gable_ridge_axis": "y",
                "dxf_name": "v084_gable_obs.dxf",
                "dxf_layers": {"obstacles": "HVAC_OBS", "exclusions": "WALKWAY"},
                "planes": [
                    {
                        "name": "EastSlope",
                        "dxf_layer": "ROOF_EAST",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": -90.0,
                        "setback_m": 0.5,
                    },
                    {
                        "name": "WestSlope",
                        "dxf_layer": "ROOF_WEST",
                        "eave_height_m": 6.0,
                        "roof_tilt_deg": 15.0,
                        "roof_azimuth_deg": 90.0,
                        "setback_m": 0.5,
                    },
                ],
                "orientation": "landscape",
                "modules_per_string": 10,
            },
        )
        done = pvsyst_run_house_task(spec=house_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertTrue(done.get("native_consumption_verified"), done)
        summary = done.get("auto_layout_summary") or {}
        cad_cov = summary.get("cad_coverage") or {}
        self.assertGreaterEqual(cad_cov.get("dxf_obstacles_extracted", 0), 1, cad_cov)
        self.assertGreaterEqual(cad_cov.get("dxf_exclusions_extracted", 0), 1, cad_cov)

        # Build verified delivery ZIP and inspect redacted audit ledgers inside engineering/summary.json & physical.json
        from pvsyst_auto.api.context import variant_store

        delivery = build_delivery(
            variant_store(),
            result=done,
            spec=house_spec.model_dump(exclude_none=True),
            filename="v084_gable_audit.zip",
            dry_run=False,
        )
        self.assertIn(delivery.get("status"), ("created", "partial"), delivery)
        zip_path = self.ws / delivery["artifact"]
        self.assertTrue(zip_path.is_file(), zip_path)
        with ZipFile(zip_path, "r") as zf:
            eng_summary = json.loads(zf.read("engineering/summary.json").decode("utf-8"))
            eng_physical = json.loads(zf.read("engineering/physical.json").decode("utf-8"))
            sum_body = eng_summary.get("engineering_summary") or eng_summary
            phys_body = eng_physical.get("physical_inventory") or eng_physical
            self.assertIn("cad_coverage", sum_body, sum_body)
            self.assertIn("gable_ridge", sum_body, sum_body)
            self.assertIn("cad_coverage", phys_body, phys_body)
            self.assertNotIn(str(self.ws), json.dumps(eng_summary))


if __name__ == "__main__":
    unittest.main()

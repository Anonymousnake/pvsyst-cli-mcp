"""Opt-in live Windows PVsystCLI E2E acceptance for v0.84.0 DXF obstacle/exclusion multi-plane roofs and delivery audit ledgers."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from zipfile import ZipFile

from tests.e2e._native import NativeWorkflowCase, lwpolyline_dxf


def _write_gable_with_obstacles_dxf(path: Path) -> None:
    entities = "\n".join([
        lwpolyline_dxf("ROOF_EAST", [(16.0, 0.0), (32.0, 0.0), (32.0, 24.0), (16.0, 24.0)]),
        lwpolyline_dxf("ROOF_WEST", [(0.0, 0.0), (16.0, 0.0), (16.0, 24.0), (0.0, 24.0)]),
        # Rooftop HVAC obstacle on EastSlope + maintenance walkway exclusion across WestSlope
        lwpolyline_dxf("HVAC_OBS", [(22.0, 10.0), (25.0, 10.0), (25.0, 13.0), (22.0, 13.0)]),
        lwpolyline_dxf("WALKWAY", [(6.0, 10.0), (10.0, 10.0), (10.0, 14.0), (6.0, 14.0)]),
    ])
    dxf = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{entities}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(dxf, encoding="ascii")


class RealV084DxfObstaclesAndHandoverAuditE2E(NativeWorkflowCase):
    def test_v084_dxf_obstacles_gable_house_and_delivery_audit_e2e(self):
        from pvsyst_auto.api.schemas import HouseTaskRequest
        from pvsyst_auto.api.simulation import pvsyst_run_house_task
        from pvsyst_auto.workflows.engineering_delivery import build_delivery

        pan_name, ond_name = self.seed_components("v084", "V84")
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

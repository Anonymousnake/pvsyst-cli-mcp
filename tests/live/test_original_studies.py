"""Licensed studies with shuffled circuit registers, export controls and shared MPPTs."""

import asyncio
import json
import math
import os
from random import Random
import re
import subprocess
import sys

from mcp import Client

from pvsyst_auto.surface import StudyOperations
from pvsyst_auto.surface.mcp_server import create_server
from tests.support import plant
from tests.support.live import LiveStudy


async def mcp_call(operations, name, arguments):
    async with Client(create_server(operations)) as client:
        response = await client.call_tool(name, arguments)
    return response.structured_content


class OriginalStudyTests(LiveStudy):
    def inputs(self, *, roof=False):
        design = self.design_inputs(roof=roof)
        design.update(approved_capacity_kw=20 if roof else 40, losses={"mismatch": 0.01})
        if roof:
            design["geometry"] = [
                dict(plane_id=name, tilt_deg=12, azimuth_deg=azimuth, width_m=columns + 0.1, depth_m=rows * 1.8,
                     elevation_m=8, pitch_m=10, module_rows=rows, table_columns=columns, origin_m=[origin, 0])
                for name, azimuth, columns, rows, origin in (("East", -90, 18, 2, 0), ("West", 90, 16, 1, 30))
            ]
            inverter = plant.INVERTER.replace(b"NbInputs=3", b"NbInputs=4").replace(b"NbMPPT=1", b"NbMPPT=2")
            (self.root / "Grid.OND").write_bytes(inverter)
            runs = [f"S{i}-{j},{name},Mono361,{count},INV1,{i}"
                    for i, (name, count, strings) in enumerate((("East", 18, 2), ("West", 16, 1)), 1)
                    for j in range(strings)]
        else:
            design["geometry"].update(tilt_deg=22, depth_m=20)
            design["export_limit_kw"] = 27.5
            runs = [f"S{i}-{j},South,Mono361,18,INV{i},1" for i in (1, 2) for j in range(3)]
        Random(7183).shuffle(runs)
        register = "string,plane,module,count,inverter,mppt\n" + "\n".join(runs)
        (self.root / "Wiring.csv").write_bytes(register.encode())
        return design

    def mcp(self, name, **arguments):
        operations = StudyOperations(self.service, self.root)
        return self.ok(asyncio.run(mcp_call(operations, name, arguments)))

    def check_native(self, result, *, roof=False, tilt=22, limit=27.5):
        archive, run = self.export_run(result)
        receipt = run.receipt
        for doc in run.documents.values():
            self.assertEqual((self.root / doc.name).read_bytes(), doc.data)
        text = run.inputs["Field.VC0"].decode("utf-8-sig")
        scene = run.inputs["Field.SHD"].decode("utf-8-sig").strip()
        self.assertIn(scene, text)
        model = receipt.execution.model
        self.assertEqual(receipt.saved_model.topology, model.spec.wiring.topology)
        if roof:
            self.assertEqual({plane.azimuth_deg for plane in model.spec.planes}, {-90, 90})
            self.assertEqual(len(receipt.saved_model.inverters), 1)
            self.assertEqual({item.mppt for item in receipt.saved_model.topology.strings}, {1, 2})
            self.assertEqual({item.module_count for item in receipt.saved_model.topology.strings}, {16, 18})
            for token in ("NoOrient=1", "NoOrient=2", "DAzimut=-90.000000", "DAzimut=90.000000"):
                self.assertIn(token, scene)
            self.assertIn("SubArrayId=0", text)
            self.assertIn("MPPTNode Start;", text)
            self.assertNotIn("PLimGrid=", text)
        else:
            self.assertEqual(model.spec.planes[0].tilt_deg, tilt)
            self.assertRegex(text, rf"(?m)^\s*PLimGrid={re.escape(str(float(limit)))}0*\s*$")
            self.assertIn("Flags=$05000000", text)
        readings = {item.variable: item.samples for item in receipt.readback.series}
        grid, ac = readings["E_Grid"], readings["EOutInv"]
        self.assertEqual(len(grid), 8760)
        self.assertGreater(math.fsum(grid), 0)
        excess = sum(export > output + .001 or output > (20 if roof else 40) + .001
                     for export, output in zip(grid, ac, strict=True))
        self.assertEqual(excess, 0)
        if not roof:
            self.assertLessEqual(max(grid), limit + .001)
            self.assertGreaterEqual(max(grid), limit - .01)
        self.replay(archive, run)
        return receipt

    def test_ground_export_control_and_child(self):
        result = self.mcp("pv_design", design=self.inputs())
        parent = self.check_native(result)
        child = self.mcp("pv_design", base_run=result["run_id"], design={"geometry": {"tilt_deg": 24}})
        revised = self.check_native(child, tilt=24)
        self.assertEqual(child["base_run"], result["run_id"])
        self.assertEqual(revised.saved_model.topology, parent.saved_model.topology)
        self.assertEqual(len(self.launched), 4)

    def test_shared_inverter_on_opposed_roof_planes(self):
        design = self.inputs(roof=True)
        east, west = design["geometry"]
        changes = {"geometry": [dict(east, tilt_deg=15), west]}
        candidates = [dict(name="Copper", design={}), dict(name="Willow", design=changes)]
        result = self.mcp("pv_compare", base=design, candidates=candidates, objective="year1_revenue", study_id="roof")
        self.assertIsNone(result["recommendation"])
        self.assertFalse(result["ranking"])
        self.assertEqual(len(self.launched), 2)
        for row, tilt in zip(result["candidates"], (12, 15), strict=True):
            receipt = self.check_native(row, roof=True)
            angles = {p.plane_id: p.tilt_deg for p in receipt.execution.model.spec.planes}
            self.assertEqual(angles, {"East": tilt, "West": 12})

    def test_shuffled_registers_wiring_loss_and_comparison_archive(self):
        design = self.inputs()
        design["geometry"]["tilt_deg"] = 20
        design["export_limit_kw"] = 26
        result = self.mcp("pv_compare", study_id="losses", base=design, objective="year1_revenue",
                          pricing=dict(currency="USD", import_rate=0.18, export_rate=0.08),
                          candidates=[dict(name="Juniper", design={"losses": {"wiring_loss": 0.015}}),
                                      dict(name="Reed", design={"losses": {"wiring_loss": 0.08}})])
        self.assertEqual(result["recommendation"], "Juniper")
        self.assertEqual(len(result["ranking"]), 2)
        process = subprocess.run([sys.executable, "-B", "-m", "pvsyst_auto", "results", "--study-id", "losses"],
                                 env=dict(os.environ, PVSYST_WORKSPACE=str(self.root)), cwd=self.root,
                                 capture_output=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr[:500])
        self.assertEqual(json.loads(process.stdout), self.mcp("pv_results", study_id="losses"))
        archive = self.mcp("pv_export", study_id="losses", format="zip")
        audit = self.mcp("pv_verify", artifact=archive["path"], mode="recompute")
        self.assertEqual(audit["engineering_recomputation"], "passed")
        self.assertEqual(len(self.launched), 2)
        for row in result["candidates"]:
            self.check_native(row, tilt=20, limit=26.0)

    def test_incremental_npv_and_tie_with_reused_production(self):
        terms = dict(currency="USD", import_rate=0.18, export_rate=0.08, capex=0, annual_opex=0,
                     discount_rate=0.05, study_years=20)
        original = self.mcp("pv_design", design=self.inputs(), pricing=terms)
        options = [dict(name=name, run_id=original["run_id"]) for name in ("Copper", "Willow")]
        tie = self.mcp("pv_compare", study_id="equal", candidates=options, objective="incremental_npv",
                       reference="Copper")
        self.assertCountEqual(tie["tied"], ["Copper", "Willow"])
        second = tie["candidates"][1]["run_id"]
        self.mcp("pv_price", run_id=second, pricing=dict(terms, capex=1250))
        priced = self.mcp("pv_results", study_id="equal")
        self.assertEqual(priced["recommendation"], "Copper")
        self.assertEqual(priced["tied"], [])
        self.assertEqual(priced["ranking"][0]["value"], 0)
        self.assertAlmostEqual(priced["ranking"][1]["value"], -1250, places=2)
        self.assertEqual(len(self.launched), 1)

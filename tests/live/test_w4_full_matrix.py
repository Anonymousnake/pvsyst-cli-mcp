"""Licensed tilt comparison, transport parity and maintenance extensions."""

import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
import json
from zipfile import ZipFile

from mcp import Client

from pvsyst_auto.decision import TariffSchedule, settle_columnar_year1
from pvsyst_auto.extensions.bess import BessInputs, settle_bess_year1, sweep_bess_batch
from pvsyst_auto.extensions.bom import ElectricalBom, RouteSegment
from pvsyst_auto.surface import StudyOperations
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from pvsyst_auto.verify import read_runs
from tests.support.live import LiveStudy


async def mcp_result(operations):
    async with Client(create_server(operations)) as client:
        response = await client.call_tool("pv_results", {"study_id": "tilts"})
    return response.structured_content


class W4LiveTests(LiveStudy):
    extensions = ("bess", "bom")

    def test_cli_and_mcp_return_identical_live_study_parity(self):
        candidates = tuple(dict(name=f"south-{tilt}", design={"geometry": {"tilt_deg": tilt}}) for tilt in (20, 8))
        terms = dict(currency="USD", import_rate=0.18, export_rate=0.12)
        result = self.ok(self.service.compare(self.root, study_id="tilts", base=self.design_inputs(),
                                              candidates=candidates, pricing=terms))
        self.assertEqual(len(self.launched), 2)
        self.assertEqual(result["recommendation"], "south-20")
        operations = StudyOperations(self.service, self.root)
        output = StringIO()
        with redirect_stdout(output):
            code = main(operations, ("results", "--study-id", "tilts"))
        self.assertEqual(code, 0)
        cli = json.loads(output.getvalue())
        self.assertEqual(cli, asyncio.run(mcp_result(operations)))
        self.assertEqual(cli["ranking"], result["ranking"])
        exported = self.ok(self.service.export(self.root, study_id="tilts", format="zip"))
        data = (self.root / exported["path"]).read_bytes()
        runs = read_runs(data)
        self.assertEqual(len(runs), 2)
        with ZipFile(BytesIO(data)) as package:
            for name in ("report.md", "summary.csv", "comparison.json"):
                self.assertIn(b"south-20", package.read(name))
            for run in runs:
                tilt = {"south-20": 20, "south-8": 8}[run.metadata["name"]]
                self.check_receipt(run.receipt, devices=54, tilt=tilt)
                price = settle_columnar_year1(run.receipt, schedule=TariffSchedule("USD", -420, 0.18, 0.12), load=None)
                self.assertEqual(run.metadata["economics"]["year1_revenue"], price.amount_minor / 100)
                self.replay(package.read(f"runs/{run.metadata['run_id']}.zip"), run)

    def test_live_receipt_bess_settlement_sweep_and_bom_provenance(self):
        _, run = self.export_run(self.service.design(self.root, design=self.design_inputs()))
        receipt = run.receipt
        grid = next(item for item in receipt.readback.series if item.variable == "E_Grid")
        pv = next(item for item in receipt.readback.series if item.variable == "EArray")
        stamps = tuple(datetime.fromtimestamp(stamp, timezone.utc) for stamp in grid.timestamps_utc)
        inputs = BessInputs(1.0, tuple(index // 24 for index in range(len(stamps))),
                            tuple(int(stamp.weekday() >= 5) for stamp in stamps),
                            tuple(stamp.month for stamp in stamps), tuple(stamp.hour for stamp in stamps),
                            pv.samples, (0.0,) * len(stamps), False)
        schedule = TariffSchedule("USD", -420, 0.18, 0.12)
        baseline = settle_columnar_year1(receipt, schedule=schedule, load=None)
        zero = settle_bess_year1(receipt, schedule=schedule, load=None)
        self.assertAlmostEqual(zero.amount_minor, baseline.amount_minor, places=2)
        sweep = sweep_bess_batch(inputs, ((5.0, 5.0, 3, False), (10.0, 5.0, 3, False)))
        self.assertTrue(sweep.screening and not sweep.verified)
        self.assertIsNone(sweep.selected_id)
        self.assertEqual(len(sweep.results), 2)
        self.assertTrue(all(len(item.energy) == 9 for item in sweep.results))
        model = receipt.execution.model
        strings = model.spec.wiring.topology.strings
        inverters = {item.inverter_id: index for index, item in enumerate(model.inverters)}
        segments = []
        for index, assignment in enumerate(strings):
            end = (float(inverters[assignment.inverter_id]), 10.0, 0.0)
            segments.append(RouteSegment("direct", assignment.string_id, assignment.inverter_id,
                                         (float(index), 0.0, 0.0), end))
        for index, inverter in enumerate(model.inverters):
            start = (float(index), 10.0, 0.0)
            segments.append(RouteSegment("ac", inverter.inverter_id, "main-board", start,
                                         (100.0, 100.0, 0.0)))
        bom = ElectricalBom(model, tuple(segments))
        reversed_bom = ElectricalBom(model, tuple(reversed(segments)))
        self.assertEqual(bom, reversed_bom)
        self.assertEqual(bom.model_id, model.model_id)
        self.assertIsNotNone(bom.dc_cable_m)
        self.assertIsNotNone(bom.ac_cable_m)
        self.assertEqual(len(bom.cable_runs), len(segments))

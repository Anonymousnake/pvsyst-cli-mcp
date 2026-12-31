"""Licensed ground and roof studies with saved wiring, native replay and repricing."""

from dataclasses import replace
from unittest.mock import patch

from pvsyst_auto import domain, intake, verify
from pvsyst_auto.decision import TariffSchedule, settle_columnar_year1
from pvsyst_auto.native.engine import WindowsEngine
from tests.support import plant
from tests.support.live import LiveStudy


class VerticalSliceTests(LiveStudy):
    def test_as_built_ground_and_authorized_tilt_revision(self):
        design = self.design_inputs()
        base = self.ok(self.service.design(self.root, design=design))
        archive, parent = self.export_run(base)
        packet = intake.prepare_design(replace(plant.design(), purpose="as_built"), documents=plant.documents())
        installed, *_ = verify.solve(packet, parent.receipt.execution.output.source_sha256)
        self.assertIsInstance(installed.spec.wiring, domain.InstalledWiring)
        self.assertEqual(parent.receipt.saved_model.topology.strings, installed.spec.wiring.topology.strings)
        self.check_receipt(parent.receipt, devices=54, tilt=18)
        self.assertEqual(parent.receipt.observed_loss("IL_Imax").loss_kwh, 0)
        child = self.ok(self.service.design(self.root, base_run=base["run_id"], design={"geometry": {"tilt_deg": 20}}))
        self.assertEqual(child["base_run"], base["run_id"])
        revised_archive, revised = self.export_run(child)
        self.assertEqual(revised.receipt.saved_model.topology, parent.receipt.saved_model.topology)
        self.assertNotEqual(revised.receipt.saved_model.model_id, parent.receipt.saved_model.model_id)
        self.assertEqual(len(self.launched), 2)
        self.check_receipt(revised.receipt, devices=54, tilt=20)
        self.replay(archive, parent)
        self.replay(revised_archive, revised)

    def test_new_commercial_roof_and_tariff_only_reprice(self):
        result = self.ok(self.service.design(self.root, design=self.design_inputs(roof=True)))
        archive, run = self.export_run(result)
        receipt = run.receipt
        self.assertIsInstance(receipt.execution.model.spec.wiring, domain.ProposedWiring)
        self.assertEqual(len(self.launched), 1)
        self.check_receipt(receipt, devices=2, tilt=10)
        scene = run.inputs["Field.SHD"].decode("utf-8-sig").strip()
        variant = run.inputs["Field.VC0"].decode("utf-8-sig")
        self.assertIn(scene, variant)
        self.assertIn("FieldTilt=10.00", variant)
        self.assertIn("FieldAzim=0.00", variant)
        for token in ("DInclin=10.000000", "DAzimut=0.000000", "NoOrient=1", "NModInHeight=6",
                      "NModInWidth=18", "DOrigine=0.000000,0.000000,8.000000"):
            self.assertIn(token, scene)
        self.assertTrue(all(result["provenance"].values()))
        self.assertIn("未核验屋面结构荷载与剖面细节", result["unverified_items"])
        self.assertEqual(run.metadata["unverified_items"], result["unverified_items"])
        report = self.ok(self.service.export(self.root, run_id=result["run_id"]))
        text = (self.root / report["path"]).read_text(encoding="utf-8")
        for item in result["unverified_items"]:
            self.assertIn(item, text)
        self.replay(archive, run)
        with patch.object(WindowsEngine, "convert", side_effect=AssertionError("unexpected weather conversion")):
            terms = dict(currency="USD", import_rate=0.18, export_rate=0.12)
            priced = self.ok(self.service.reprice(self.root, run_id=result["run_id"], pricing=terms))
        _, updated = self.export_run(priced, destination="repriced.zip")
        self.assertEqual(len(self.launched), 2)
        self.assertEqual(updated.receipt, receipt)
        expected = settle_columnar_year1(receipt, schedule=TariffSchedule("USD", -420, 0.18, 0.12), load=None)
        self.assertEqual(priced["economics"]["year1_revenue"], expected.amount_minor / 100)

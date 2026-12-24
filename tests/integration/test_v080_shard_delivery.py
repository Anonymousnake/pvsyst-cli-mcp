"""Exercise shard projection, reconciliation gates and ZIP inventory end to end."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

from pvsyst_auto.workflows.engineering_delivery import build_delivery
from tests._fixtures import init_workspace


class ShardDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_workspace(Path(tmp.name).resolve())
        self.output = self.ws / "Results"
        self.file = self.output / "delivery.zip"
        for folder, name in (("Sites", "Place.SIT"), ("Meteo", "Year.MET"),
                             ("ComposPV/PVmodules", "Mod.PAN"), ("ComposPV/Inverters", "Inv.OND")):
            (self.ws / folder / name).write_bytes(b"fixture")
        self.shards = []
        for name, modules in (("East", 14), ("West", 12)):
            project = name + ".PRJ"
            csv = name + ".csv"
            self.shards.append({"project": project, "zone": name, "csv": csv, "module_count": modules,
                                "dc_kw": modules / 2, "grid_energy_kwh": modules * 500})
            (self.output / csv).write_text(f"Project;{project}\nSimulation variant;{name}.VC0\nGeographical Site;Place.SIT\nWeather data;Year.MET\ndate;E_Grid\n",
                                           encoding="utf-8")
            (self.ws / "Projects" / project).write_text("PVObject_=pvProject\nEnd of PVObject pvProject\n")
            (self.ws / "Projects" / (name + ".VC0")).write_text(
                "PVObject_=pvVCalcul\n  PVObject_SubArray=pvSubArray\n    PVModule=Mod.PAN\n"
                "    GInverter=Inv.OND\n  End of PVObject pvSubArray\nEnd of PVObject pvVCalcul\n")
            (self.ws / "Models" / (name + ".SFI")).write_bytes(b"fixture")
            (self.output / (name + ".pdf")).write_bytes(b"%PDF-fixture")
            optional = {"pdf": name + ".pdf", "sfi": name + ".SFI"}
            for key, ext in (("interactive_3d_preview_name", ".html"), ("dxf_output_name", ".dxf"),
                             ("sld_output_name", ".svg")):
                locator = self.output / (name + ext)
                locator.write_text("example", encoding="utf-8")
                optional[key] = str(locator)
            run = {"status": "completed", "stage": "completed", "working_project": project,
                   "design_digest": "a" * 64, "native_consumption_verified": True,
                   "artifacts": {"csv": str(self.output / csv), **optional}, "plan": {"orientation_count": 2, "site": "Place.SIT", "met": "Year.MET"}}
            (self.output / (name + ".json")).write_text(json.dumps(run), encoding="utf-8")
        (self.output / "merged.csv").write_text("date;E_Grid\n", encoding="utf-8")
        self.summary = {"shard_count": 2, "shards": self.shards, "total_modules": 26,
                        "total_dc_kw": 13, "total_e_grid_kwh": 13000}
        self.result = {"status": "completed", "stage": "completed", "sharding_summary": self.summary,
                       "artifacts": {"merged_csv": "merged.csv"}}

    def build(self, dry_run=False):
        return build_delivery(SimpleNamespace(workspace=self.ws), result=self.result,
                              spec={"new_project": "Plant.PRJ"}, filename=self.file.name, dry_run=dry_run)

    def test_archive_and_plan(self):
        plan = self.build(True)
        self.assertIn("shard_index", plan, plan.get("issues"))
        self.assertEqual(plan["status"], "planned", plan.get("missing_required"))
        self.assertFalse(self.file.exists())
        result = self.build()
        self.assertEqual(result["status"], "created", result.get("issues"))
        self.assertEqual(plan["shard_index"], result["shard_index"])
        self.assertEqual(result["sha256"], hashlib.sha256(self.file.read_bytes()).hexdigest())
        with ZipFile(self.file) as archive:
            index = json.loads(archive.read("shards/index.json"))
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(index, manifest["shard_index"])
            self.assertEqual((26, 13, 13000, True), (index["total_modules"], index["total_installed_dc_kw"],
                                                     index["total_annual_e_grid_kwh"], index["reconciled"]))
            overview = archive.read("shards/OVERVIEW.md").decode()
            for name, row in zip(("East", "West"), index["shards"]):
                self.assertEqual(row["zone_name"], name)
                self.assertEqual(row["orientation_count"], 2)
                self.assertEqual(row["summary_member"], f"shards/{name}.PRJ/engineering/summary.json")
                for role, ext in (("csv", "csv"), ("dxf", "dxf"), ("sld", "svg"), ("preview", "html")):
                    member = f"Results/{name}.{ext}"
                    self.assertEqual(row[f"{role}_member"], member)
                    self.assertIn(member, archive.namelist())
                    self.assertIn("../" + member, overview)
                self.assertIn(row["summary_member"], archive.namelist())
            sums = {name: sha for sha, name in (line.split("  ", 1) for line in
                    archive.read("SHA256SUMS").decode().splitlines())}
            directories = {info.filename for info in archive.infolist() if info.is_dir()}
            self.assertTrue({"DataMeas/", "Shadings/", "ComposPV/Sellers/"} <= directories)
            self.assertTrue(all(archive.getinfo(name).file_size == 0 for name in directories))
            self.assertEqual(set(sums), set(archive.namelist()) - directories - {"SHA256SUMS"})
            for name, sha in sums.items():
                self.assertEqual(sha, hashlib.sha256(archive.read(name)).hexdigest())
            self.assertTrue({"shards/index.json", "shards/OVERVIEW.md"} <= {r["relative"] for r in manifest["files"]})

    def test_mismatches_block_before_publication(self):
        for key, value in (("total_modules", 25), ("installed_dc_kw", 12.8), ("annual_e_grid_kwh", 13100)):
            with self.subTest(key=key):
                self.result["metrics"] = {key: value}
                result = self.build()
                self.assertEqual(result["status"], "blocked")
                self.assertIn("reconciliation failed", " ".join(result["issues"]))
                self.assertFalse(self.file.exists())

    def test_missing_manifest_and_artifact(self):
        (self.output / "East.json").unlink()
        (self.output / "West.svg").unlink()
        result = self.build()
        self.assertEqual(result["status"], "partial", result["issues"])
        index = result["shard_index"]
        self.assertFalse(index["reconciled"])
        self.assertIn("missing run manifest", " ".join(index["reconciliation_notes"]))
        self.assertIsNone(index["shards"][0]["summary_member"])
        self.assertIsNone(index["shards"][1]["sld_member"])

    def test_incomplete_capacity_is_not_assumed_zero(self):
        self.shards[0].pop("module_count")
        index = self.build(True)["shard_index"]
        self.assertFalse(index["reconciled"])
        self.assertIsNone(index["total_modules"])
        self.assertIn("East.PRJ: incomplete", " ".join(index["reconciliation_notes"]))

    def test_small_rounding_differences_reconcile(self):
        self.result["metrics"] = {"installed_dc_kw": 13.04, "annual_e_grid_kwh": 13060}
        self.assertTrue(self.build(True)["shard_index"]["reconciled"])

    def test_host_path_redaction(self):
        self.shards[0]["zone"] = str(self.ws / "private")
        self.build()
        with ZipFile(self.file) as archive:
            for member in ("shards/index.json", "shards/OVERVIEW.md"):
                self.assertNotIn(self.ws.name, archive.read(member).decode())


if __name__ == "__main__":
    unittest.main()

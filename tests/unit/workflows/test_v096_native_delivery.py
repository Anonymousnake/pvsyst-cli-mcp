"""Inspect only locally generated offline delivery fixtures."""
from codecs import BOM_UTF8
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import native_workspace_layout
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.replay import check_archive
from pvsyst_auto.workflows._handover_files import Workspace
from pvsyst_auto.workflows._handover_native import normalize_weather
from pvsyst_auto.workflows.engineering_delivery import build_delivery
from pvsyst_auto.workflows.revision import export_engineering_delivery
from tests._fixtures import init_full_workspace


class WeatherRecordTests(unittest.TestCase):
    def test_anchor_encoding_nested_site_and_binary(self):
        for raw in (b"C:\\station\\M\xe9t.csv", b"\\\\host\\share\\M\xe9t.csv", b"/mnt/weather/M\xe9t.csv"):
            source = (b"PVObject_=pvMeteo\r\n  NomFSource = " + raw + b"\r\n  Comment=NomFSource=C:/stay\r\n"
                      b"  PVObject_SiteMet=pvSite\r\n    NomFSource=/site/stay\r\n  End of PVObject pvSite\r\n"
                      b"End of PVObject pvMeteo\r\n\x00\xff\r\nNomFSource=/tail/stay\r\n")
            self.assertEqual(normalize_weather(source, met=True), source.replace(raw, b"M\xe9t.csv"))
        measured = b"PVObject_=pvMeteo\nVarMeteo, list of values=\nNomFSource=/tail/stay\n"
        self.assertEqual(normalize_weather(measured, met=True), measured)
        for boundary in (b"\x7f\xff", b"\xff\xfe", b"EndTags", b"End of PVObject pvMeteo"):
            header = b"PVObject_=pvMeteo\r\nNomFSource=/station/met.csv\r\n"
            tail = boundary + b"\r\nNomFSource=/station/met.csv\r\n\x00\xff"
            self.assertEqual(normalize_weather(header + tail, met=True), header.replace(b"/station/", b"") + tail)

    def test_unsafe_or_ambiguous_path_fails_closed(self):
        for value in ("C:relative", "C:/folder/", "//host/share", "//?/C:/file.txt", "/folder/../data.csv",
                      "/folder/CON.csv", "/folder/ADS:stream", "C:/folder/na?me.csv", "../escape"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "NomFSource"):
                normalize_weather(f"PVObject_=pvMeteo\nNomFSource={value}\n".encode(), met=True)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ws = init_full_workspace(self.root)
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.files = {
            "Projects/Pack.PRJ": b"PVObject_=pvProject\nEnd of PVObject pvProject\n",
            "Projects/Pack.VC0": BOM_UTF8 + ("PVObject_=pvVCalcul\n  NomFSource=/unrelated/keep\n"
                "  PVObject_MeteoSimul=pvMeteo\n    NomF=Pack.MET\n    NomFSource=C:\\input\\气象.csv\n"
                "  End of PVObject pvMeteo\nEnd of PVObject pvVCalcul\n").encode(),
            "Sites/Pack.SIT": b"site",
            "Meteo/Pack.MET": BOM_UTF8 + b"PVObject_=pvMeteo\r\n  NomFSource=/station/met.csv\r\nEnd of PVObject pvMeteo\r\n"
                              + b"\x00\xff\r\nNomFSource=/station/met.csv\r\n" + b"\x00\xff\x01" * 400000
                              + b"\r\nNomFSource=/station/met.csv\r\n",
            "Results/Pack.csv": (b"Project;Pack.PRJ\nSimulation variant;Pack.VC0\nGeographical Site;Pack.SIT\n"
                                 b"Weather data;Pack.MET\ndate;E_Grid\n"),
            "Results/Pack.pdf": b"%PDF-1.4\n",
        }
        for name, data in self.files.items():
            (self.ws / name).write_bytes(data)
        self.saved = {"site": "Pack", "subarrays": []}
        self.result = dict(operation="engineering_run", status="completed", stage="completed", native_consumption_verified=True,
            working_project="Pack.PRJ", working_variant="VC0", artifacts={"csv": "Pack.csv", "pdf": "Pack.pdf"},
            working_files={Path(name).name: sha256(data).hexdigest() for name, data in self.files.items() if name.startswith("Projects/")},
            design_evidence={"weather": {"site_name": "Pack.SIT", "met_name": "Pack.MET"},
                             "design_input_sha256": {"met_name": sha256(self.files["Meteo/Pack.MET"]).hexdigest()}},
            input_handoff=dict(project="Pack.PRJ", variant="VC0", status="verified", declarations={},
                               saved=self.saved, external_dependencies=[]))

    def build(self, dry_run=False):
        return build_delivery(self.store, result=self.result, spec={}, filename="pack.zip", dry_run=dry_run)

    def test_final_simulation_hashes_supersede_setup_transactions_but_not_conflicting_run_records(self):
        final = self.result.pop('working_files')
        initial = {**final, 'Pack.VC0': sha256(b'earlier setup state').hexdigest()}
        self.result['preview'] = {'simulation': {'working_files': final, 'transactions': [{'result': {'files': initial}}]}}
        self.assertNotEqual('blocked', self.build(dry_run=True)['status'])
        self.result['working_files'] = {'pack.vc0': initial['Pack.VC0']}
        self.assertEqual('blocked', self.build(dry_run=True)['status'])
        del self.result['working_files']
        (self.ws / 'Projects' / 'Pack.VC0').write_bytes(self.files['Projects/Pack.VC0'] + b'\n')
        self.assertEqual('blocked', self.build(dry_run=True)['status'])

    def test_projected_bytes_checksums_links_and_unrelated_extraction(self):
        weather = self.result["design_evidence"]["weather"]
        weather.update(met_sha256=sha256(self.files["Meteo/Pack.MET"]).hexdigest(), met_bytes=len(self.files["Meteo/Pack.MET"]))
        self.result["grid_export_limit"] = {"requested": {"limit_kw": 100}, "observed": {"peak_kw": 100},
                                             "applied": {"variant_sha256": self.result["working_files"]["Pack.VC0"]}}
        before = set(self.ws.rglob("*"))
        planned = self.build(True)
        self.assertEqual(before, set(self.ws.rglob("*")))
        receipt = self.build()
        self.assertIn(receipt["status"], ("created", "partial"), receipt["issues"])
        self.assertEqual(planned["files"], receipt["files"])
        archive_path = self.ws / receipt["artifact"]
        receiver = self.root / "receiver"
        with ZipFile(archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertFalse(manifest["replay_cli_supported"])
            self.assertFalse(manifest["self_contained_native_replay"])
            sums = {name: checksum for checksum, name in (line.split("  ", 1) for line in archive.read("SHA256SUMS").decode().splitlines())}
            self.assertEqual(set(sums), {info.filename for info in archive.infolist() if not info.is_dir()} - {"SHA256SUMS"})
            for name, checksum in sums.items():
                self.assertEqual(sha256(archive.read(name)).hexdigest(), checksum)
            for member in manifest["files"] + manifest["coverage"]:
                if member.get("sha256"):
                    self.assertEqual(sums[member["relative"]], member["sha256"])
                    self.assertEqual(len(archive.read(member["relative"])), member["bytes"])
            summary = json.loads(archive.read("engineering/summary.json"))["engineering_summary"]["design_evidence"]
            self.assertEqual(summary["design_input_sha256"]["met_name"], sums["Meteo/Pack.MET"])
            self.assertEqual(summary["weather"]["met_sha256"], sums["Meteo/Pack.MET"])
            self.assertEqual(summary["weather"]["met_bytes"], len(archive.read("Meteo/Pack.MET")))
            self.assertNotEqual(weather["met_sha256"], sums["Meteo/Pack.MET"])
            self.assertEqual(summary["grid_export_limit"]["applied"]["variant_sha256"], sums["Projects/Pack.VC0"])
            archive.extractall(receiver)
        self.assertEqual(native_workspace_layout(receiver)["missing_markers"], [])
        for name, prefix in (("Meteo/Pack.MET", b"/station/"), ("Projects/Pack.VC0", b"C:\\input\\")):
            self.assertEqual((receiver / name).read_bytes(), self.files[name].replace(prefix, b"", 1))
            (receiver / name).write_bytes(b"receiver edit")
            self.assertEqual((self.ws / name).read_bytes(), self.files[name])

    def test_recorded_hash_and_publication_race_guard_original_bytes(self):
        self.result["grid_export_limit"] = {"observed": {"csv_sha256": "a" * 64}}
        self.assertEqual(self.build()["status"], "blocked")
        self.result.pop("grid_export_limit")
        path = self.ws / "Meteo/Pack.MET"
        self.result["design_evidence"]["weather"]["met_sha256"] = "b" * 64
        self.assertEqual(self.build()["status"], "blocked")
        self.result["design_evidence"]["weather"].pop("met_sha256")
        changed = self.files["Meteo/Pack.MET"].replace(b"/station/", b"/changed/", 1)
        path.write_bytes(changed)
        self.assertEqual(self.build()["status"], "blocked")
        path.write_bytes(self.files["Meteo/Pack.MET"])
        original = Workspace.scan

        def race(workspace, relative, **kwargs):
            if relative == "Meteo/Pack.MET" and kwargs.get("expected") and not kwargs.get("sink"):
                path.write_bytes(changed)
            return original(workspace, relative, **kwargs)

        with patch.object(Workspace, "scan", race):
            self.assertEqual(self.build()["status"], "blocked")
        self.assertFalse((self.ws / "Results/pack.zip").exists())

    def test_revision_rejects_rewrite_and_preserves_portable_replay_identity(self):
        def export():
            with patch("pvsyst_auto.workflows.revision.load_engineering_run", return_value=self.result), \
                    patch("pvsyst_auto.workflows.revision.build_project_handoff", return_value={"status": "verified", "saved": self.saved}):
                return export_engineering_delivery(self.store, manifest_name="Pack_run.json", output_name="revision.zip", dry_run=False)

        blocked = export()
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("NomFSource", str(blocked["issues"]))
        self.assertFalse((self.ws / "Results/revision.zip").exists())
        portable = self.files["Projects/Pack.VC0"].replace(b"C:\\input\\", b"")
        (self.ws / "Projects/Pack.VC0").write_bytes(portable)
        self.result["working_files"]["Pack.VC0"] = sha256(portable).hexdigest()
        receipt = export()
        self.assertEqual(receipt["status"], "exported", receipt["issues"])
        self.assertEqual(check_archive(self.ws / "Results/revision.zip")["status"], "intact")

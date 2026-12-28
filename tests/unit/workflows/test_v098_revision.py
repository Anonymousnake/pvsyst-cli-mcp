"""Synthetic native-only revisions; no installed CLI, database or external fixtures."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.native.inputs import build_sfi
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.replay import check_archive
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows import _native_revision as native
from pvsyst_auto.workflows.revision import export_engineering_delivery, load_engineering_run, run_engineering_task
from tests._fixtures import FakeCliBase, init_workspace


CONTEXT = {"Project": "Lab.PRJ", "Simulation variant": "Lab.VC4",
           "Geographical Site": "Plain.SIT", "Weather data": "Station.MET"}
COLUMNS = ["E_Grid", "EArray", "GlobInc", "IL_Pmax", "PR", "EOutInv"]


@lru_cache(maxsize=2)
def _csv(year):
    rows = [f"{key};{value}" for key, value in CONTEXT.items()]
    rows.extend(["date;" + ";".join(COLUMNS), ";kW;kW;W/m2;kW;ratio;kW"])
    stamp = datetime(year, 1, 1)
    while stamp.year == year:
        rows.append(f"{stamp:%d/%m/%y %H:%M};1;2;500;0;0.8;1.1")
        stamp += timedelta(hours=1)
    return ("\r\n".join(rows) + "\r\n").encode()


class _OfflineRevision(FakeCliBase):
    def run_simulation(self, project, variant, *, out_csv, report_pdf, **kwargs):
        selected = f"{Path(project).stem}.{variant}"
        data = _csv(2024).replace(b"Lab.PRJ", project.encode()).replace(b"Lab.VC4", selected.encode())
        out_csv.write_bytes(data.replace(b";1;2;500;0;0.8;1.1", b";7.2;8;500;0;0.8;7.5"))
        report_pdf.write_bytes(b"%PDF-1.4\n%synthetic\n")
        return {"returncode": 0, "warnings": []}


class NativeRevisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        workspace = init_workspace(Path(temporary.name) / "LabWorkspace")
        self.store = VariantStore(workspace, components=ComponentStore(workspace))
        self.root = self.store.workspace
        self.manifest = self.root / "Results/record.json"
        self.output = self.root / "Results/delivery.zip"
        self.csv = self.root / "Results/hour.csv"
        self.met = self.root / "Meteo/Station.MET"
        self.target = self.root / "Projects/Lab.VC4"
        self.other = self.root / "Projects/Lab.VC0"
        self.source = str(self.root / "inputs" / "sensor.csv")
        self.tail = b"\x00\xff\r\nNomFSource=/payload/unchanged.csv\r\n" + b"z" * 270000
        self.met.write_bytes((
            "\ufeffPVObject_=pvMeteo\r\n  NomF=Station.MET\r\n"
            f"  NomFSource={self.source}\r\n  Comment=NomFSource=not-a-reference\r\n"
            "  DateDebF=01/01/24 00:00\r\n  DateFinF=31/12/24 23:00\r\n"
            "  PVObject_SiteMet=pvSite\r\n    NomF=Plain.SIT\r\n  End of PVObject pvSite\r\n"
            "  VarMeteo, list of=1 TVarSimul\r\n"
        ).encode() + self.tail)
        pan, ond = self._devices()
        files = {"site": ("Sites", "Plain.SIT", b"PVObject_=pvSite\nNomF=Plain.SIT\nSite=Plain\nEnd of PVObject pvSite\n"),
                 "meteo": ("Meteo", "Station.MET", None),
                 "PAN:Cell.PAN": ("ComposPV/PVmodules", "Cell.PAN", pan),
                 "OND:Unit.OND": ("ComposPV/Inverters", "Unit.OND", ond)}
        assets = {}
        for key, (folder, name, data) in files.items():
            path = self.root / folder / name
            if data:
                path.write_bytes(data)
            assets[key] = {"library": "workspace", "folder": folder, "name": name, "sha256": fingerprint(path)}
        arrays = [{"subarray_id": index, "orientation_id": 1, "pan_name": "Cell.PAN", "ond_name": "Unit.OND",
                   "n_inverter": 1, "n_mod_serie": 12, "n_inv_mppt": index, "n_string_ch": index,
                   "independent_mppt": True, "power_sharing_inverter_id": 1, "pnom_ac_in_mppt": 6.0}
                  for index in (1, 2)]
        synth = synthesize_project_and_variant(self.store, site_name="Plain.SIT", met_name="Station.MET", subarrays=arrays)
        (self.root / "Projects/Lab.PRJ").write_bytes(synth["prj_text"].encode())
        self.other.write_bytes(synth["vc0_text"].encode())
        self.target.write_bytes(synth["vc0_text"].replace("Initial simulation", "Loss revision").encode())
        self.csv.write_bytes(_csv(2024))
        pdf = self.root / "Results/native.pdf"
        pdf.write_bytes(b"%PDF-1.4\n%synthetic\n")
        variables = ["vi" + name for name in COLUMNS]
        sfi = build_sfi(self.root / "Models/hour.SFI", variables)
        self.run = {
            "operation": "engineering_revision", "scope": "brownfield_repowering", "schema_version": 1,
            "working_project": "Lab.PRJ", "working_variant": "VC4", "native_consumption_verified": True,
            "status": "needs_review", "dry_run": False, "stage": "completed", "cli_version": "PVsystCLI 8.1.7 (rev. 49382)",
            "source_variant": "VC0", "revision": {"project": "Lab.PRJ", "variant": "VC4", "sha256": fingerprint(self.target)},
            "year": 2024, "hourly_rows": 8784, "numeric_columns": COLUMNS.copy(), "native_context": CONTEXT.copy(),
            "working_files": self.store.inspect_project("Lab.PRJ")["files"], "database_references": [],
            "input_assets": assets, "input_handoff": self._handoff(),
            "artifacts": {"manifest": str(self.manifest), "csv": str(self.csv), "pdf": str(pdf), "sfi": str(sfi)},
            "output_definition": {"name": sfi.name, "sha256": fingerprint(sfi), "generic_reference": False,
                                  "variables": variables},
            "result_files": {"csv": fingerprint(self.csv), "pdf": fingerprint(pdf)},
            "metrics": {"complete_year": True, "rows": 8784, "year": 2024, "step_minutes": 60,
                        "sha256": fingerprint(self.csv)},
        }
        self._save()
        scope_patch = patch.object(native, "_add_scope", wraps=native._add_scope)
        self.scope = scope_patch.start()
        self.addCleanup(scope_patch.stop)

    def _handoff(self):
        result = build_project_handoff(self.store, project="Lab.PRJ", variant="VC4")
        self.assertNotEqual(result["status"], "blocked", result.get("issues"))
        return result

    def _save(self):
        self.manifest.write_text(json.dumps(self.run), encoding="utf-8")

    def _rebind_models(self):
        self.run["working_files"] = self.store.inspect_project("Lab.PRJ")["files"]
        self.run["revision"]["sha256"] = fingerprint(self.target)
        self.run["input_handoff"] = self._handoff()
        self.run["input_assets"]["meteo"]["sha256"] = fingerprint(self.met)
        self._save()

    def _export(self, **kwargs):
        args = {"manifest_name": self.manifest.name, "output_name": self.output.name, "native_handover": True}
        return export_engineering_delivery(self.store, **{**args, **kwargs})

    def _blocked(self, **kwargs):
        result = self._export(**kwargs)
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["issues"])
        self.assertNotIn(str(self.root), str(result["issues"]))
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.output.parent.glob(".delivery-*.tmp")))
        return result

    @staticmethod
    @lru_cache(maxsize=1)
    def _devices():
        pan, _ = synthesize_pan_from_datasheet(manufacturer="Lab", model="Unit500", pnom_w=500.0,
                                                isc_a=13.0, voc_v=49.0, imp_a=12.2, vmp_v=41.0,
                                                width_m=1.1, height_m=2.1)
        ond, _ = synthesize_ond_from_datasheet(manufacturer="Lab", model="Triple", pnom_ac_kw=18.0,
                                                pmax_ac_kw=19.8, vmpp_min_v=250.0, vmpp_max_v=800.0,
                                                vabs_max_v=1000.0, nb_mppt=3, nb_inputs=6, idc_max_a=90.0,
                                                effic_max_pct=98.6, effic_euro_pct=98.2)
        return pan.encode(), ond.encode()

    def _single_plane(self):
        model = synthesize_project_and_variant(self.store, site_name="Plain.SIT", met_name="Station.MET",
                                               pan_name="Cell.PAN", ond_name="Unit.OND", n_mod_serie=12,
                                               n_string_ch=3, n_inv_mppt=3, pnom_ac_in_mppt=6.0)
        for filename, key in (("Single.PRJ", "prj_text"), ("Single.VC0", "vc0_text")):
            (self.root / "Projects" / filename).write_bytes(model[key].encode())

    def _controlled(self, **options):
        request = dict(source_project="Lab.PRJ", source_variant="VC4", new_project="Study.PRJ", new_variant="VC2",
                       year=2024, nominal_dc_power_kw=18, objective="Test installed tilts", power_source="Schedule",
                       changes={"tilt": 2}, sensitivity_authorization="Owner study 4", dry_run=False,
                       declarations={"tilt_mode": "per_slope_increment", "tilt_planes": [1], "sfi_name": "hour.SFI",
                                     "sfi_sha256": self.run["output_definition"]["sha256"]})
        return run_engineering_task(_OfflineRevision(self.root), self.store, **{**request, **options})

    def test_installed_shared_tilt_uses_exact_delivered_sfi_and_readback(self):
        self.assertEqual(self._export(dry_run=False)["status"], "created")
        checked = check_archive(self.output)
        self.assertEqual(checked["status"], "intact", checked)
        self.assertEqual(checked["output_definition"]["columns"], COLUMNS)
        self.assertEqual(checked["output_definition"]["sha256"], self.run["output_definition"]["sha256"])
        original = self.target.read_bytes()
        with patch("pvsyst_auto.workflows.revision.build_sfi", side_effect=AssertionError("do not regenerate")):
            result = self._controlled()
        self.assertTrue(result["native_consumption_verified"], result.get("error") or result["issues"])
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(result["artifacts"]["sfi"], self.run["artifacts"]["sfi"])
        self.assertEqual(result["output_definition"]["units"]["EOutInv"], "kW")
        check = result["roof_section_check"]
        self.assertEqual(check["changed_planes"], [1])
        plane, = check["planes"]
        self.assertEqual(plane["native_tilt_deg"], plane["source_tilt_deg"] + 2)
        self.assertTrue(check["readback_verified"])
        revised = (self.root / "Projects/Study.VC2").read_bytes()
        self.assertIn(b"PowerSharingInverterId=1", revised)
        self.assertEqual([line for line in original.splitlines() if b"FieldTilt=" not in line],
                         [line for line in revised.splitlines() if b"FieldTilt=" not in line])
        manifest = Path(result["artifacts"]["manifest"]).name
        self.assertEqual(load_engineering_run(self.store, manifest)["changes"], result["changes"])
        Path(result["artifacts"]["sfi"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SFI"):
            load_engineering_run(self.store, manifest)

    def test_controlled_ground_and_roof_select_only_declared_wired_planes(self):
        arrays = [dict(subarray_id=ident, orientation_id=ident, pan_name="Cell.PAN", ond_name="Unit.OND",
                       n_mod_serie=12, n_string_ch=ident, n_inverter=1, n_inv_mppt=ident,
                       independent_mppt=True, power_sharing_inverter_id=1, pnom_ac_in_mppt=6) for ident in (1, 2)]
        for kind, selected in (("Roof", [2]), ("Ground", [1, 2])):
            with self.subTest(kind=kind):
                planes = [dict(id=1, tilt_deg=20, azimuth_deg=-90), dict(id=2, tilt_deg=28, azimuth_deg=90)]
                if kind == "Ground":
                    for plane in planes:
                        plane.update(field_type="Sheds", pitch_m=5, collector_width_m=2, shed_count=2)
                model = synthesize_project_and_variant(self.store, site_name="Plain.SIT", met_name="Station.MET",
                                                       orientations=planes, subarrays=arrays)
                for suffix in ("prj", "vc0"):
                    (self.root / "Projects" / f"{kind}.{suffix.upper()}").write_bytes(model[suffix + "_text"].encode())
                declarations = {"tilt_mode": "per_slope_increment", "tilt_planes": selected, "sfi_name": "hour.SFI"}
                result = self._controlled(source_project=kind + ".PRJ", source_variant="VC0",
                                          new_project=kind + "Study.PRJ", declarations=declarations)
                self.assertTrue(result["native_consumption_verified"], result.get("error") or result["issues"])
                check = result["roof_section_check" if kind == "Roof" else "ground_geometry_check"]
                self.assertEqual(check["changed_planes"], selected)
                self.assertEqual([row["native_tilt_deg"] for row in check["planes"]], [20 if kind == "Roof" else 22, 30])
                self.assertEqual(len(result["changes"]), len(selected))

    def test_controlled_tilt_rejects_conflicts_and_missing_sfi_without_touching_source(self):
        before = self.store.inspect_project("Lab.PRJ")["files"]
        requests = [{"changes": {"tilt": 2, "losses": {"UFactor": 20}}}, {"changes": {"azimuth": 5}},
                    {"declarations": {"tilt_planes": [1], "template": "Base.PRJ", "wiring": {}}},
                    {"declarations": {"sfi_name": "absent.SFI"}},
                    {"declarations": {"sfi_name": "hour.SFI", "sfi_sha256": "0" * 64}}]
        requests.extend({"declarations": {"tilt_planes": planes}} for planes in ([1, 2], [1, 1], [], [True]))
        with patch.object(_OfflineRevision, "run_simulation") as dispatch:
            for options in requests:
                with self.subTest(options=options):
                    result = self._controlled(**options)
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(len(result["issues"]), 1)
                    self.assertTrue(result["safe_to_correct"])
            dispatch.assert_not_called()
        self.assertEqual(self.store.inspect_project("Lab.PRJ")["files"], before)
        self.assertFalse((self.root / "Projects/Study.PRJ").exists())

    def test_fixed_plane_sensitivity_exports_settlement_without_approval(self):
        self._single_plane()
        result = run_engineering_task(
            _OfflineRevision(self.root), self.store, source_project="Single.PRJ", source_variant="VC0",
            new_project="Tilt.PRJ", new_variant="VC2", objective="Compare tilts", year=2024,
            nominal_dc_power_kw=18.0, power_source="Schedule", changes={"tilt": 2}, dry_run=False,
            declarations={"tilt_mode": "per_slope_increment"}, sensitivity_authorization="Owner study 4",
            owner_settlement=dict(source="Term sheet", loss_basis="forward_linear", loss_fraction=0.01, service_kw=0.25),
        )
        self.assertEqual(result["status"], "needs_review", result.get("error") or result.get("issues"))
        self.manifest = Path(result["artifacts"]["manifest"])
        preview = self._export()
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertTrue(preview["review_required"])
        self.assertEqual(preview["handover_scope"]["owner_settlement"], "included")

    def test_public_producer_loss_revision_binds_original_variant(self):
        self._single_plane()
        result = run_engineering_task(
            _OfflineRevision(self.root), self.store, source_project="Single.PRJ", source_variant="VC0",
            new_project="Loss.PRJ", new_variant="VC2", objective="Revise thermal loss", year=2024,
            nominal_dc_power_kw=18.0, power_source="synthetic", changes={"losses": {"UFactor": 21.0}}, dry_run=False,
        )
        self.assertIn(result["status"], ("completed", "needs_review"), (result.get("issues"), result.get("error")))
        self.manifest = Path(result["artifacts"]["manifest"])
        self.assertEqual(self._export()["status"], "ready")
        self.run = json.loads(self.manifest.read_bytes())
        self.run["revision"]["before_sha256"] = "0" * 64
        self._save()
        self._blocked(dry_run=False)

    def test_public_producer_shared_ac_cabling_manifest(self):
        result = run_engineering_task(
            _OfflineRevision(self.root, version=self.run["cli_version"]), self.store,
            source_project="Lab.PRJ", source_variant="VC4", new_project="Cable.PRJ", new_variant="VC5",
            objective="Revise cable length", year=2024, nominal_dc_power_kw=18.0, power_source="synthetic",
            changes={"ac_cabling": {"length_m": 15.0, "metal": "Copper", "section": "ISO60228_35"}}, dry_run=False,
        )
        self.assertIn(result["status"], ("completed", "needs_review"), (result.get("issues"), result.get("error")))
        self.manifest = Path(result["artifacts"]["manifest"])
        preview = self._export()
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertEqual(preview["run_manifest_sha256"], fingerprint(self.manifest))
        created = self._export(dry_run=False)
        self.assertEqual(created["status"], "created", created["issues"])
        with ZipFile(self.output) as archive:
            self.assertEqual({name for name in archive.namelist() if name.startswith("Projects/")},
                             {"Projects/Cable.PRJ", "Projects/Cable.VC0", "Projects/Cable.VC4", "Projects/Cable.VC5"})
            self.assertEqual([name for name in archive.namelist() if name.endswith(".OND")], ["ComposPV/Inverters/Unit.OND"])

    def test_preview_and_write_shared_grid_preserve_inputs_and_cover_delivered_bytes(self):
        before = {path: fingerprint(path) for path in self.root.rglob("*") if path.is_file()}
        with patch.object(native.Workspace, "publish") as publish:
            preview = self._export()
            publish.assert_not_called()
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertTrue(preview["review_required"])
        self.assertEqual(preview["run_status"], "needs_review")
        self.assertEqual(preview["run_manifest_sha256"], before[self.manifest])
        self.assertNotIn("design_digest", preview)
        self.assertEqual(before, {path: fingerprint(path) for path in self.root.rglob("*") if path.is_file()})
        inventory, identity, result, spec, context, _ = self.scope.call_args.args
        self.assertEqual(identity, {"project": "Lab.PRJ", "variant": "VC4", "year": 2024,
                                    "kind": "engineering_revision", "run_manifest_sha256": before[self.manifest]})
        self.assertEqual(result["operation"], "engineering_revision")
        self.assertEqual((spec, context), ({}, CONTEXT))
        roles = [entry["role"] for entry in inventory.coverage]
        for role in ("project", "native_variant", "source_variant", "PAN", "OND", "site", "meteo", "sfi", "csv", "pdf"):
            self.assertEqual(roles.count(role), 1)
        created = self._export(dry_run=False)
        self.assertEqual(created["status"], "created", created["issues"])
        self.assertEqual(created["sha256"], fingerprint(self.output))
        self.assertEqual(created["bytes"], self.output.stat().st_size)
        self.assertTrue(created["package_complete"])
        self.assertEqual(before, {path: fingerprint(path) for path in before})
        with ZipFile(self.output) as archive:
            names = {item.filename for item in archive.infolist() if not item.is_dir()}
            self.assertFalse({"replay.json", "Results/record.json"} & names)
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["schema"], "pvsyst.native_revision_handover.v1")
            self.assertEqual(manifest["handover_scope"], created["handover_scope"])
            scope = json.loads(archive.read(manifest["handover_scope"]["document"]))
            self.assertEqual(scope["identity"]["run_manifest_sha256"], manifest["run_manifest_sha256"])
            self.assertEqual(scope["owner_acceptance"], "not_assessed")
            self.assertEqual(scope["missing"], manifest["handover_scope"]["missing"])
            self.assertFalse(manifest["self_contained_native_replay"])
            self.assertFalse(manifest["replay_cli_supported"])
            self.assertEqual(manifest["engineering_approval"], "not_assessed")
            self.assertEqual(manifest["files"], preview["files"])
            self.assertNotIn(str(self.root), str(manifest))
            sums = {name: checksum for checksum, name in (line.split("  ", 1) for line in
                    archive.read("SHA256SUMS").decode().splitlines())}
            self.assertEqual(set(sums), names - {"SHA256SUMS"})
            self.assertEqual(set(sums), {item["relative"] for item in manifest["files"]} | {"manifest.json"})
            for name, checksum in sums.items():
                self.assertEqual(checksum, sha256(archive.read(name)).hexdigest())
            for item in manifest["files"]:
                path = self.root / item["relative"]
                if path in before:
                    self.assertEqual(item["original_sha256"], before[path])
                    self.assertEqual(archive.read(item["relative"]), path.read_bytes().replace(self.source.encode(), b"sensor.csv"))
                    self.assertEqual(item["transformation"] != "unchanged", path in (self.target, self.other, self.met))
            self.assertTrue(archive.read("Meteo/Station.MET").endswith(self.tail))

    def test_strict_options_single_run_only(self):
        for args in ({"native_handover": 1}, {"dry_run": "false"}, {"comparison_name": "another.json"},
                     {"engineering_audits": []}, {"sld_name": "extra.svg"}, {"manifest_name": "../record.json"},
                     {"output_name": "not-zip"}, {"output_name": "../delivery.zip"}):
            with self.subTest(args=args):
                self._blocked(**args)
        for key, value in (("operation", "engineering_house"), ("stage", "preflight"), ("native_consumption_verified", 1),
                           ("year", 2024.0), ("simulated_year", 2023), ("year", True), ("working_variant", "VC0"),
                           ("database_references", [{"name": "Other.PAN"}]), ("baseline_vs_revised", {"present": True})):
            with self.subTest(key=key, value=value):
                self.manifest.write_text(json.dumps({**self.run, key: value}), encoding="utf-8")
                self._blocked()

    def test_default_and_explicit_replay_refuse_projection_without_fallback(self):
        for options in ({}, {"native_handover": False}):
            result = export_engineering_delivery(self.store, manifest_name=self.manifest.name,
                                                 output_name=self.output.name, dry_run=False, **options)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("NomFSource", str(result["issues"]))
            self.assertIn("native_handover=True", str(result["issues"]))
            self.assertFalse(self.output.exists())
        self.scope.assert_not_called()

    def test_only_owning_unicode_source_changes_even_with_nested_records_and_payload(self):
        basename = "观测-été.csv"
        source = str(self.root / "données" / basename).encode()
        declaration = b"NomFSource=\t" + source + b"  "
        original = {}
        for path in (self.other, self.target, self.met):
            raw = path.read_bytes().replace(b"NomFSource=" + self.source.encode(), declaration, 1)
            raw = raw.replace(b"PVObject_SiteMet=pvSite\r\n", b"PVObject_SiteMet=pvSite\r\n" +
                              "      NomFSource=/nested/独立.csv\r\n".encode(), 1)
            self.assertIn("/nested/独立.csv".encode(), raw)
            if path == self.met:
                raw += "\r\n测量值;é;ß\r\n".encode() + declaration + b"\xff\x00"
            original[path] = raw
            path.write_bytes(raw)
        self.run["status"] = "completed"
        self._rebind_models()
        self.run["input_handoff"]["status"] = "needs_review"
        self._save()
        result = self._export(dry_run=False)
        self.assertEqual(result["status"], "created", result["issues"])
        self.assertTrue(result["review_required"])
        with ZipFile(self.output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual((manifest["run_status"], manifest["review_required"]), ("completed", True))
            indexed = {item["relative"]: item for item in manifest["files"]}
            for path, raw in original.items():
                member = path.relative_to(self.root).as_posix()
                expected = raw.replace(source, basename.encode(), 1)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(archive.read(member), expected)
                self.assertEqual(indexed[member]["original_sha256"], sha256(raw).hexdigest())
                self.assertEqual(indexed[member]["sha256"], sha256(expected).hexdigest())
                self.assertEqual(indexed[member]["bytes"], len(expected))

    def test_missing_workspace_dependencies_are_not_substituted(self):
        for relative, role in (("Sites/Plain.SIT", "site"), ("Meteo/Station.MET", "meteo"),
                               ("ComposPV/PVmodules/Cell.PAN", "PAN"), ("ComposPV/Inverters/Unit.OND", "OND"),
                               ("Results/native.pdf", "pdf"), ("Results/hour.csv", "csv")):
            with self.subTest(role=role):
                path = self.root / relative
                substitute = path.with_name("similar-" + path.name)
                path.rename(substitute)
                result = self._blocked(dry_run=False)
                self.assertEqual(result["missing_required"], [role])
                self.assertFalse(result["package_complete"])
                substitute.rename(path)

    def test_publication_error_keeps_all_originals_and_no_partial_archive(self):
        before = {path: fingerprint(path) for path in self.root.rglob("*") if path.is_file()}
        with patch.object(native.Workspace, "publish", side_effect=PermissionError(str(self.root))) as publish:
            result = self._blocked(dry_run=False)
            publish.assert_called_once()
        self.assertIsNone(result["artifact"])
        self.assertFalse(result["package_complete"])
        self.assertEqual(before, {path: fingerprint(path) for path in self.root.rglob("*") if path.is_file()})

    def test_completed_portable_generic_year_and_legacy_asset_keys(self):
        for path in (self.target, self.other, self.met):
            data = path.read_bytes().replace(self.source.encode(), b"sensor.csv")
            path.write_bytes(data.replace(b"/24 ", b"/90 "))
        self.csv.write_bytes(_csv(1990))
        self.run.pop("scope")
        self.run.update(status="completed", simulated_year=1990, hourly_rows=8760)
        self.run["output_definition"]["generic_reference"] = True
        self.run["result_files"]["csv"] = fingerprint(self.csv)
        self.run["metrics"].update(requested_year=2024, year=1990, rows=8760, sha256=fingerprint(self.csv))
        assets = self.run["input_assets"]
        assets["PAN"] = assets.pop("PAN:Cell.PAN")
        assets["OND"] = assets.pop("OND:Unit.OND")
        self._rebind_models()
        result = self._export()
        self.assertEqual(result["status"], "ready", result["issues"])
        self.assertEqual((result["year"], result["requested_year"]), (1990, 2024))
        self.assertEqual(result["run_status"], "completed")
        self.assertFalse(any(item["transformation"] != "unchanged" for item in result["files"] if item["original_sha256"]))
        self.run["metrics"].pop("requested_year")
        self._save()
        self._blocked()

    def test_source_variant_must_be_a_bound_fixed_grid_without_scene_or_load(self):
        initial = self.other.read_bytes()
        for old, new in ((b"FieldType=FixedPlane", b"FieldType=UnlimTracking"), (b"SystemType=Grid", b"SystemType=Battery"),
                         (b"Station.MET", b"Another.MET"), (b"Cell.PAN", b"SimilarCell.PAN"),
                         (b"End of PVObject pvVCalcul", b"PVObject_Load=pvLoad\nEnd of PVObject pvLoad\nEnd of PVObject pvVCalcul"),
                         (b"End of PVObject pvVCalcul", b"PVObject_ModuleLayout=pvModuleLayout\nEnd of PVObject pvModuleLayout\nEnd of PVObject pvVCalcul")):
            with self.subTest(change=new):
                self.assertIn(old, initial)
                self.other.write_bytes(initial.replace(old, new))
                self.run["working_files"][self.other.name] = fingerprint(self.other)
                self._save()
                self._blocked()

    def test_other_bound_file_cannot_be_the_weather_source_basename(self):
        for path in (self.target, self.other, self.met):
            path.write_bytes(path.read_bytes().replace(b"sensor.csv", b"hour.csv"))
        self._rebind_models()
        self._blocked()

    def test_fresh_digests_do_not_authorize_substitute_assets_or_wrong_context(self):
        original = deepcopy(self.run)
        for update in (lambda: self.run["input_assets"]["PAN:Cell.PAN"].update(library="builtin"),
                       lambda: self.run["artifacts"].update(manifest=str(self.root / "Models/../Results/record.json")),
                       lambda: self.run["input_assets"]["PAN:Cell.PAN"].update(folder="ComposPV/Inverters"),
                       lambda: self.run["input_assets"].pop("OND:Unit.OND"),
                       lambda: self.run["input_handoff"]["saved"].update(orientations=[]),
                       lambda: self.run["input_handoff"]["input_snapshot"].update(variant_file="Lab.VC0"),
                       lambda: self.run["working_files"].pop("Lab.VC0"),
                       lambda: self.run["output_definition"].update(name="another.SFI"),
                       lambda: self.run["native_context"].update(Project="Other.PRJ"),
                       lambda: self.run["metrics"].update(complete_year=1),
                       lambda: self.run["metrics"].update(year=2023)):
            self.run = deepcopy(original)
            update()
            self._save()
            self._blocked()

    def test_missing_identity_cannot_be_reconstructed_from_current_files(self):
        original = deepcopy(self.run)
        for keys in (("working_project",), ("working_variant",), ("revision", "sha256"),
                     ("working_files", "Lab.PRJ"), ("input_handoff", "input_snapshot", "variant_sha256"),
                     ("input_assets", "OND:Unit.OND", "sha256"), ("result_files", "pdf"),
                     ("metrics", "sha256"), ("output_definition", "sha256")):
            with self.subTest(field=keys):
                self.run = deepcopy(original)
                owner = self.run
                for field in keys[:-1]:
                    owner = owner[field]
                del owner[keys[-1]]
                self._save()
                self._blocked(dry_run=False)
        self.scope.assert_not_called()

    def test_sfi_is_mandatory_and_must_still_describe_the_bound_export(self):
        sfi = Path(self.run["artifacts"]["sfi"])
        data = sfi.read_bytes()
        sfi.unlink()
        self.assertEqual(self._blocked()["missing_required"], ["sfi"])
        for changed in (data.replace(b"TypeValW=Hour", b"TypeValW=Day"),
                        data.replace(b"FileNameWr=results.CSV", b"FileNameWr=../other.csv"),
                        data.replace(b"  Separator=", b"  separator = $002C\n  Separator="),
                        data.replace(b"viE_Grid", b"viOther")):
            sfi.write_bytes(changed)
            self.run["output_definition"]["sha256"] = fingerprint(sfi)
            self._save()
            self._blocked()

    def test_hourly_csv_must_match_even_with_updated_hash(self):
        data = self.csv.read_bytes()
        for changed in (data.replace(b"Lab.VC4", b"Lab.VC0"), data.replace(b"00:00", b"01:00", 1),
                        b"project;Another.PRJ\r\n" + data, data.replace(b";1;2;", b";1;;", 1),
                        data.replace(b";1.1\r", b";nan\r", 1), data.replace(b";kW;", b";bad;", 1),
                        data[:data.rfind(b"\n", 0, -1)], data.replace(b"/24 ", b"/23 ")):
            self.csv.write_bytes(changed)
            self.run["result_files"]["csv"] = self.run["metrics"]["sha256"] = fingerprint(self.csv)
            self._save()
            self._blocked(dry_run=False)

    def test_missing_changed_and_linked_inputs(self):
        for relative in ("Projects/Lab.VC0", "Projects/Lab.VC4", "Projects/Lab.PRJ", "Sites/Plain.SIT",
                         "Meteo/Station.MET", "ComposPV/PVmodules/Cell.PAN", "ComposPV/Inverters/Unit.OND",
                         "Models/hour.SFI", "Results/hour.csv", "Results/native.pdf"):
            with self.subTest(relative=relative):
                path = self.root / relative
                before = path.read_bytes()
                path.write_bytes(before + b" ")
                self._blocked(dry_run=False)
                path.write_bytes(before)
        self.other.rename(self.other.with_suffix(".VC3"))
        self._blocked()
        self.other.with_suffix(".VC3").rename(self.other)
        os.link(self.csv, self.csv.with_suffix(".alias"))
        self._blocked()

    def test_rejects_ambiguous_sources_and_unbounded_headers(self):
        data = self.met.read_bytes()
        for changed in (data.replace(self.source.encode(), b"../sensor.csv"),
                        data.replace(self.source.encode(), b"/different/sensor.csv"),
                        data.replace(b"NomFSource=", b"NomFSource=x.csv\r\n  NomFSource=", 1),
                        data.replace(b"VarMeteo, list of=", b"Truncated="),
                        data.replace(b"Station.MET", b"Other.MET"), data.replace(b"31/12/24", b"30/12/24"),
                        data.replace(b"PVObject_=pvMeteo", b"PVObject_=pvSite"),
                        data.replace(b"VarMeteo, list of=1 TVarSimul", b"VarMeteo, list of=invalid"),
                        data.replace(b"DateDebF=", b"DateDebF=01/01/24 00:00\r\n  DateDebF=", 1),
                        data.replace(b"DateDebF=", b"\x00DateDebF=", 1)):
            self.met.write_bytes(changed)
            self.run["input_assets"]["meteo"]["sha256"] = fingerprint(self.met)
            self._save()
            self._blocked()

    def test_embedded_meteo_must_agree_even_after_rebinding_the_variant(self):
        data = self.other.read_bytes()
        for changed in (data.replace(b"01/01/24", b"01/01/23"), data.replace(b"sensor.csv", b"sensor2.csv"),
                        data.replace(b"NomFSource=", b"NomFSource=ambiguous.csv\r\n    NomFSource=", 1)):
            self.assertNotEqual(data, changed)
            self.other.write_bytes(changed)
            self.run["working_files"][self.other.name] = fingerprint(self.other)
            self._save()
            self._blocked()

    def test_changed_archive_or_new_working_variant_blocks_publication(self):
        write = native._write_archive

        def damage(*args):
            receipt = write(*args)
            (self.output.parent / args[0].stage).write_bytes(b"not the verified ZIP")
            return receipt

        with patch.object(native, "_write_archive", side_effect=damage):
            self._blocked(dry_run=False)

        def add_variant(*args):
            receipt = write(*args)
            self.other.with_suffix(".VC1").write_bytes(self.other.read_bytes())
            return receipt

        with patch.object(native, "_write_archive", side_effect=add_variant):
            self._blocked(dry_run=False)

    def test_substituted_staging_file_is_not_ours_to_delete(self):
        write = native._write_archive
        foreign = self.output.parent / "unrelated.txt"
        foreign.write_bytes(b"belongs to another writer")

        def replace(*args):
            receipt = write(*args)
            foreign.replace(self.output.parent / args[0].stage)
            return receipt

        with patch.object(native, "_write_archive", side_effect=replace):
            self.assertEqual(self._export(dry_run=False)["status"], "blocked")
        self.assertFalse(self.output.exists())
        replacement, = self.output.parent.glob(".delivery-*.tmp")
        self.assertEqual(replacement.read_bytes(), b"belongs to another writer")

    def test_write_races_never_publish_partial_or_clobber(self):
        write = native._write_archive

        def changed(*args):
            receipt = write(*args)
            self.manifest.write_bytes(self.manifest.read_bytes() + b" ")
            return receipt

        with patch.object(native, "_write_archive", side_effect=changed):
            self._blocked(dry_run=False)

        def duplicate(*args):
            receipt = write(*args)
            self.output.write_bytes(b"another writer")
            return receipt

        with patch.object(native, "_write_archive", side_effect=duplicate):
            self.assertEqual(self._export(dry_run=False)["status"], "blocked")
        self.assertEqual(self.output.read_bytes(), b"another writer")
        self.assertEqual(self._export(output_name="Delivery.ZIP")["status"], "blocked")
        self.assertFalse(list(self.output.parent.glob(".delivery-*.tmp")))

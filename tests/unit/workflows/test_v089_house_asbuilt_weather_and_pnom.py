"""House synthesis and as-built provenance: source files to the completed run gate."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.api.simulation import pvsyst_run_house_task
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.synthesize import synthesize_house_source, synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._run_evidence import evaluate_run_gate
from tests._fixtures import init_workspace, write_sfi_csv, write_utf8_crlf
from tests.unit.core.test_components import OND, PAN
from tests.unit.core.test_synthesize import FakeCLI, MET_TEXT, SITE_TEXT, _south_roof_house_and_layout


class HouseProvenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = init_workspace(Path(tmp.name).resolve())
        self.sit, self.met = "Geneva_MN90.SIT", "Geneva_MN90_SYN.MET"
        self.manifest = self.root / "Results" / "Geneva_weather.json"
        for name, body in (("Sites/" + self.sit, SITE_TEXT), ("Meteo/" + self.met, MET_TEXT.replace("Synthetic", "Imported")),
                           ("ComposPV/PVmodules/Lab440.PAN", PAN)):
            write_utf8_crlf(self.root / name, body)
        for name, kw, ports in (("Central", 75, 1), ("Multi", 50, 4), ("Third", 50, 3)):
            write_utf8_crlf(self.root / f"ComposPV/Inverters/{name}.OND", OND.replace(
                "  Converter=TConverter", f"  NbMPPT={ports}\n  Converter=TConverter").replace("PNomConv=50", f"PNomConv={kw}"))
        self.store = VariantStore(self.root, ComponentStore(self.root))
        self.cli = FakeCLI(self.root / "PVsystCLI.exe", self.root)
        house, layout = _south_roof_house_and_layout()
        self.spec = dict(site_name=self.sit, met_name=self.met, pan_name="Lab440.PAN", ond_name="Central.OND",
                         new_project="Roof.PRJ", variant_name="Roof", year=1990, house=house, layout=layout,
                         report_pdf=False, shading_mode="linear")
        self.installed = [dict(subarray_id=1, orientation_id=1, n_mod_serie=12, n_string_ch=1, n_inverter=1, n_inv_mppt=1)]

    def run_house(self, spec, **kwargs):
        with patch("pvsyst_auto.api.simulation.variant_store", return_value=self.store), \
                patch("pvsyst_auto.api.simulation.cli", return_value=self.cli):
            return pvsyst_run_house_task(HouseTaskRequest(**spec), **kwargs)

    def write_weather(self, **fields):
        self.manifest.write_text(json.dumps({"status": "prepared", "year": 1990, "provider": "open_meteo",
            "source": "ERA5", "source_type": "reanalysis_era5", "met_name": self.met,
            "sit_name": self.sit, **fields}), encoding="utf8")

    def test_hardware_mppt_count_not_active_count_and_explicit_override(self):
        for ond, override, expected in (("Central", {}, 75), ("Multi", {"pnom_ac_in_mppt": None}, 12.5),
                                       ("Third", {}, 16.6667), ("Central", {"pnom_ac_in_mppt": 9.123456}, 9.123456),
                                       ("Multi", {"pnom_ac_in_mppt": 0}, 0)):
            with self.subTest(ond=ond, override=override):
                sub = dict(subarray_id=1, orientation_id=1, n_mod_serie=12, n_string_ch=1, ond_name=ond+".OND", **override)
                req = HouseTaskRequest(**self.spec, subarrays=[sub]).model_dump(exclude_none=True)
                result = synthesize_house_source(self.store, self.store.components, req)
                self.assertEqual(result["subarrays"][0]["pnom_ac_in_mppt"], expected)
                self.assertEqual(float(result["vc0_text"].split("PNomAC_InMPPT=")[1].splitlines()[0]), round(expected, 2))
        self.assertEqual(synthesize_project_and_variant(self.store, ond_name="Multi.OND")["subarrays"][0]["pnom_ac_in_mppt"], 12.5)
        for store in (None, SimpleNamespace(components=object())):
            self.assertEqual(synthesize_project_and_variant(store, pnom_ac_in_mppt=None)["subarrays"][0]["pnom_ac_in_mppt"], 7.5)

    def test_preview_supports_existing_and_synthesized_inputs(self):
        self.write_weather()
        result = synthesize_house_source(self.store, self.store.components, self.spec)
        self.store.create_project("Source.PRJ", result["prj_text"], {"VC0": result["vc0_text"]})
        source = {k: v for k, v in self.spec.items() if k not in ("site_name", "met_name", "pan_name", "ond_name")}
        for spec in (self.spec, dict(source, source_project="Source.PRJ", source_variant="VC0")):
            for purpose in ("new_design", "as_built"):
                with self.subTest(source="source_project" in spec, purpose=purpose):
                    request = dict(spec, purpose=purpose, weather_manifest_name=self.manifest.name)
                    if purpose == "as_built" and "source_project" not in spec:
                        self.assertEqual(self.run_house(request)["status"], "blocked")
                        request["subarrays"] = self.installed
                    out = self.run_house(request)
                    self.assertEqual(out["status"], "ready", out["issues"])
                    ledger = out["loss_provenance"]
                    self.assertEqual(ledger["purpose"], purpose)
                    self.assertEqual(ledger["as_built_loss_confirmation_required"], purpose == "as_built")
                    self.assertEqual(out["weather_provenance"]["met_name"], self.met)

    def test_completed_asbuilt_run_records_weather_for_gate(self):
        metadata = {"#Data Source": "Open-Meteo ERA5 reanalysis"}
        created = {role: {"name": name, "sha256": fingerprint(self.root / folder / name)}
                   for role, folder, name in (("sit", "Sites", self.sit), ("met", "Meteo", self.met))}
        self.manifest.write_text(json.dumps(dict(status="prepared", year=1990, source={"name": "raw.csv"},
            inspection={"metadata": metadata}, created_files=created)), encoding="utf8")
        def simulate(project, variant, *, out_csv, **kwargs):
            write_sfi_csv(out_csv, [("E_Grid", "kW")], [["01/01/90 00:00", 0], ["01/01/90 01:00", 0]],
                          project=project, variant=f"{Path(project).stem}.{variant}", site=self.sit, met=self.met)
            annual["metrics"]["sha256"] = fingerprint(out_csv)
            return {"warnings": []}
        # Keep the CLI and the hourly parser out of this test; use the real preparation,
        # native variant writer, handoff, checkpoint, CSV hash, discovery and run gate.
        annual = dict(metrics={"diagnostic_flags": [], "pr": .82}, native_roof_hourly_outputs={})
        spec = dict(self.spec, purpose="as_built", subarrays=self.installed, weather_manifest_name=self.manifest.name)
        with patch.object(self.cli, "run_simulation", create=True, side_effect=simulate), \
                patch("pvsyst_auto.workflows.house._annual", return_value=annual), \
                patch("pvsyst_auto.workflows.house.record_effects", return_value=False):
            done = self.run_house(spec, dry_run=False, confirm=True)
        self.assertEqual((done.get("phase"), done["status"]), ("completed", "needs_review"), done["issues"])
        self.assertTrue(done["loss_provenance"]["as_built_loss_confirmation_required"])
        rec = json.loads(Path(done["artifacts"]["manifest"]).read_text(encoding="utf8"))
        self.assertEqual(rec["status"], "needs_review")
        self.assertIn("Confirm as-built loss", " ".join(rec["warnings"]))
        self.assertEqual(rec["weather_provenance"], {"provider": "open_meteo", "source": metadata["#Data Source"],
            "source_type": "reanalysis_era5", "year": 1990, "manifest_name": self.manifest.name,
            "met_name": self.met, "sit_name": self.sit})
        gate = evaluate_run_gate({"status": "ok", "findings": [], "evaluated_rule_count": 12,
                                  "rows": 8760, "step_minutes": 60}, store=self.store,
                                 csv_path=done["artifacts"]["csv"], project="Roof.PRJ", variant=done["variant"])
        self.assertEqual(gate["bound_inputs"]["weather_source"], "reanalysis_era5", gate)
        self.assertTrue(gate["auto_discovered_manifest"])

    def test_measured_label_alone_is_not_verified_measurement(self):
        from pvsyst_auto.workflows._run_evidence import _weather

        self.write_weather(provider="station", source="metered station", source_type="measured")
        spec = dict(self.spec, weather_manifest_name=self.manifest.name)
        preview = self.run_house(spec, verbose=True)
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertEqual(preview["weather_provenance"]["source_type"], "measured")
        weather = lambda: _weather(self.store, preview, {}, spec, preview["plan"])
        self.assertEqual(weather(), "existing_met")
        (self.root / "Results" / (self.met + ".sources.json")).write_text(json.dumps({
            "sha256": fingerprint(self.root / "Meteo" / self.met), "source_type": "measured",
            "sourceID": "station-17", "locator": "station archive, hourly data"}), encoding="utf8")
        self.assertEqual(weather(), "measured")

    def test_manifest_failures_are_preflight_only(self):
        spec = dict(self.spec, weather_manifest_name=self.manifest.name)
        for extra, label in (({"met_name": "Other.MET"}, "MET"), ({"sit_name": "Else.SIT"}, "SIT"),
                             ({"created_files": {"met": {"name": "Other.MET"}}}, "MET"),
                             ({"created_files": {"met": {"name": self.met, "sha256": "stale"}}}, "digest")):
            self.write_weather(**extra)
            out = self.run_house(spec, dry_run=False, confirm=True)
            self.assertEqual(out["status"], "blocked", out["issues"])
            self.assertIn(label, str(out["issues"]))
        self.manifest.write_text("[]")
        for name in (self.manifest.name, "missing.json", "../bad.json"):
            out = self.run_house(dict(spec, weather_manifest_name=name), dry_run=False, confirm=True)
            self.assertEqual(out["status"], "blocked", out["issues"])
        self.assertFalse((self.root / "Projects" / "Roof.PRJ").exists())

    def test_manifest_file_reparse_point_is_rejected(self):
        self.write_weather()
        # Exercise the resolved-path boundary independently of Windows' symlink privilege.
        with patch("pvsyst_auto.workflows.house.is_reparse_point", side_effect=lambda p: p == self.manifest):
            out = self.run_house(dict(self.spec, weather_manifest_name=self.manifest.name))
        self.assertEqual(out["status"], "blocked")
        self.assertIn("Linked weather manifest", str(out["issues"]))

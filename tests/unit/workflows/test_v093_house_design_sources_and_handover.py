"""v0.93.0 Wave 1 unit tests: rooftop design_sources bridge, handover decision ledger, and HTML provenance card."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.api.simulation import _run_house_task_sync
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._house_sources import attach_house_design_facts, resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import summarize_sources
from pvsyst_auto.workflows._report_sections import render_design_facts_html
from pvsyst_auto.workflows.report import generate_report
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


class _Inventory:
    def __init__(self):
        self.coverage = []

    def note(self, role, required, state, *, relative=None, reason=None):
        row = {"role": role, "required": required, "state": state}
        if relative is not None:
            row["relative"] = relative
        if reason is not None:
            row["reason"] = reason
        self.coverage.append(row)

    def document(self, role, relative):
        self.note(role, False, "included", relative=relative)


def _write_minimal_csv(path: Path) -> Path:
    cols = [("GlobInc", "W/m2"), ("EArray", "kW"), ("E_Grid", "kW"), ("PR", "ratio")]
    lines = [
        "Project;V093Report.PRJ",
        "Geographical Site;Site.SIT",
        "Weather data;Met.MET",
        "Simulation variant;V093Report.VC0",
        "date;" + ";".join(c for c, _ in cols),
        ";" + ";".join(u for _, u in cols),
    ]
    start = datetime(2024, 1, 1, 0, 0)
    for step in range(366 * 24):
        dt = start + timedelta(hours=step)
        gi = 700.0 if 8 <= dt.hour < 16 else 0.0
        ea = 80.0 * (gi / 1000.0) * 0.84 if gi > 0 else 0.0
        eg = ea * 0.98
        lines.append(
            f"{dt.strftime('%d/%m/%y %H:%M')};{gi:.2f};{ea:.3f};{eg:.3f};"
            + ("0.840" if gi > 0 else "")
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _seed_components(root: Path) -> tuple[str, str]:
    pan_dir = root / "ComposPV" / "PVmodules"
    ond_dir = root / "ComposPV" / "Inverters"
    pan_dir.mkdir(parents=True, exist_ok=True)
    ond_dir.mkdir(parents=True, exist_ok=True)
    pan_name = "Lab_440W.PAN"
    ond_name = "Lab_50kW.OND"
    (pan_dir / pan_name).write_text(UTILITY_PAN, encoding="utf-8")
    (ond_dir / ond_name).write_text(UTILITY_OND, encoding="utf-8")
    return pan_name, ond_name


class HouseDesignSourcesBridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "Projects").mkdir(parents=True, exist_ok=True)
        (self.root / "Results").mkdir(parents=True, exist_ok=True)
        self.pan_name, self.ond_name = _seed_components(self.root)
        self.store = VariantStore(self.root, ComponentStore(self.root))

    def test_house_task_inspect_only_succeeds_without_pvsyst_or_geometry(self):
        spec = HouseTaskRequest.model_validate({
            "design_sources": {
                "inspect_only": True,
                "sources": [
                    {
                        "id": "roof_brief",
                        "kind": "design",
                        "text": (
                            "Simulation year: 2024\n"
                            "Roof length: 45 m\n"
                            "Roof width: 24 m\n"
                            "Parapet height: 0.9 m\n"
                            "Tilt: 12 deg\n"
                            "Modules per string: 18\n"
                        ),
                    }
                ],
            }
        })

        class _NeverRunCli:
            def __getattr__(self, name):
                raise AssertionError(f"PVsyst CLI should never be called in inspect_only mode (got {name})")

        initial_files = set(self.root.rglob("*"))
        res = _run_house_task_sync(
            _NeverRunCli(),
            self.store,
            spec,
            dry_run=True,
            confirm=False,
            resume=False,
            retry_simulation=False,
            verbose=False,
        )
        self.assertEqual(res["status"], "inspected", res.get("issues"))
        self.assertEqual(res["stage"], "design_sources")
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["issues"], [])
        self.assertIn("design_facts", res)
        self.assertEqual(res["design_facts"]["sources"][0]["id"], "roof_brief")
        self.assertEqual(len(res["design_facts"]["binding_sha256"]), 64)
        self.assertFalse(
            any(
                q.get("message") == "Map the extracted wiring manually for this design scope."
                for q in res["design_facts"].get("questions", [])
            )
        )
        self.assertEqual(initial_files, set(self.root.rglob("*")))

    def test_resolve_house_design_sources_auto_populates_and_validates(self):
        pan_rel = f"ComposPV/PVmodules/{self.pan_name}"
        ond_rel = f"ComposPV/Inverters/{self.ond_name}"
        brief_text = (
            "Simulation year: 2024\n"
            "Site file: RoofSite.SIT\n"
            "Met file: RoofSite_2024.MET\n"
            "Roof length: 48 m\n"
            "Roof width: 22 m\n"
            "Parapet height: 0.85 m\n"
            "Tilt: 15 deg\n"
            "Modules per string: 16\n"
            "DC capacity: 110 kWp\n"
        )
        request = {
            "purpose": "new_design",
            "new_project": "RoofBridge.PRJ",
            "variant_name": "VC0",
            "design_sources": {
                "sources": [
                    {"id": "brief", "kind": "design", "text": brief_text},
                    {"id": "pan_doc", "kind": "datasheet", "path": pan_rel},
                    {"id": "ond_doc", "kind": "datasheet", "path": ond_rel},
                    {"id": "guess", "kind": "assumption", "text": "Obstacle count: 3"},
                ],
            },
        }
        resolved_req, report = resolve_house_design_sources(self.store, request)
        self.assertEqual(report["issues"], [], report["issues"])
        self.assertEqual(resolved_req["year"], 2024)
        self.assertEqual(resolved_req["site_name"], "RoofSite.SIT")
        self.assertEqual(resolved_req["met_name"], "RoofSite_2024.MET")
        self.assertEqual(resolved_req["pan_name"], self.pan_name)
        self.assertEqual(resolved_req["ond_name"], self.ond_name)
        auto = resolved_req["auto_layout"]
        self.assertEqual(auto["roof"]["length_m"], 48.0)
        self.assertEqual(auto["roof"]["width_m"], 22.0)
        self.assertEqual(auto["roof"]["parapet_height_m"], 0.85)
        self.assertEqual(auto["tilt_deg"], 15.0)
        self.assertEqual(auto["modules_per_string"], 16)
        self.assertEqual(auto["target_dc_kw"], 110.0)

        # Minimal factual roof_evidence attached with geometry_basis="design" and no assumption sources
        ev = resolved_req["roof_evidence"]
        self.assertEqual(ev["geometry_basis"], "design")
        refs = [item["reference"] for item in ev["sources"]]
        self.assertTrue(any("design_source:brief" in r and "sha256:" in r for r in refs))
        self.assertTrue(any("design_source:pan_doc" in r for r in refs))
        self.assertFalse(any("guess" in r for r in refs))

        # Resulting request must satisfy strict HouseTaskRequest validation
        validated = HouseTaskRequest.model_validate(resolved_req)
        self.assertEqual(validated.year, 2024)
        self.assertEqual(validated.pan_name, self.pan_name)

    def test_resolve_house_design_sources_match_components_and_weather_manifest_guard(self):
        request = {
            "purpose": "new_design",
            "new_project": "RoofMatch.PRJ",
            "variant_name": "VC0",
            "weather_manifest_name": "site_2024_weather.json",
            "design_sources": {
                "match_components": True,
                "sources": [
                    {
                        "id": "spec",
                        "kind": "design",
                        "text": (
                            "Simulation year: 2024\n"
                            "Site file: Ignored.SIT\n"
                            "Met file: Ignored.MET\n"
                            "Roof length: 40 m\n"
                            "Roof width: 20 m\n"
                            "Module manufacturer: Lab\n"
                            "Module model: 440W\n"
                            "Inverter manufacturer: Lab\n"
                            "Inverter model: 50kW\n"
                        ),
                    }
                ],
            },
        }
        resolved_req, report = resolve_house_design_sources(self.store, request)
        self.assertEqual(report["issues"], [], report["issues"])
        self.assertNotIn("site_name", resolved_req)
        self.assertNotIn("met_name", resolved_req)
        self.assertEqual(resolved_req["pan_name"], self.pan_name)
        self.assertEqual(resolved_req["ond_name"], self.ond_name)

    def test_pydantic_default_parapet_gets_populated_while_explicit_mismatch_blocks(self):
        spec = HouseTaskRequest.model_validate({
            "new_project": "RoofParapet.PRJ",
            "year": 2024,
            "site_name": "S.SIT",
            "met_name": "M.MET",
            "auto_layout": {"roof": {"length_m": 40.0}},
            "design_sources": {
                "sources": [
                    {"id": "s1", "text": "Roof length: 40 m\nRoof width: 25 m\nParapet height: 1.1 m\n"}
                ]
            },
        })
        dumped = spec.model_dump(exclude_none=True)
        resolved_req, report = resolve_house_design_sources(self.store, dumped)
        self.assertEqual(report["issues"], [], report["issues"])
        self.assertEqual(resolved_req["auto_layout"]["roof"]["width_m"], 25.0)
        self.assertEqual(resolved_req["auto_layout"]["roof"]["parapet_height_m"], 1.1)

        # Explicit non-default parapet contradicting source must block without overwriting
        conflict_req = {
            "new_project": "RoofParapet.PRJ",
            "year": 2024,
            "site_name": "S.SIT",
            "met_name": "M.MET",
            "auto_layout": {"roof": {"length_m": 40.0, "width_m": 25.0, "parapet_height_m": 0.4}},
            "design_sources": {"sources": [{"id": "s1", "kind": "design", "text": "Parapet height: 1.1 m\n"}]},
        }
        out_conflict, rep_conflict = resolve_house_design_sources(self.store, conflict_req)
        self.assertTrue(any(i["field"] == "auto_layout.roof.parapet_height_m" for i in rep_conflict["issues"]))
        self.assertEqual(out_conflict["auto_layout"]["roof"]["parapet_height_m"], 0.4)

    def test_contradictions_with_explicit_caller_fields_always_block_without_overwriting(self):
        cases = [
            (
                {"year": 2023},
                "Simulation year: 2024\nRoof length: 40 m\nRoof width: 20 m\n",
                lambda r: r["year"] == 2023,
            ),
            (
                {"site_name": "Explicit.SIT"},
                "Site file: Source.SIT\nRoof length: 40 m\nRoof width: 20 m\n",
                lambda r: r["site_name"] == "Explicit.SIT",
            ),
            (
                {"auto_layout": {"roof": {"length_m": 30.0, "width_m": 20.0}}},
                "Roof length: 45 m\nRoof width: 20 m\n",
                lambda r: r["auto_layout"]["roof"]["length_m"] == 30.0,
            ),
            (
                {"auto_layout": {"roof": {"length_m": 40.0, "width_m": 20.0}, "tilt_deg": 10.0}},
                "Tilt: 22 deg\n",
                lambda r: r["auto_layout"]["tilt_deg"] == 10.0,
            ),
            (
                {"auto_layout": {"roof": {"length_m": 40.0, "width_m": 20.0}, "modules_per_string": 14}},
                "Modules per string: 20\n",
                lambda r: r["auto_layout"]["modules_per_string"] == 14,
            ),
            (
                {"auto_layout": {"roof": {"length_m": 40.0, "width_m": 20.0}, "target_dc_kw": 80.0}},
                "DC capacity: 120 kWp\n",
                lambda r: r["auto_layout"]["target_dc_kw"] == 80.0,
            ),
        ]
        for overrides, src_text, check_retained in cases:
            req = {
                "purpose": "new_design",
                "new_project": "Conflict.PRJ",
                "variant_name": "VC0",
                **overrides,
                "design_sources": {"sources": [{"id": "doc", "kind": "design", "text": src_text}]},
            }
            out_req, rep = resolve_house_design_sources(self.store, req)
            self.assertTrue(rep["issues"], f"Expected blocking issue for {overrides}")
            self.assertTrue(check_retained(out_req), f"Explicit field was overwritten for {overrides}")

    def test_as_built_preserves_subarrays_and_blocks_topology_mismatch(self):
        base_subarrays = [
            {"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 16, "n_string_ch": 4, "n_inverter": 1}
        ]
        ok_req = {
            "purpose": "as_built",
            "new_project": "AsBuiltRoof.PRJ",
            "pan_name": self.pan_name,
            "ond_name": self.ond_name,
            "variant_name": "VC0",
            "year": 2024,
            "site_name": "S.SIT",
            "met_name": "M.MET",
            "subarrays": base_subarrays,
            "auto_layout": {"roof": {"length_m": 40.0, "width_m": 20.0}},
            "design_sources": {
                "sources": [
                    {"id": "sld", "kind": "single_line", "text": "Module count: 64\nString count: 4\nModules per string: 16\nDC capacity: 30 kWp\n"}
                ]
            },
        }
        out_ok, rep_ok = resolve_house_design_sources(self.store, ok_req)
        self.assertEqual(rep_ok["issues"], [], rep_ok["issues"])
        self.assertEqual(out_ok["subarrays"], base_subarrays)
        self.assertEqual(rep_ok["verified_totals"]["module_count"], 64)
        self.assertEqual(rep_ok["verified_totals"]["string_count"], 4)
        # Unverified target_dc_kw must not be injected on as_built with explicit subarrays
        self.assertNotIn("target_dc_kw", out_ok["auto_layout"])

        bad_req = {
            **ok_req,
            "design_sources": {
                "sources": [
                    {"id": "sld", "kind": "single_line", "text": "Module count: 80\nString count: 5\nModules per string: 16\n"}
                ]
            },
        }
        out_bad, rep_bad = resolve_house_design_sources(self.store, bad_req)
        self.assertTrue(any(i["field"] == "subarrays" for i in rep_bad["issues"]))
        self.assertEqual(out_bad["subarrays"], base_subarrays)

        # As-built without subarrays must block when sources lock string_count/module_count
        dropped_req = {
            "purpose": "as_built",
            "new_project": "AsBuiltNoSub.PRJ",
            "variant_name": "VC0",
            "year": 2024,
            "site_name": "S.SIT",
            "met_name": "M.MET",
            "auto_layout": {"roof": {"length_m": 40.0, "width_m": 20.0}},
            "design_sources": {
                "sources": [
                    {"id": "sld", "kind": "single_line", "text": "String count: 6\nModules per string: 16\n"}
                ]
            },
        }
        _, rep_dropped = resolve_house_design_sources(self.store, dropped_req)
        self.assertTrue(any(i["field"] == "subarrays" for i in rep_dropped["issues"]))

    def test_summarize_sources_and_attach_house_design_facts_compact_and_redacted(self):
        sha_val = hashlib.sha256(b"roof-doc").hexdigest()
        full_report = {
            "issues": [{"field": "target_dc_kw", "message": "Sources disagree on DC capacity"}],
            "warnings": [],
            "questions": [{"priority": "blocker", "field": "target_dc_kw", "message": "Confirm kWp vs kWac"}],
            "conflicts": [{"field": "target_dc_kw", "message": "Disagreement", "facts": ["f1", "f2"]}],
            "conflict_impacts": [{"field": f"f{i}", "delta_pct": float(i)} for i in range(15)],
            "top_decision_question": {
                "field": "target_dc_kw",
                "priority": "blocker",
                "message": "Clarify 100 kWp vs 120 kWp nameplate",
                "impact_scenarios": [{"label": "100 kWp", "delta_pct": -16.7}, {"label": "120 kWp", "delta_pct": 0.0}],
            },
            "decisions": {"year": {"fact": "f1", "level": "A"}, "tilt": {"fact": "f2", "level": "B"}},
            "decision_summary": {"levels": {"A": 1, "B": 1, "E": 1}, "unresolved": ["target_dc_kw"], "assumed_or_transcribed": []},
            "binding_sha256": "a" * 64,
            "review_required": True,
            "sources": [
                {
                    "id": "doc1",
                    "kind": "design",
                    "format": "pdf",
                    "sha256": sha_val,
                    "bytes": 2048,
                    "path": "C:/Users/private/secret_roof.pdf",
                    "locator": "/mnt/private/roof",
                    "text": "SENSITIVE RAW TEXT",
                }
            ],
            "facts": [{"id": "f1", "field": "year", "value": 2024}, {"id": "f2", "field": "tilt", "value": 12.0}],
        }
        compact = summarize_sources(full_report)
        self.assertEqual(compact["top_decision_question"]["field"], "target_dc_kw")
        self.assertEqual(len(compact["conflict_impacts"]), 10)
        self.assertEqual(compact["decisions"]["year"], {"fact": "f1", "level": "A"})
        self.assertEqual(compact["sources"], [{"id": "doc1", "kind": "design", "format": "pdf", "sha256": sha_val}])
        encoded = json.dumps(compact, ensure_ascii=False).encode("utf-8")
        self.assertLess(len(encoded), 8192)
        self.assertNotIn(b"secret_roof.pdf", encoded)
        self.assertNotIn(b"SENSITIVE RAW TEXT", encoded)
        self.assertNotIn(b"/mnt/private", encoded)

        result: dict = {"status": "completed"}
        attach_house_design_facts(result, full_report, verbose=False)
        self.assertEqual(result["design_facts"]["binding_sha256"], "a" * 64)
        self.assertEqual(result["design_facts"]["top_decision_question"]["field"], "target_dc_kw")
        self.assertEqual(len(result["design_facts"]["conflict_impacts"]), 10)


class HandoverDecisionLedgerTests(unittest.TestCase):
    def test_handover_persists_redacted_decision_ledger_and_summary(self):
        sha_src = "b" * 64
        sha_bind = "c" * 64
        result = {
            "status": "completed",
            "native_consumption_verified": True,
            "design_facts": {
                "issues": [{"field": "target_dc_kw", "message": "Confirm capacity basis"}],
                "warnings": [{"field": "tilt", "message": "Check tilt revision"}],
                "questions": [{"priority": "blocker", "field": "target_dc_kw", "message": "Pick 100 or 120 kWp"}],
                "conflicts": [{"field": "target_dc_kw", "message": "Conflict", "facts": ["f1", "f2"]}],
                "conflict_impacts": [
                    {
                        "field": "target_dc_kw",
                        "delta_pct": 16.7,
                        "source_path": "C:/private/leak.pdf",
                        "raw_text": "DO_NOT_LEAK_TEXT",
                    }
                ],
                "top_decision_question": {
                    "field": "target_dc_kw",
                    "message": "Select DC capacity basis",
                    "excerpt": "DO_NOT_LEAK_EXCERPT",
                    "scenarios": [{"label": "A", "value": "100 kWp"}],
                },
                "decisions": {"year": {"fact": "f1", "level": "A"}, "tilt": {"fact": "f2", "level": "D"}},
                "decision_summary": {"levels": {"A": 1, "D": 1, "E": 1}, "unresolved": ["target_dc_kw"], "assumed_or_transcribed": ["tilt"]},
                "binding_sha256": sha_bind,
                "review_required": True,
                "facts": [{"id": "f1"}, {"id": "f2"}, {"id": "f3"}],
                "sources": [
                    {
                        "id": "roof_spec",
                        "kind": "design",
                        "format": "pdf",
                        "sha256": sha_src,
                        "bytes": 4096,
                        "path": "C:/Users/alice/roof_spec.pdf",
                        "locator": "/home/alice/roof_spec.pdf",
                        "text": "RAW_SOURCE_PAYLOAD_SECRET",
                    }
                ],
            },
        }
        inventory = _Inventory()
        docs = engineering_documents(
            inventory,
            {"project": "RoofHandover", "variant": "VC0", "design_digest": "d" * 64},
            result,
            {"purpose": "new_design", "year": 2024},
            [],
            {},
        )
        summary = json.loads(docs["engineering/summary.json"].decode("utf-8"))["engineering_summary"]
        assumptions = json.loads(docs["engineering/assumptions.json"].decode("utf-8"))["assumptions_and_gaps"]

        df_summary = summary["design_facts_summary"]
        self.assertEqual(df_summary["source_count"], 1)
        self.assertEqual(df_summary["fact_count"], 3)
        self.assertEqual(df_summary["conflict_count"], 1)
        self.assertEqual(df_summary["binding_sha256"], sha_bind)
        self.assertTrue(df_summary["review_required"])
        self.assertEqual(df_summary["decision_summary"]["levels"]["A"], 1)
        self.assertEqual(df_summary["top_decision_question"]["field"], "target_dc_kw")

        df_assump = assumptions["design_facts"]
        self.assertEqual(df_assump["binding_sha256"], sha_bind)
        self.assertEqual(df_assump["decisions"]["year"], {"fact": "f1", "level": "A"})
        self.assertEqual(df_assump["decision_summary"]["unresolved"], ["target_dc_kw"])
        self.assertEqual(df_assump["top_decision_question"]["field"], "target_dc_kw")
        self.assertEqual(df_assump["conflict_impacts"][0]["delta_pct"], 16.7)
        self.assertEqual(
            df_assump["sources"],
            [{"id": "roof_spec", "kind": "design", "format": "pdf", "sha256": sha_src, "bytes": 4096}],
        )

        # Strict redaction: zero raw text or host paths anywhere in the delivery documents
        blob = "\n".join(v.decode("utf-8") for v in docs.values())
        for forbidden in (
            "C:/Users/alice/roof_spec.pdf",
            "/home/alice/roof_spec.pdf",
            "C:/private/leak.pdf",
            "RAW_SOURCE_PAYLOAD_SECRET",
            "DO_NOT_LEAK_TEXT",
            "DO_NOT_LEAK_EXCERPT",
        ):
            self.assertNotIn(forbidden, blob)

    def test_handover_without_design_facts_preserves_legacy_schema(self):
        inventory = _Inventory()
        docs = engineering_documents(
            inventory,
            {"project": "Legacy", "variant": "VC0", "design_digest": "e" * 64},
            {"status": "completed"},
            {},
            [],
            {},
        )
        summary = json.loads(docs["engineering/summary.json"].decode("utf-8"))["engineering_summary"]
        assumptions = json.loads(docs["engineering/assumptions.json"].decode("utf-8"))["assumptions_and_gaps"]
        self.assertNotIn("design_facts_summary", summary)
        self.assertEqual(assumptions["design_facts"], {})


class ReportDesignFactsCardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "Results").mkdir(parents=True, exist_ok=True)
        self.csv_path = _write_minimal_csv(self.root / "Results" / "v093_case.csv")

    def test_report_renders_escaped_bilingual_provenance_card(self):
        design_facts = {
            "source_count": 3,
            "binding_sha256": "0123456789abcdef9999888877776666555544443333222211110000abcdef01",
            "decision_summary": {"levels": {"A": 4, "B": 2, "C": 1, "D": 1, "E": 1}},
            "top_decision_question": {
                "field": "target_dc_kw<script>alert(1)</script>",
                "priority": "blocker",
                "message": "Confirm DC capacity: <b>100 kWp vs 120 kWp</b>",
                "impact_scenarios": [
                    {"label": "Brief <A>", "value": "100 kWp", "delta_pct": "-16.7%"},
                    {"label": "SLD \"B\"", "value": "120 kWp", "delta_pct": "0.0%"},
                ],
            },
            "conflicts": [
                {"field": "tilt", "message": "10 deg vs 15 deg <img src=x onerror=alert(1)>", "facts": ["f1", "f2"]},
            ],
            "questions": [
                {"priority": "input", "field": "weather.met_name", "message": "Confirm TMY vs 2024 MET"},
            ],
        }
        zh_res = generate_report(
            workspace=self.root,
            title="V093 溯源报告",
            output_name="v093_zh.html",
            scenarios=[{"label": "Base", "csv_name": self.csv_path.name, "installed_dc_kw": 80.0}],
            language="zh",
            design_facts=design_facts,
        )
        en_res = generate_report(
            workspace=self.root,
            title="V093 Provenance Report",
            output_name="v093_en.html",
            scenarios=[{"label": "Base", "csv_name": self.csv_path.name, "installed_dc_kw": 80.0}],
            language="en",
            design_facts=design_facts,
        )
        self.assertTrue(zh_res["has_design_facts"])
        self.assertTrue(en_res["has_design_facts"])

        zh_html = Path(zh_res["report_path"]).read_text(encoding="utf-8")
        en_html = Path(en_res["report_path"]).read_text(encoding="utf-8")

        self.assertIn("工程资料溯源与关键待确认项", zh_html)
        self.assertIn("关键待确认决策", zh_html)
        self.assertIn("Design Fact Provenance &amp; Open Decisions", en_html)
        self.assertIn("Top Decision Question", en_html)
        for doc in (zh_html, en_html):
            self.assertIn("0123456789abcdef", doc)
            self.assertNotIn("0123456789abcdef9999", doc)
            self.assertIn("A: 4 · B: 2 · C: 1 · D: 1 · E: 1", doc)
            self.assertIn("weather.met_name", doc)
            self.assertIn("100 kWp", doc)
            # Strict XSS escaping
            self.assertNotIn("<script>alert(1)</script>", doc)
            self.assertNotIn("<img src=x onerror=alert(1)>", doc)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", doc)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", doc)

    def test_report_with_design_facts_none_is_byte_identical(self):
        import uuid
        fixed_now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        def _seq_uuid():
            counter = iter(range(1, 100))
            return lambda: uuid.UUID(int=next(counter))

        with patch("pvsyst_auto.workflows.report.datetime", _FixedDatetime):
            with patch("uuid.uuid4", side_effect=_seq_uuid()):
                res_omitted = generate_report(
                    workspace=self.root,
                    title="Byte Identical Check",
                    output_name="no_df_1.html",
                    scenarios=[{"label": "Base", "csv_name": self.csv_path.name}],
                    language="en",
                )
            with patch("uuid.uuid4", side_effect=_seq_uuid()):
                res_none = generate_report(
                    workspace=self.root,
                    title="Byte Identical Check",
                    output_name="no_df_2.html",
                    scenarios=[{"label": "Base", "csv_name": self.csv_path.name}],
                    language="en",
                    design_facts=None,
                )
        bytes_omitted = Path(res_omitted["report_path"]).read_bytes()
        bytes_none = Path(res_none["report_path"]).read_bytes()
        self.assertEqual(bytes_omitted, bytes_none)
        self.assertNotIn(b"Design Fact Provenance", bytes_none)
        self.assertNotIn("has_design_facts", res_none)
        self.assertEqual(render_design_facts_html(None, language="zh"), "")
        self.assertEqual(render_design_facts_html({}, language="en"), "")

    def test_end_to_end_conflict_impact_flows_to_summary_handover_and_html(self):
        store = VariantStore(self.root, ComponentStore(self.root))
        _, report = resolve_house_design_sources(
            store,
            {
                "purpose": "new_design",
                "design_sources": {
                    "inspect_only": True,
                    "sources": [
                        {"id": "brief", "kind": "design", "text": "Project capacity: 500 kW\nRoof area: 1500 m2\n"},
                    ],
                },
            },
        )
        self.assertTrue(report["issues"])
        self.assertTrue(report.get("conflict_impacts"))
        self.assertIsNotNone(report.get("top_decision_question"))

        compact = summarize_sources(report)
        self.assertLess(len(json.dumps(compact, ensure_ascii=False).encode("utf-8")), 8192)
        self.assertTrue(compact.get("conflict_impacts"))
        self.assertIsNotNone(compact.get("top_decision_question"))

        docs = engineering_documents(
            _Inventory(),
            {"project": "E2EFlow", "variant": "VC0", "design_digest": "f" * 64},
            {"status": "completed", "design_facts": report},
            {"purpose": "new_design"},
            [],
            {},
        )
        summary = json.loads(docs["engineering/summary.json"].decode("utf-8"))["engineering_summary"]
        assump = json.loads(docs["engineering/assumptions.json"].decode("utf-8"))["assumptions_and_gaps"]
        self.assertEqual(summary["design_facts_summary"]["source_count"], 1)
        self.assertIsNotNone(summary["design_facts_summary"]["top_decision_question"])
        self.assertTrue(assump["design_facts"]["conflict_impacts"])

        rep_res = generate_report(
            workspace=self.root,
            title="End-to-End Flow",
            output_name="e2e_df.html",
            scenarios=[{"label": "Base", "csv_name": self.csv_path.name}],
            language="en",
            design_facts=compact,
        )
        rep_html = Path(rep_res["report_path"]).read_text(encoding="utf-8")
        self.assertIn("Design Fact Provenance &amp; Open Decisions", rep_html)
        self.assertIn("Top Decision Question", rep_html)
        self.assertIn("dc_mwp", rep_html)


if __name__ == "__main__":
    unittest.main()

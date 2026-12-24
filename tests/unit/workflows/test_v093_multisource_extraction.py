"""Unit tests for v0.93.0 multi-source project fact extraction (DXF, PDF layout, SLD, ambiguous capacity)."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.workflows._design_facts_extract import _Block, _read_source, _records
from pvsyst_auto.workflows._design_facts_geo import (
    compact_pdf_layout_text,
    extract_pdf_page_text,
    parse_sld_line,
)
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests._pdf_stub import ensure_pypdf_or_stub


def _lwpoly(layer: str, pts: list[tuple[float, float]], *, elev: float = 0.0, thickness: float = 0.0) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(pts)), "70", "1"]
    if elev:
        lines.extend(["38", f"{elev:.3f}"])
    if thickness:
        lines.extend(["39", f"{thickness:.3f}"])
    for x, y in pts:
        lines.extend(["10", f"{x:.3f}", "20", f"{y:.3f}"])
    return "\n".join(lines)


def _ascii_dxf(entities: list[str], *, insunits: int = 6) -> str:
    return "\n".join([
        "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", str(insunits), "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES", *entities, "0", "ENDSEC", "0", "EOF", "",
    ])


def _minimal_pdf(page_streams: list[str]) -> bytes:
    """Build a valid minimal binary PDF 1.4 with one or more Helvetica text streams."""
    objs: list[bytes] = [b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"]
    kids = " ".join(f"{3 + i * 2} 0 R" for i in range(len(page_streams)))
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_streams)} >>\nendobj\n".encode("ascii"))
    font_id = 3 + len(page_streams) * 2
    for i, stream in enumerate(page_streams):
        page_id = 3 + i * 2
        content_id = 4 + i * 2
        objs.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )
        raw_stream = stream.encode("latin-1")
        objs.append(
            f"{content_id} 0 obj\n<< /Length {len(raw_stream)} >>\nstream\n".encode("ascii")
            + raw_stream
            + b"\nendstream\nendobj\n"
        )
    objs.append(f"{font_id} 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n".encode("ascii"))
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _resolved_values(report: dict) -> dict[str, object]:
    by_id = {fact["id"]: fact for fact in report["facts"]}
    return {field: by_id[fid]["value"] for field, fid in report["resolved"].items()}


class DxfSourceExtractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)

    def test_dxf_boundary_exclusion_and_3d_obstacle_ingestion(self):
        # Place DXF outside UserData to verify arbitrary workspace-relative read_attachment path support.
        dxf_dir = self.ws / "drawings"
        dxf_dir.mkdir()
        dxf_path = dxf_dir / "roof_layout.dxf"
        boundary = _lwpoly("BOUNDARY", [(0, 0), (60, 0), (60, 40), (0, 40)])
        keepout = _lwpoly("EXCLUSION_HVAC", [(10, 10), (30, 10), (30, 20), (10, 20)])
        obstacle = _lwpoly("OBSTACLE_PENTHOUSE", [(40, 25), (46, 25), (46, 31), (40, 31)], elev=0.0, thickness=4.5)
        dxf_path.write_text(_ascii_dxf([boundary, keepout, obstacle]), encoding="utf-8")
        initial_files = set(self.ws.rglob("*"))

        spec = {
            "design_sources": {
                "sources": [
                    {
                        "id": "cad_roof",
                        "kind": "layout",
                        "path": "drawings/roof_layout.dxf",
                        "sha256": hashlib.sha256(dxf_path.read_bytes()).hexdigest(),
                    }
                ]
            }
        }
        _, report = resolve_design_facts(self.ws, spec)
        self.assertEqual(report["issues"], [], report)
        self.assertEqual(set(self.ws.rglob("*")), initial_files)

        vals = _resolved_values(report)
        self.assertAlmostEqual(vals["gross_area_m2"], 2400.0)
        self.assertAlmostEqual(vals["exclusion_area_m2"], 200.0)
        self.assertAlmostEqual(vals["available_area_m2"], 2200.0)
        self.assertEqual(vals["obstacle_count"], 1)
        self.assertAlmostEqual(vals["roof_length_m"], 60.0)
        self.assertAlmostEqual(vals["roof_width_m"], 40.0)

        src_summary = report["sources"][0]
        self.assertEqual(src_summary["format"], "dxf")
        dxf_summary = src_summary["dxf_summary"]
        self.assertEqual(dxf_summary["gross_area_m2"], 2400.0)
        self.assertEqual(dxf_summary["exclusion_area_m2"], 200.0)
        self.assertEqual(dxf_summary["available_area_m2"], 2200.0)
        self.assertEqual(dxf_summary["obstacle_count"], 1)
        self.assertEqual(dxf_summary["unit_scale"], 1.0)
        self.assertEqual(set(dxf_summary["layers"]), {"BOUNDARY", "EXCLUSION_HVAC", "OBSTACLE_PENTHOUSE"})
        self.assertEqual(dxf_summary["bounds_m"], {"min_x": 0.0, "max_x": 60.0, "min_y": 0.0, "max_y": 40.0})

    def test_dxf_without_exclusions_and_oversized_exclusion_cap(self):
        clean_path = self.ws / "clean.dxf"
        clean_path.write_text(_ascii_dxf([_lwpoly("SITE_BOUNDARY", [(0, 0), (50, 0), (50, 20), (0, 20)])]), encoding="utf-8")
        _, report = resolve_design_facts(
            self.ws,
            {"design_sources": {"sources": [{"id": "clean", "kind": "layout", "path": "clean.dxf"}]}},
        )
        self.assertEqual(report["issues"], [], report)
        vals = _resolved_values(report)
        self.assertAlmostEqual(vals["gross_area_m2"], 1000.0)
        self.assertAlmostEqual(vals["exclusion_area_m2"], 0.0)
        self.assertAlmostEqual(vals["available_area_m2"], 1000.0)
        self.assertEqual(vals["obstacle_count"], 0)

        capped_path = self.ws / "capped.dxf"
        capped_path.write_text(
            _ascii_dxf([
                _lwpoly("SITE_BOUNDARY", [(0, 0), (20, 0), (20, 20), (0, 20)]),
                _lwpoly("EXCLUSION_1", [(0, 0), (25, 0), (25, 25), (0, 25)]),
            ]),
            encoding="utf-8",
        )
        _, capped_report = resolve_design_facts(
            self.ws,
            {"design_sources": {"sources": [{"id": "capped", "kind": "layout", "path": "capped.dxf"}]}},
        )
        self.assertEqual(capped_report["issues"], [], capped_report)
        self.assertEqual(capped_report["sources"][0]["dxf_summary"]["exclusion_area_m2"], 400.0)
        self.assertEqual(capped_report["sources"][0]["dxf_summary"]["available_area_m2"], 0.0)

        # A sub-square-metre remainder belongs in the drawing summary only.
        capped_path.write_text(_ascii_dxf([
            _lwpoly("SITE_BOUNDARY", [(0, 0), (10, 0), (10, 10), (0, 10)]),
            _lwpoly("EXCLUSION_1", [(0, 0), (10, 0), (10, 9.96), (0, 9.96)]),
        ]), encoding="utf-8")
        _, narrow = resolve_design_facts(
            self.ws, {"design_sources": {"sources": [{"id": "net", "kind": "layout", "path": capped_path.name}]}},
        )
        self.assertEqual(narrow["sources"][0]["dxf_summary"]["available_area_m2"], 0.4)
        self.assertNotIn("available_area_m2", narrow["resolved"])

    def test_malformed_and_binary_dxf_raise_clean_issue_without_crash(self):
        for name, content in (
            ("bad.dxf", b"not a valid dxf document"),
            ("binary.dxf", b"AutoCAD Binary DXF\r\n\x1a\x00binary-payload"),
            ("empty.dxf", b"   \n"),
        ):
            with self.subTest(name=name):
                (self.ws / name).write_bytes(content)
                _, report = resolve_design_facts(
                    self.ws,
                    {"design_sources": {"sources": [{"id": "bad_cad", "kind": "layout", "path": name}]}},
                )
                self.assertTrue(report["issues"], report)
                self.assertIn("Cannot read source:", report["issues"][0]["message"])


class LayoutAwarePdfTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        ctx = ensure_pypdf_or_stub()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_pdf_multicolumn_schedule_and_plain_kv_extraction(self):
        stream = "\n".join([
            "BT",
            "/F1 10 Tf",
            "50 750 Td (Tilt: 18 deg) Tj",
            "0 -20 Td (Field) Tj 160 0 Td (Value) Tj 100 0 Td (Unit) Tj",
            "-260 -16 Td (DC capacity) Tj 160 0 Td (600) Tj 100 0 Td (kWp) Tj",
            "-260 -16 Td (Available area) Tj 160 0 Td (12500) Tj 100 0 Td (m2) Tj",
            "-260 -16 Td (Grid export limit) Tj 160 0 Td (0.5) Tj 100 0 Td (MW) Tj",
            "-260 -16 Td (Module count) Tj 160 0 Td (1000) Tj",
            "-160 -26 Td (Field) Tj 160 0 Td (Value) Tj",
            "-160 -16 Td (Roof length) Tj 160 0 Td (95 m) Tj",
            "-160 -16 Td (Roof width) Tj 160 0 Td (45 m) Tj",
            "ET",
        ])
        pdf_path = self.ws / "schedule.pdf"
        pdf_path.write_bytes(_minimal_pdf([stream]))

        spec, report = resolve_design_facts(
            self.ws,
            {"design_sources": {"sources": [{"id": "pdf_sched", "kind": "schedule", "path": "schedule.pdf"}]}},
        )
        self.assertEqual(report["issues"], [], report)
        vals = _resolved_values(report)
        self.assertEqual(spec["tilt"], 18.0)
        self.assertEqual(spec["target_dc_kw"], 600.0)
        self.assertEqual(vals["available_area_m2"], 12500.0)
        self.assertEqual(vals["grid_export_limit_kw"], 500.0)
        self.assertEqual(vals["module_count"], 1000)
        self.assertEqual(vals["roof_length_m"], 95.0)
        self.assertEqual(vals["roof_width_m"], 45.0)

    def test_pdf_scanned_single_line_still_blocked_and_fallback_works(self):
        scanned_path = self.ws / "scanned_sld.pdf"
        scanned_path.write_bytes(_minimal_pdf(["BT /F1 10 Tf 50 750 Td (   ) Tj ET"]))
        _, report = resolve_design_facts(
            self.ws,
            {"design_sources": {"sources": [{"id": "sld", "kind": "single_line", "path": "scanned_sld.pdf"}]}},
        )
        self.assertTrue(any("Unresolved single-line drawing on page 1" in item["message"] for item in report["issues"]), report)

        class _LegacyPage:
            def extract_text(self):
                return "Tilt: 15 deg"

        class _SparseLayoutPage:
            def extract_text(self, extraction_mode="plain"):
                return "Tilt" if extraction_mode == "layout" else "Tilt: 15 deg"

        self.assertEqual(extract_pdf_page_text(_LegacyPage()), "Tilt: 15 deg")
        self.assertEqual(extract_pdf_page_text(_SparseLayoutPage()), "Tilt: 15 deg")

    def test_compact_pdf_layout_preserves_plain_kv_and_compacts_tables(self):
        raw = "\n".join([
            "Acme Solar Engineering                    Page 1 of 1",
            "",
            "Tilt: 20 deg",
            "DC capacity:          500 kWp",
            "",
            "Field                 Value         Unit",
            "Available area        18000         m2",
            "Module count          1000",
        ])
        compacted = compact_pdf_layout_text(raw)
        lines = compacted.splitlines()
        self.assertIn("Tilt: 20 deg", lines)
        self.assertIn("DC capacity: 500 kWp", lines)
        self.assertIn("| Field | Value | Unit |", lines)
        self.assertIn("| Available area | 18000 | m2 |", lines)
        self.assertIn("| Module count | 1000 |  |", lines)


class BilingualSldWiringTests(unittest.TestCase):
    def test_chinese_sld_string_links_normalize_to_canonical_wire(self):
        cases = [
            ("组串 S1 -> 逆变器 INV1 / MPPT 1", "String S1 -> INV1/MPPT 1"),
            ("组串S1 → INV1/MPPT1", "String S1 -> INV1/MPPT 1"),
            ("光伏组串 S1 -> 1#逆变器 / MPPT 1", "String S1 -> INV1/MPPT 1"),
            ("光伏组串 S2 → 2号逆变器 / MPPT2", "String S2 -> INV2/MPPT 2"),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                self.assertEqual(parse_sld_line(line), [("string_connection", expected)])

    def test_compact_mppt_feeder_expansion_and_topology_derivation(self):
        self.assertEqual(
            parse_sld_line("INV1/MPPT1: 2 strings x 18 modules"),
            [
                ("string_connection", "String INV1_M1_S1 -> INV1/MPPT 1"),
                ("string_connection", "String INV1_M1_S2 -> INV1/MPPT 1"),
                ("modules_per_string", "18"),
            ],
        )
        self.assertEqual(
            parse_sld_line("INV1-MPPT1: 2x18"),
            [
                ("string_connection", "String INV1_M1_S1 -> INV1/MPPT 1"),
                ("string_connection", "String INV1_M1_S2 -> INV1/MPPT 1"),
                ("modules_per_string", "18"),
            ],
        )
        self.assertEqual(
            parse_sld_line("1#逆变器 MPPT2: 2串×18块"),
            [
                ("string_connection", "String INV1_M2_S1 -> INV1/MPPT 2"),
                ("string_connection", "String INV1_M2_S2 -> INV1/MPPT 2"),
                ("modules_per_string", "18"),
            ],
        )
        self.assertEqual(
            parse_sld_line("INV1 / MPPT 1: 2串 x 18块"),
            [
                ("string_connection", "String INV1_M1_S1 -> INV1/MPPT 1"),
                ("string_connection", "String INV1_M1_S2 -> INV1/MPPT 1"),
                ("modules_per_string", "18"),
            ],
        )

        sld_text = "\n".join([
            "INV1/MPPT1: 2 strings x 18 modules",
            "1#逆变器 MPPT2: 2串×18块",
        ])
        _, report = resolve_design_facts(
            Path("."),
            {"design_sources": {"sources": [{"id": "sld", "kind": "single_line", "text": sld_text}]}},
        )
        self.assertEqual(report["issues"], [], report)
        self.assertEqual(report["topology"]["string_count"], 4)
        self.assertEqual(report["topology"]["inverter_count"], 1)
        self.assertEqual(report["topology"]["used_mppt_count"], 2)
        self.assertEqual(report["topology"]["modules_per_string"], 18)
        self.assertEqual(report["topology"]["module_count"], 72)
        self.assertEqual(report["topology"]["mppt_allocation"], {"inv1/1": 2, "inv1/2": 2})

    def test_non_sld_dimensions_and_out_of_bounds_never_trigger(self):
        for line in (
            "60 m x 35 m",
            "Roof dimensions: 60 m x 35 m",
            "Roof size: 60 x 35",
            "Building A / Zone 1: 2 x 18",
            "MPPT 1: 2 strings x 18 modules",
            "INV1/MPPT1: 60 m x 35 m",
            "INV1/MPPT1: 0 strings x 18 modules",
            "INV1/MPPT1: 65 strings x 18 modules",
            "INV1/MPPT1: 2 strings x 201 modules",
        ):
            with self.subTest(line=line):
                self.assertEqual(parse_sld_line(line), [])


class AmbiguousCapacityAndVocabularyTests(unittest.TestCase):
    def test_ambiguous_capacity_does_not_abort_document_extraction(self):
        doc = "\n".join([
            "光伏装机容量：10 MW",
            "屋面净面积：18000 m2",
            "并网容量：3 MW",
        ])
        entry = {"id": "brief", "kind": "design", "text": doc}
        report = {"sources": [], "issues": [], "warnings": [], "questions": []}
        _, blocks = _read_source(Path("."), entry, report)
        recs = list(_records(blocks[0], entry, "text"))
        self.assertEqual(
            [(r.label, r.value) for r in recs],
            [
                ("ambiguous_capacity_kw", "10 MW"),
                ("屋面净面积", "18000 m2"),
                ("并网容量", "3 MW"),
            ],
        )

        # Verify table form also captures all rows without aborting.
        table_doc = "|field|value|unit|\n|光伏装机容量|10|MW|\n|屋面净面积|18000|m2|\n|并网容量|3|MW|"
        table_recs = list(_records(_Block(table_doc), entry, "text"))
        self.assertEqual(
            [(r.label, r.value) for r in table_recs],
            [
                ("ambiguous_capacity_kw", "10 MW"),
                ("屋面净面积", "18000 m2"),
                ("并网容量", "3 MW"),
            ],
        )

        # Verify full resolve_design_facts retains all three resolved facts (without losing later lines).
        spec, full_report = resolve_design_facts(
            Path("."),
            {"design_sources": {"sources": [entry]}},
        )
        self.assertNotIn("target_dc_kw", spec)
        vals = _resolved_values(full_report)
        self.assertEqual(vals["ambiguous_capacity_kw"], 10000.0)
        self.assertEqual(vals["available_area_m2"], 18000.0)
        self.assertEqual(vals["grid_export_limit_kw"], 3000.0)

    def test_ambiguous_labels_qualified_units_and_explicit_dc_mapping(self):
        entry = {"id": "cap", "kind": "design", "text": ""}
        for label in (
            "光伏装机容量", "装机容量", "拟建容量", "项目容量",
            "Installed capacity", "Project capacity", "System capacity", "Plant capacity",
        ):
            for val in ("10 MW", "500 kW", "1000 W"):
                with self.subTest(label=label, val=val):
                    recs = list(_records(_Block(f"{label}: {val}"), entry, "text"))
                    self.assertEqual(len(recs), 1)
                    self.assertEqual(recs[0].label, "ambiguous_capacity_kw")

        for text, expected_kw in (
            ("光伏装机容量：10 MWp", 10000.0),
            ("拟建容量：10 MWp", 10000.0),
            ("Installed capacity: 500 kWp", 500.0),
            ("直流容量：10 MW", 10000.0),
            ("DC capacity: 10 MW", 10000.0),
        ):
            with self.subTest(text=text):
                spec, report = resolve_design_facts(
                    Path("."),
                    {"design_sources": {"sources": [{"id": "dc", "kind": "design", "text": text}]}},
                )
                self.assertEqual(spec.get("target_dc_kw"), expected_kw, report)

        # AC nameplate capacity alone does not establish an export restriction.
        for text in ("装机容量：10 MWac", "光伏装机容量：10 MWac", "Installed capacity: 10000 kWac"):
            with self.subTest(text=text):
                text += "\nInverter model: SG110CX\nInverter nominal AC power: 110 kW\nInverter count: 100"
                _, report = resolve_design_facts(
                    Path("."),
                    {"design_sources": {"sources": [{"id": "ac", "kind": "design", "text": text}]}},
                )
                vals = _resolved_values(report)
                self.assertNotIn("ambiguous_capacity_kw", vals)
                self.assertEqual(vals["ac_capacity_kw"], 10000.0)
                self.assertEqual(vals["inverter.total_nominal_ac_kw"], 11000.0)
                self.assertNotIn("grid_export_limit_kw", vals)
                self.assertFalse(any(i["field"] == "grid_export_limit_kw" for i in report["issues"]))

    def test_new_v093_vocabulary_fields(self):
        doc = "\n".join([
            "并网批复容量：4.5 MW",
            "可用屋面面积：2.2 公顷",
            "极端最低温度：-15.5 ℃",
            "电表年份：2024",
            "年用电量：350 万度",
            "女儿墙高度：1.2 m",
        ])
        _, report = resolve_design_facts(
            Path("."),
            {"design_sources": {"sources": [{"id": "vocab", "kind": "design", "text": doc}]}},
        )
        self.assertEqual(report["issues"], [], report)
        vals = _resolved_values(report)
        self.assertAlmostEqual(vals["grid_export_limit_kw"], 4500.0)
        self.assertAlmostEqual(vals["available_area_m2"], 22000.0)
        self.assertAlmostEqual(vals["design_min_temp_c"], -15.5)
        self.assertEqual(vals["meter_year"], 2024)
        self.assertAlmostEqual(vals["annual_load_kwh"], 3_500_000.0)
        self.assertAlmostEqual(vals["parapet_height_m"], 1.2)


if __name__ == "__main__":
    unittest.main()

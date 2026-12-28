"""Unit tests for v0.93.0 layout-aware multi-column PDF datasheets & model disambiguation."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests._pdf_stub import ensure_pypdf_or_stub

from pvsyst_auto.components._ond_text import extract_ond
from pvsyst_auto.components._pan_text import extract_pan
from pvsyst_auto.components._pdf_table import (
    _compact_layout_line,
    extract_pdf_layout_text,
)
from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _positioned_stream(
    items: list[tuple[float, float, str]],
    *,
    font_size: int = 8,
) -> str:
    """Build a PDF content stream using absolute text matrices (Tm) for exact (x, y) placement."""
    lines = ["BT", f"/F1 {font_size} Tf"]
    for x, y, text in items:
        lines.append(f"1 0 0 1 {x:.1f} {y:.1f} Tm ({_pdf_escape(text)}) Tj")
    lines.append("ET")
    return "\n".join(lines)


def _build_pdf_bytes(
    page_streams: list[str],
    *,
    media_width: int = 1100,
    media_height: int = 792,
) -> bytes:
    """Create a valid minimal PDF 1.4 binary with Helvetica Type1 font readable by pypdf."""
    kids: list[str] = []
    page_objs: list[tuple[int, bytes]] = []
    next_id = 4
    for stream in page_streams:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        kids.append(f"{page_id} 0 R")
        stream_bytes = stream.encode("latin-1")
        page_objs.append(
            (
                content_id,
                f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
                + stream_bytes
                + b"\nendstream",
            )
        )
        page_objs.append(
            (
                page_id,
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {media_width} {media_height}] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
                ).encode("latin-1"),
            )
        )
    objs: list[tuple[int, bytes]] = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("latin-1")),
        (3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"),
        *page_objs,
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for oid, body in objs:
        offsets[oid] = len(buf)
        buf.extend(f"{oid} 0 obj\n".encode("latin-1"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for oid in range(1, len(objs) + 1):
        buf.extend(f"{offsets[oid]:010d} 00000 n \n".encode("latin-1"))
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(buf)


def _build_unicode_pdf_bytes(
    page_items: list[list[tuple[float, float, str]]],
    *,
    media_width: int = 1100,
    media_height: int = 792,
    font_size: int = 8,
) -> bytes:
    """Create a valid PDF 1.4 binary with a /ToUnicode CMap so CJK + Latin text extracts cleanly."""
    chars: dict[str, int] = {}
    for items in page_items:
        for _x, _y, text in items:
            for ch in text:
                if ch not in chars:
                    chars[ch] = len(chars) + 1
    cmap_entries = [
        f"<{code:04X}> <{ord(ch):04X}>"
        for ch, code in chars.items()
    ]
    # Split into chunks of <= 100 entries per PDF CMap spec
    bfchar_blocks: list[str] = []
    for i in range(0, len(cmap_entries), 100):
        chunk = cmap_entries[i : i + 100]
        bfchar_blocks.append(f"{len(chunk)} beginbfchar\n" + "\n".join(chunk) + "\nendbfchar")
    cmap_stream = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n<0001> <FFFF>\nendcodespacerange\n"
        + "\n".join(bfchar_blocks)
        + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend"
    ).encode("ascii")

    kids: list[str] = []
    page_objs: list[tuple[int, bytes]] = []
    next_id = 6
    for items in page_items:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        kids.append(f"{page_id} 0 R")
        lines = ["BT", f"/F1 {font_size} Tf"]
        for x, y, text in items:
            hex_str = "".join(f"{chars[ch]:04X}" for ch in text)
            lines.append(f"1 0 0 1 {x:.1f} {y:.1f} Tm <{hex_str}> Tj")
        lines.append("ET")
        stream_bytes = "\n".join(lines).encode("ascii")
        page_objs.append(
            (
                content_id,
                f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
                + stream_bytes
                + b"\nendstream",
            )
        )
        page_objs.append(
            (
                page_id,
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {media_width} {media_height}] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
                ).encode("ascii"),
            )
        )

    objs: list[tuple[int, bytes]] = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("ascii")),
        (
            3,
            b"<< /Type /Font /Subtype /Type0 /BaseFont /SimSun /Encoding /Identity-H "
            b"/DescendantFonts [4 0 R] /ToUnicode 5 0 R >>",
        ),
        (
            4,
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /SimSun "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /DW 500 >>",
        ),
        (
            5,
            f"<< /Length {len(cmap_stream)} >>\nstream\n".encode("ascii") + cmap_stream + b"\nendstream",
        ),
        *page_objs,
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for oid, body in objs:
        offsets[oid] = len(buf)
        buf.extend(f"{oid} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for oid in range(1, len(objs) + 1):
        buf.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


def _longi_5bin_pan_items() -> list[tuple[float, float, str]]:
    """5-power-bin LONGi-style PAN datasheet with interleaved STC/NOCT columns & Bifaciality before table."""
    items: list[tuple[float, float, str]] = [
        (30, 760, "LONGi Hi-MO 6 Dual-Glass Bifacial Solar Module"),
        (30, 742, "Cell Technology: N-type TOPCon 144 half-cut cells (72 in series, 2 in parallel, 3 bypass diodes)"),
        (30, 724, "Bifaciality: 0.70"),
        (30, 708, "Dimensions: 2278 x 1134 x 30 mm"),
        (30, 692, "Weight: 31.8 kg"),
        (30, 676, "Max. System Voltage: 1500 V"),
        (30, 656, "Electrical Characteristics (STC / NOCT)"),
    ]
    # Emit table in column-major order (like Adobe InDesign) to verify layout-mode row reconstruction!
    models = [
        "LR5-72HBD-570M",
        "LR5-72HBD-575M",
        "LR5-72HBD-580M",
        "LR5-72HBD-585M",
        "LR5-72HBD-590M",
    ]
    rows_labels = [
        (636, "Model"),
        (618, "Testing Condition"),
        (600, "Maximum Power - Pmax (W)"),
        (582, "Open-Circuit Voltage - Voc (V)"),
        (564, "Short-Circuit Current - Isc (A)"),
        (546, "Maximum Power Voltage - Vmp (V)"),
        (528, "Maximum Power Current - Imp (A)"),
    ]
    for y, label in rows_labels:
        items.append((30, y, label))

    stc_data = [
        ("570 W", "50.85 V", "14.12 A", "42.20 V", "13.51 A"),
        ("575 W", "51.00 V", "14.20 A", "42.38 V", "13.57 A"),
        ("580 W", "51.15 V", "14.28 A", "42.55 V", "13.64 A"),
        ("585 W", "51.30 V", "14.36 A", "42.72 V", "13.70 A"),
        ("590 W", "51.45 V", "14.44 A", "42.88 V", "13.76 A"),
    ]
    noct_data = [
        ("426 W", "47.72 V", "11.40 A", "39.10 V", "10.90 A"),
        ("430 W", "47.87 V", "11.46 A", "39.26 V", "10.95 A"),
        ("434 W", "48.02 V", "11.53 A", "39.42 V", "11.01 A"),
        ("438 W", "48.17 V", "11.59 A", "39.58 V", "11.07 A"),
        ("442 W", "48.32 V", "11.66 A", "39.74 V", "11.12 A"),
    ]
    base_x = 240
    col_step = 165
    for idx, model in enumerate(models):
        x_stc = base_x + idx * col_step
        x_noct = x_stc + 80
        items.append((x_stc, 636, model))
        items.append((x_stc, 618, "STC"))
        items.append((x_noct, 618, "NOCT"))
        for row_idx, y in enumerate((600, 582, 564, 546, 528)):
            items.append((x_stc, y, stc_data[idx][row_idx]))
            items.append((x_noct, y, noct_data[idx][row_idx]))

    items.extend([
        (30, 496, "Power Output Tolerance: 0~+5W"),
        (30, 480, "Temperature Coefficient of Pmax: -0.29 %/C"),
        (30, 464, "Temperature Coefficient of Voc: -0.25 %/C"),
        (30, 448, "Temperature Coefficient of Isc: +0.045 %/C"),
        (30, 424, "Certifications: IEC61215, IEC61730, ISO9001"),
    ])
    return items


def _huawei_3model_ond_items() -> list[tuple[float, float, str]]:
    """3-model Huawei/Sungrow-style OND PDF with @ 40 C, 20 (2 per MPPT), Isc/MPPT, Rated DC Voltage."""
    col_x = (290, 500, 710)
    rows: list[tuple[float, str, tuple[str, ...]]] = [
        (680, "Model", ("SUN2000-100KTL-M2", "SUN2000-115KTL-M2", "SUN2000-125KTL-M2")),
        (660, "Rated AC Active Power", ("100 kW @ 40°C", "115 kW @ 40°C", "125 kW @ 40°C")),
        (640, "Max. AC Active Power", ("110 kW at 40 °C", "126.5 kW at 40 °C", "137.5 kW at 40 °C")),
        (620, "Max. AC Apparent Power", ("110 kVA @ 40°C", "126.5 kVA @ 40°C", "137.5 kVA @ 40°C")),
        (600, "Max. Input Voltage", ("1100 V", "1100 V", "1100 V")),
        (580, "Rated DC Input Voltage", ("600 V", "600 V", "620 V")),
        (560, "MPPT Operating Voltage Range", ("200 V ~ 1000 V", "200 V ~ 1000 V", "200 V ~ 1000 V")),
        (540, "Rated Output Voltage", ("400 V 3-phase", "400 V 3-phase", "400 V 3-phase")),
        (520, "Max. Efficiency", ("98.8%", "98.8%", "98.9%")),
        (500, "European Weighted Efficiency", ("98.6%", "98.6%", "98.7%")),
        (480, "Number of MPPTs", ("10", "10", "12")),
        (460, "DC Inputs", ("20 (2 per MPPT)", "20 (2 per MPPT)", "24 (2 per MPPT)")),
        (440, "Max. Input Current per MPPT", ("30 A", "30 A", "30 A")),
        (420, "Max. Short-Circuit Current per MPPT", ("40 A", "40 A", "45 A")),
    ]
    items: list[tuple[float, float, str]] = [
        (30, 740, "Huawei Smart String Inverter Technical Datasheet"),
        (30, 718, "Designed for commercial and industrial rooftop applications with high reliability."),
    ]
    for y, label, vals in rows:
        items.append((30, y, label))
        for x, val in zip(col_x, vals):
            items.append((x, y, val))
    items.append((30, 388, "Compliance: IEC62109-1, IEC62109-2, EN50549-1"))
    return items


class V093PdfMulticolumnDatasheetTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        ctx = ensure_pypdf_or_stub()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def _preview(self, comp_type: str, parsed: dict, *, strict_lexer: bool = False) -> dict:
        ws = self.tmp / f"ws_{comp_type}_{parsed['model'].replace(' ', '_')}"
        for sub in ("ComposPV/PVmodules", "ComposPV/Inverters", "Results"):
            (ws / sub).mkdir(parents=True, exist_ok=True)
        return build_sourced_component(
            ComponentStore(ws),
            component_type=comp_type,
            new_name=f"v093.{comp_type}",
            manufacturer=parsed["manufacturer"],
            model=parsed["model"],
            sources=parsed["sources"],
            declarations=parsed["declarations"],
            dry_run=True,
            strict_lexer=strict_lexer,
        )

    def test_pan_row_units_bind_only_the_selected_pdf_column(self) -> None:
        text = """Monocrystalline silicon modules at STC
Parameter | Unit | Model A | Model B
Pmax | W | 480 | 500
Vmp | V | 40 | 40
Imp | A | 12 | 12.5
Voc | V | 47 | 48
Isc | A | 13 | 14
Length | mm | 2100 | 2140
Width | mm | 1100 | 1130"""
        for header, table in (("Parameter", text), ("Model", text.replace("Parameter | Unit", "Model")
                               .replace(" | W |", " [W] |").replace(" | A |", " [A] |")
                               .replace(" | V |", " [V] |").replace(" | mm |", " [mm] |"))):
            with self.subTest(header=header):
                if header == "Model":
                    table = table.replace("Model A", "PV-480").replace("Model B", "PV-500")
                model = "Model B" if header == "Parameter" else "PV-500"
                meta = dict(source_kind="pdf", filename="Series.pdf", sha256="a" * 64,
                            pages=2, page_char_counts=[5, len(table)])
                with patch("pvsyst_auto.components.datasheet_extract.read_datasheet_source",
                           return_value=("Cover\n\n" + table, meta)):
                    draft = extract_datasheet_draft(component_type="PAN", manufacturer="Example", model=model)
                self.assertEqual(draft["status"], "ready", draft)
                self.assertEqual(draft["selected_model_column"], 1)
                cited = {item["field"]: item for item in draft["declarations"]}
                self.assertEqual(cited["Width"]["value"], 1130)
                self.assertEqual(cited["PNom"]["excerpt"], table.splitlines()[2])
                self.assertEqual(cited["PNom"]["page"], 2)
                self.assertFalse(self._preview("PAN", draft, strict_lexer=True)["issues"])
                for page in (1, None):
                    cited["PNom"]["page"] = page
                    self.assertTrue(self._preview("PAN", draft)["issues"])
                cited["PNom"]["page"] = 2
                cited["PNom"].update(value=480, source_value_text="480")
                self.assertTrue(self._preview("PAN", draft)["issues"])
        for model in (None, "Model", "Model C"):
            self.assertFalse(extract_pan(text, model)[0])
        self.assertNotIn("Vmp", extract_pan(text.replace("Vmp | V", "Vmp | kV"), "Model B")[0])

    def test_pan_named_legend_keeps_model_scoped_rows_and_real_units(self) -> None:
        table = """Monocrystalline silicon STC
Model | AX-480 | AX-500
Pmax | 480 | 500
Vmp | 40 | 40
Imp | 12 | 12.5
Voc | 47 | 48
Isc | 13 | 14
Isc coefficient | 0.041 | 0.043
Voc coefficient | -0.25 | -0.247
Pmax coefficient | -0.33 | -0.318
Length | 2100 | 2140
Width | 1100 | 1130
Cells in series | 64 | 66
Units: Pmax in W; Vmp, Voc and system voltage in V; Imp, Isc and series fuse in A; dimensions in mm.
All temperature coefficients in %/C."""
        fields, meta = extract_pan(table, 'AX-500')
        self.assertEqual(meta['selected_model_column'], 1)
        self.assertEqual(meta['cell_material'], 'mono')
        self.assertNotIn('cell_technology', meta)
        for key, expected in {'PNom': 500, 'Width': 1130, 'Height': 2140, 'MuISC': 0.043,
                              'muVocSpec': -0.247, 'muPmpReq': -0.318}.items():
            self.assertEqual(fields[key][0], expected)
            self.assertEqual(meta['context_unit_fields'][key], 'legend')
            self.assertIn(fields[key][2], table)
            self.assertEqual(fields[key][2].splitlines()[0], table.splitlines()[meta['field_lines'][key] - 1])
        self.assertEqual(fields['NCelS'][:2], (66, 'count'))
        self.assertEqual(fields['PNom'][2], '\n'.join(table.splitlines()[2:14]))
        self.assertTrue(fields['muVocSpec'][2].endswith('coefficients in %/C.'))
        for invalid in (table + '\nUnits: Pmax in kW.', table.replace('Pmax in W', 'Pmax in W; Pmax in kW'),
                        table.replace('AX-480', 'AX-500'), table.replace('Pmax in W', 'system power in W'),
                        table.replace('Pmax |', 'Pmax system |'), table.split('Units:')[0]):
            with self.subTest(last=invalid.splitlines()[-1]):
                draft = extract_datasheet_draft(component_type='PAN', datasheet_text=invalid, model='AX-500', manufacturer='Sun')
                self.assertNotIn('PNom', {item['field'] for item in draft['declarations']})

    def test_ond_compound_ratings_keep_literal_clauses(self) -> None:
        text = """Model: Arcus-125K
Nominal AC power: 125 kW per inverter. Maximum active power: 125 kW continuous at unity PF. No overload.
Transformerless three phase output, 400 V line-line, 60 Hz. MPPT voltage range: 300 to 960 V. Nominal DC: 680 V. Startup: 310 V. Absolute maximum DC voltage: 1100 V.
Efficiency test voltages 450, 680, 850 V. Peak efficiency 98.6%; European efficiency 97.8%; night draw 2 W."""
        draft = extract_datasheet_draft(component_type="OND", datasheet_text=text, model="Arcus-125K")
        self.assertEqual(draft["status"], "ready", draft)
        cited = {item["field"]: item for item in draft["declarations"]}
        for field, value in dict(PNomConv=125, VMppMin=300, VMPPMax=960, VAbsMax=1100, VOutConv=400, EfficMax=98.6).items():
            self.assertEqual(cited[field]["value"], value)
            self.assertIn(cited[field]["excerpt"], text)
        self.assertEqual(cited["VMppMin"]["excerpt"], "MPPT voltage range: 300 to 960 V")
        self.assertFalse(self._preview("OND", draft)["issues"])
        for invalid in (text.replace("400 V", "400 kV"), text + " Grid voltage: 480 V.",
                        "Grid voltage: 400 V; alternatively 480 V"):
            self.assertNotIn("VOutConv", extract_ond(invalid)[0])
        self.assertEqual(extract_ond("Grid voltage: 400 V; night draw 2 W")[0]["VOutConv"][0], 400)

    def test_5bin_longi_pan_pdf_interleaved_stc_noct_and_model_disambiguation(self) -> None:
        pdf_path = self.tmp / "longi_5bin_stc_noct.pdf"
        pdf_path.write_bytes(_build_pdf_bytes([_positioned_stream(_longi_5bin_pan_items())]))

        raw_text, pdf_meta = extract_pdf_layout_text(pdf_path)
        self.assertEqual(pdf_meta["extraction_mode"], "layout")
        self.assertEqual(pdf_meta["pages"], 1)
        self.assertEqual(pdf_meta["pages_parsed"], 1)
        self.assertEqual(len(pdf_meta["page_alnum_counts"]), 1)
        self.assertGreater(pdf_meta["page_alnum_counts"][0], 200)
        self.assertIn("Testing Condition | STC | NOCT | STC | NOCT", raw_text)

        # Missing or wrong/partial model must remain strictly ambiguous_model (never guess column 0)
        for bad_model in (None, "LR5-72HBD-999M", "LR5-72HBD-58"):
            with self.subTest(bad_model=bad_model):
                amb = extract_datasheet_draft(
                    component_type="PAN", datasheet_path=pdf_path, model=bad_model,
                )
                self.assertEqual(amb["status"], "ambiguous_model", amb)
                self.assertTrue(amb["ambiguities"])
                self.assertNotIn("PNom", amb["extracted_fields"])
                self.assertEqual(len(amb["metadata"]["detected_models"]), 5)

        # Exact model selects ONLY its STC column, never NOCT, and binds cleanly
        expected_by_model = {
            "LR5-72HBD-570M": (0, 570.0, 50.85, 14.12, 42.20, 13.51),
            "LR5-72HBD-580M": (2, 580.0, 51.15, 14.28, 42.55, 13.64),
            "LR5-72HBD-590M": (4, 590.0, 51.45, 14.44, 42.88, 13.76),
        }
        for model, (col_idx, pnom, voc, isc, vmp, imp) in expected_by_model.items():
            with self.subTest(model=model):
                parsed = extract_datasheet_draft(
                    component_type="PAN", datasheet_path=pdf_path, model=model,
                )
                self.assertEqual(parsed["status"], "ready", parsed)
                self.assertEqual(parsed["source"]["extraction_mode"], "layout")
                self.assertEqual(parsed["selected_model_column"], col_idx)
                self.assertEqual(
                    parsed["metadata"]["table_column_preview"],
                    {"selected_model": model, "column_index": col_idx, "heading_unit_fields": []},
                )
                ef = parsed["extracted_fields"]
                self.assertEqual(
                    (ef["PNom"]["value"], ef["Voc"]["value"], ef["ISC"]["value"], ef["Vmp"]["value"], ef["Imp"]["value"]),
                    (pnom, voc, isc, vmp, imp),
                )
                self.assertAlmostEqual(ef["BifacialityFactor"]["value"], 0.70)
                self.assertEqual(ef["VMaxIEC"]["value"], 1500.0)
                self.assertEqual((ef["Height"]["value"], ef["Width"]["value"], ef["Depth"]["value"]), (2278.0, 1134.0, 30.0))
                self.assertAlmostEqual(ef["Weight"]["value"], 31.8)
                built = self._preview("PAN", parsed, strict_lexer=False)
                self.assertEqual(built["issues"], [], built)
                self.assertEqual(built["stage"], "preview")

    def test_3model_huawei_ond_pdf_with_temp_ratings_paren_inputs_isc_and_nom_dc_v(self) -> None:
        pdf_path = self.tmp / "huawei_3model_ond.pdf"
        pdf_path.write_bytes(_build_pdf_bytes([_positioned_stream(_huawei_3model_ond_items())]))

        # Unselected model must NOT leak column-0 power or differing Isc/inputs
        unselected = extract_datasheet_draft(component_type="OND", datasheet_path=pdf_path)
        self.assertEqual(
            unselected["metadata"]["detected_models"],
            ["SUN2000-100KTL-M2", "SUN2000-115KTL-M2", "SUN2000-125KTL-M2"],
        )
        for amb_field in ("PNomConv", "PMaxOUT", "NbMPPT", "NbInputs"):
            self.assertNotIn(amb_field, unselected["extracted_fields"])
            self.assertIn(amb_field, unselected["metadata"]["ambiguous_fields"])
        self.assertNotIn("max_isc_per_mppt_a", unselected["metadata"])

        # Model-specific extraction & strict-lexer provenance verification
        cases = [
            ("SUN2000-100KTL-M2", 100.0, 110.0, 600.0, 10.0, 20.0, 2, 40.0, 98.8, 98.6),
            ("SUN2000-125KTL-M2", 125.0, 137.5, 620.0, 12.0, 24.0, 2, 45.0, 98.9, 98.7),
        ]
        for model, pnom, pmax, nom_v, mppts, inputs, in_per, isc_per, eff_max, eff_euro in cases:
            with self.subTest(model=model):
                parsed = extract_datasheet_draft(
                    component_type="OND", datasheet_path=pdf_path, model=model,
                )
                self.assertEqual(parsed["status"], "ready", parsed)
                self.assertEqual(parsed["source"]["extraction_mode"], "layout")
                ef = parsed["extracted_fields"]
                self.assertEqual(ef["PNomConv"]["value"], pnom)
                self.assertEqual(ef["PMaxOUT"]["value"], pmax)
                self.assertEqual(ef["VAbsMax"]["value"], 1100.0)
                self.assertEqual(ef["VMppMin"]["value"], 200.0)
                self.assertEqual(ef["VMPPMax"]["value"], 1000.0)
                self.assertEqual(ef["VOutConv"]["value"], 400.0)
                self.assertEqual(ef["NbMPPT"]["value"], mppts)
                self.assertEqual(ef["NbInputs"]["value"], inputs)
                self.assertEqual(ef["EfficMax"]["value"], eff_max)
                self.assertEqual(ef["EfficEuro"]["value"], eff_euro)
                self.assertEqual(ef["phases"]["value"], 3.0)

                meta = parsed["metadata"]
                self.assertEqual(meta["nominal_dc_voltage_v"], nom_v)
                self.assertEqual(meta["inputs_per_mppt"], in_per)
                self.assertEqual(meta["max_isc_per_mppt_a"], isc_per)
                self.assertEqual(meta["max_input_current_per_mppt_a"], 30.0)
                self.assertEqual(meta["max_apparent_power"]["value"], pmax)

                built = self._preview("OND", parsed, strict_lexer=True)
                self.assertEqual(built["issues"], [], built)
                self.assertEqual(built["stage"], "preview")
                self.assertEqual(built["source_evidence"]["classification"], "exact_model_reconstruction")

    def test_scanned_empty_pdf_returns_needs_ocr_or_vision(self) -> None:
        empty_pdf = self.tmp / "scanned_empty.pdf"
        empty_pdf.write_bytes(_build_pdf_bytes([""]))
        res = extract_datasheet_draft(component_type="PAN", datasheet_path=empty_pdf)
        self.assertEqual(res["status"], "needs_ocr_or_vision")
        self.assertEqual(res["source"]["source_kind"], "pdf")
        self.assertEqual(res["source"]["page_alnum_counts"], [0])
        self.assertIn("llm_vision_handoff", res)
        self.assertEqual(res["missing_required_fields"], ["PNom", "Vmp", "Imp", "Voc", "ISC"])

        sparse_pdf = self.tmp / "scanned_sparse.pdf"
        sparse_pdf.write_bytes(_build_pdf_bytes([_positioned_stream([(40, 750, "Datasheet Page 1")])]))
        res2 = extract_datasheet_draft(component_type="OND", datasheet_path=sparse_pdf)
        self.assertEqual(res2["status"], "needs_ocr_or_vision")
        self.assertLess(sum(res2["source"]["page_alnum_counts"]), 60)

    def test_multipage_pdf_over_24k_prioritizes_electrical_page_over_marketing_page(self) -> None:
        # Page 1: > 25,000 chars of marketing prose; Page 2: real 5-bin electrical table
        marketing_lines: list[tuple[float, float, str]] = [(30, 770, "LONGi Hi-MO 6 Brochure")]
        filler = "Reliable high efficiency solar energy generation for global commercial projects. " * 3
        y = 750.0
        for i in range(110):
            marketing_lines.append((30, y, f"Section {i:03d}: {filler}"))
            y -= 6.5
        pdf_path = self.tmp / "multipage_marketing_then_specs.pdf"
        pdf_path.write_bytes(
            _build_pdf_bytes([
                _positioned_stream(marketing_lines, font_size=6),
                _positioned_stream(_longi_5bin_pan_items()),
            ])
        )
        full_text, pdf_meta = extract_pdf_layout_text(pdf_path)
        self.assertGreater(len(full_text), 24000)
        self.assertEqual(pdf_meta["pages"], 2)

        parsed = extract_datasheet_draft(
            component_type="PAN", datasheet_path=pdf_path, model="LR5-72HBD-580M",
        )
        self.assertEqual(parsed["status"], "ready", parsed)
        self.assertLessEqual(len(parsed["sources"]["datasheet_extract"]["text"]), 24000)
        self.assertEqual(parsed["extracted_fields"]["PNom"]["value"], 580.0)
        self.assertEqual(parsed["extracted_fields"]["ISC"]["value"], 14.28)
        self.assertEqual(parsed["missing_required_fields"], [])

    def test_chinese_bilingual_pan_and_ond_pdf_and_text(self) -> None:
        # 1) Chinese bilingual PAN in a real Unicode PDF with interleaved STC/NMOT columns
        pan_items: list[tuple[float, float, str]] = [
            (30, 760, "LONGi 双面双玻单晶组件"),
            (30, 740, "双面率: 70 %"),
            (30, 720, "最大系统电压: 1500 V"),
            (30, 700, "尺寸: 2278 x 1134 x 30 mm"),
            (30, 680, "重量: 31.8 kg"),
            (30, 650, "组件型号"), (260, 650, "LR5-72HBD-575M"), (520, 650, "LR5-72HBD-580M"),
            (30, 630, "测试条件"), (260, 630, "STC"), (380, 630, "NMOT"), (520, 630, "STC"), (640, 630, "NMOT"),
            (30, 610, "最大功率 (Pmax)"), (260, 610, "575 W"), (380, 610, "430 W"), (520, 610, "580 W"), (640, 610, "434 W"),
            (30, 590, "最大功率点电压 (Vmp)"), (260, 590, "42.38 V"), (380, 590, "39.26 V"), (520, 590, "42.55 V"), (640, 590, "39.42 V"),
            (30, 570, "最大功率点电流 (Imp)"), (260, 570, "13.57 A"), (380, 570, "10.95 A"), (520, 570, "13.64 A"), (640, 570, "11.01 A"),
            (30, 550, "开路电压 (Voc)"), (260, 550, "51.00 V"), (380, 550, "47.87 V"), (520, 550, "51.15 V"), (640, 550, "48.02 V"),
            (30, 530, "短路电流 (Isc)"), (260, 530, "14.20 A"), (380, 530, "11.46 A"), (520, 530, "14.28 A"), (640, 530, "11.53 A"),
            (30, 495, "双面增益 10%"),
            (30, 475, "最大功率 (Pmax)"), (260, 475, "632 W"), (520, 475, "638 W"),
        ]
        cn_pan_pdf = self.tmp / "chinese_pan.pdf"
        cn_pan_pdf.write_bytes(_build_unicode_pdf_bytes([pan_items]))
        parsed_pan = extract_datasheet_draft(
            component_type="PAN", datasheet_path=cn_pan_pdf, model="LR5-72HBD-580M",
        )
        self.assertEqual(parsed_pan["status"], "ready", parsed_pan)
        ef = parsed_pan["extracted_fields"]
        self.assertEqual(
            (ef["PNom"]["value"], ef["Vmp"]["value"], ef["Imp"]["value"], ef["Voc"]["value"], ef["ISC"]["value"]),
            (580.0, 42.55, 13.64, 51.15, 14.28),
        )
        self.assertEqual(ef["BifacialityFactor"]["value"], 70.0)

        # Also verify 最佳工作电压 / 最佳工作电流 aliases
        alt_cn_pan = (
            "LONGi\n组件型号 | LR5-580M\n最大功率 | 580 W\n最佳工作电压 | 42.55 V\n"
            "最佳工作电流 | 13.64 A\n开路电压 | 51.15 V\n短路电流 | 14.28 A\n"
        )
        alt_res = extract_datasheet_draft(component_type="PAN", datasheet_text=alt_cn_pan, model="LR5-580M")
        self.assertEqual(alt_res["status"], "ready", alt_res)
        self.assertEqual(alt_res["extracted_fields"]["Vmp"]["value"], 42.55)
        self.assertEqual(alt_res["extracted_fields"]["Imp"]["value"], 13.64)

        # 2) Chinese bilingual multi-column OND datasheet
        cn_ond_text = """Sungrow 阳光电源 组串式逆变器
产品型号 | SG100CX | SG110CX
额定交流输出功率 / Rated AC Output Power | 100 kW @ 40°C | 110 kW @ 40°C
最大交流输出功率 | 110 kW (40℃) | 121 kW (40℃)
最大直流输入电压 | 1100 V | 1100 V
标称直流输入电压 | 600 V | 600 V
MPPT工作电压范围 | 200 V ~ 1000 V | 200 V ~ 1000 V
额定交流电网电压 | 400 V 3-phase | 400 V 3-phase
最高效率 | 98.7% | 98.7%
欧洲加权效率 | 98.5% | 98.5%
MPPT路数 | 9 | 9
直流输入路数 | 18 (每路MPPT 2路) | 18 (每路MPPT 2路)
每路MPPT最大输入电流 | 26 A | 26 A
每路MPPT最大短路电流 | 40 A | 40 A
"""
        parsed_ond = extract_datasheet_draft(
            component_type="OND", datasheet_text=cn_ond_text, model="SG110CX",
        )
        self.assertEqual(parsed_ond["status"], "ready", parsed_ond)
        ef_o = parsed_ond["extracted_fields"]
        self.assertEqual(ef_o["PNomConv"]["value"], 110.0)
        self.assertEqual(ef_o["PMaxOUT"]["value"], 121.0)
        self.assertEqual(ef_o["NbMPPT"]["value"], 9.0)
        self.assertEqual(ef_o["NbInputs"]["value"], 18.0)
        self.assertEqual(parsed_ond["metadata"]["nominal_dc_voltage_v"], 600.0)
        self.assertEqual(parsed_ond["metadata"]["inputs_per_mppt"], 2)
        self.assertEqual(parsed_ond["metadata"]["max_isc_per_mppt_a"], 40.0)
        self.assertEqual(parsed_ond["metadata"]["max_input_current_per_mppt_a"], 26.0)

        # Dedicated Chinese per-MPPT string count & rated input voltage labels
        f_cn, m_cn = extract_ond("额定输入电压: 620 V\n最大输入组串数/MPPT: 3\n每路MPPT最大短路电流: 45 A\n")
        self.assertNotIn("VOutConv", f_cn)
        self.assertNotIn("NbInputs", f_cn)
        self.assertEqual(m_cn["nominal_dc_voltage_v"], 620.0)
        self.assertEqual(m_cn["inputs_per_mppt"], 3)
        self.assertEqual(m_cn["max_isc_per_mppt_a"], 45.0)

    def test_pan_heading_unit_preview_stride3_and_other_guards(self) -> None:
        # 3-subcolumn interleaved STC / NMOT / BNPI with heading-only units for Vmp/Imp
        text = """JinkoSolar Bifacial Solar Module
Bifaciality Factor: 80%
Model | JKM575N-72HL4 | JKM580N-72HL4
Testing Condition | STC | NMOT | BNPI | STC | NMOT | BNPI
Maximum Power - Pmax (W) | 575 W | 432 W | 635 W | 580 W | 436 W | 640 W
Voltage at Maximum Power - Vmp (V) | 43.73 | 40.80 | 43.80 | 43.91 | 40.96 | 43.98
Current at Maximum Power - Imp (A) | 13.15 | 10.59 | 14.50 | 13.21 | 10.64 | 14.55
Open-Circuit Voltage - Voc (V) | 52.50 V | 49.87 V | 52.60 V | 52.70 V | 50.06 V | 52.80 V
Short-Circuit Current - Isc (A) | 13.89 A | 11.21 A | 15.30 A | 13.95 A | 11.26 A | 15.36 A
"""
        parsed = extract_datasheet_draft(component_type="PAN", datasheet_text=text, model="JKM580N-72HL4")
        self.assertEqual(parsed["status"], "incomplete_citations", parsed)
        self.assertEqual(set(parsed["missing_bindable_fields"]), {"Vmp", "Imp"})
        self.assertEqual(parsed["extracted_fields"]["PNom"]["value"], 580.0)
        self.assertEqual(parsed["extracted_fields"]["Vmp"]["value"], 43.91)
        self.assertEqual(parsed["extracted_fields"]["Imp"]["value"], 13.21)
        self.assertEqual(
            parsed["metadata"]["table_column_preview"],
            {"selected_model": "JKM580N-72HL4", "column_index": 1, "heading_unit_fields": ["Imp", "Vmp"]},
        )

        # Reversed NOCT / STC sub-header (stc_offset = 1)
        rev = (
            "Model | M-570 | M-580\n"
            "NOCT  STC  NOCT  STC\n"
            "Pmax | 426 W | 570 W | 434 W | 580 W\n"
        )
        f_rev, _ = extract_pan(rev, "M-580")
        self.assertEqual(f_rev["PNom"][0], 580.0)

        # BNPI / BSTC standalone sections still disable STC extraction until next STC
        bnpi = (
            "Model | M-580\nPmax | 580 W\nBNPI\nPmax | 640 W\nBSTC\nPmax | 650 W\n"
        )
        f_bnpi, _ = extract_pan(bnpi, "M-580")
        self.assertEqual(f_bnpi["PNom"][0], 580.0)

    def test_explicit_non_stc_section_is_ignored_until_stc_resumes(self) -> None:
        text = "Electrical characteristics — Non-STC (800 W/m²)\nPmax | 432 W\n"
        fields, _ = extract_pan(text)
        self.assertNotIn("PNom", fields)
        fields, metadata = extract_pan(text + "STC\nPmax | 580 W\n")
        self.assertEqual(fields["PNom"][0], 580.0)
        self.assertFalse(metadata["ambiguities"])

    def test_single_module_without_model_header_uses_only_stc(self) -> None:
        text = (
            "Testing Condition | NOCT | STC\nPmax | 426 W | 570 W\n"
            "Vmp | 41 V | 43 V\nImp | 10.39 A | 13.26 A\n"
            "Voc | 47 V | 52 V\nIsc | 11 A | 14 A\n"
        )
        draft = extract_datasheet_draft(component_type="PAN", datasheet_text=text)
        self.assertEqual(draft["status"], "ready", draft)
        fields = draft["extracted_fields"]
        self.assertEqual([fields[k]["value"] for k in ("PNom", "Vmp", "Imp", "Voc", "ISC")],
                         [570, 43, 13.26, 52, 14])

    def test_ond_ambiguous_multi_temp_rejected_and_dedicated_per_mppt_labels(self) -> None:
        # Multi-temperature derating pair in one cell must NOT silently pick 100 kW
        f_amb, m_amb = extract_ond("Rated AC Active Power: 100 kW @ 40°C / 90 kW @ 50°C\n")
        self.assertNotIn("PNomConv", f_amb)
        self.assertIn("PNomConv", m_amb["ambiguous_fields"])

        # Dedicated Inputs per MPPT & Max. Strings per MPPT
        for line in ("Inputs per MPPT: 2", "Max. Strings per MPPT: 2", "DC Inputs per MPPT: 2"):
            f_in, m_in = extract_ond(line)
            self.assertNotIn("NbInputs", f_in)
            self.assertEqual(m_in["inputs_per_mppt"], 2, line)

    def test_pdf_helper_fallbacks_compaction_and_missing_pypdf_error(self) -> None:
        # Layout line compaction preserves single-column prose and compacts tabular rows
        self.assertEqual(
            _compact_layout_line("   This module delivers high   reliability for rooftop projects.   "),
            "This module delivers high reliability for rooftop projects.",
        )
        self.assertEqual(
            _compact_layout_line("   Model          LR5-570M     LR5-575M     LR5-580M   "),
            "Model | LR5-570M | LR5-575M | LR5-580M",
        )

        # Fallback to plain extract_text() on TypeError
        dummy_pdf = self.tmp / "dummy.pdf"
        dummy_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
        page_type_err = MagicMock()
        page_type_err.extract_text.side_effect = lambda **kw: (_ for _ in ()).throw(TypeError("no mode")) if kw else "Plain fallback text 100 kW"
        reader_mock = MagicMock(pages=[page_type_err])
        with patch.dict(sys.modules, {"pypdf": types.SimpleNamespace(PdfReader=lambda *a, **kw: reader_mock)}):
            txt, meta = extract_pdf_layout_text(dummy_pdf)
        self.assertEqual(meta["extraction_mode"], "default")
        self.assertIn("Plain fallback text 100 kW", txt)

        # Fallback to plain extract_text() when layout returns fewer alphanumeric chars
        page_sparse_layout = MagicMock()
        page_sparse_layout.extract_text.side_effect = lambda **kw: "short" if kw.get("extraction_mode") == "layout" else "Complete plain text with 580 W and 42.5 V"
        with patch.dict(sys.modules, {"pypdf": types.SimpleNamespace(PdfReader=lambda *a, **kw: MagicMock(pages=[page_sparse_layout]))}):
            txt2, meta2 = extract_pdf_layout_text(dummy_pdf)
        self.assertEqual(meta2["extraction_mode"], "default")
        self.assertIn("580 W", txt2)

        # Missing pypdf raises exact documented RuntimeError
        with patch.dict(sys.modules, {"pypdf": None}):
            with self.assertRaises(RuntimeError) as ctx:
                extract_pdf_layout_text(dummy_pdf)
        self.assertEqual(
            str(ctx.exception),
            'PDF datasheet extraction requires the optional \'pdf\' extra: '
            'pip install "pvsyst-cli-mcp[pdf]" (or pass extracted text via datasheet_text)',
        )


if __name__ == "__main__":
    unittest.main()

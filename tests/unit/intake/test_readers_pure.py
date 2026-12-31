"""In-memory format tests for the six deterministic intake readers."""

import ast
from datetime import datetime, timedelta, timezone
from decimal import Inexact, localcontext
from hashlib import sha256
from importlib.util import resolve_name
from io import BytesIO
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, call
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile
import zlib

# Direct isolated unittest discovery otherwise finds a system wheel before this checkout.
if not __package__ and sys.flags.isolated and os.environ.get('PVSYST_TEST_INSTALLED') != '1':
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))

from pvsyst_auto import domain
from pvsyst_auto.intake import bundle, layout, pdf, registers, tables, tokens, weather


def _decode(name, data):
    return bundle.extract_documents('P', (bundle.Document(name, 'source', 'A', data),))[0]


class DependencyTests(unittest.TestCase):
    def test_only_stdlib_domain_codecs_and_downstream_readers(self):
        layers = {'tokens': set(), 'layout': set(), 'weather': set(), 'tables': {'tokens'},
                  'pdf': {'tokens', 'tables'}, 'registers': {'tokens', 'tables'}}
        for module in (tokens, tables, pdf, layout, weather, registers):
            name = module.__name__.split('.')[-1]
            allowed = {f'pvsyst_auto.intake.{other}' for other in layers[name]}
            allowed.update({'pvsyst_auto.domain', 'pvsyst_auto.native.codecs'})
            tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports = [item.name for item in node.names]
                elif isinstance(node, ast.ImportFrom):
                    parent = resolve_name('.' * node.level + (node.module or ''), module.__package__)
                    imports = [parent + '.' + item.name for item in node.names]
                else:
                    continue
                for path in imports:
                    with self.subTest(reader=name, path=path):
                        self.assertTrue(path.split('.')[0] in sys.stdlib_module_names or
                                        any(path == root or path.startswith(root + '.') for root in allowed))

    def test_decimal_grammar_and_context_independence(self):
        with localcontext() as context:
            context.prec = 2
            context.traps[Inexact] = True
            self.assertEqual(tokens.scaled('1.23456789', '1e3'), 1234.56789)
            self.assertFalse(context.flags[Inexact])
        for bad in ('NaN', 'inf', '1_0', ' 1', '1e400', '1e-500', '3 mm'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tokens.scaled(bad, '1')
        cited = tokens.cited(tokens.Token('  原文  ', 'line:2'), tokens.Token('m', 'line:1'))
        self.assertEqual((cited.text, cited.locator), ('  原文  ', 'line:2 | line:1=m'))


def _stream(content, attrs=b''):
    return b'<< ' + attrs + b' /Length %d >>\nstream\n' % len(content) + content + b'\nendstream'


def _pdf(*objects, trailer=b''):
    data = bytearray(b'%PDF-1.7\n')
    offsets = []
    for index, body in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b'%d 0 obj\n' % index + body + b'\nendobj\n')
    xref = len(data)
    data.extend(b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1))
    for offset in offsets:
        data.extend(b'%010d 00000 n \n' % offset)
    data.extend(b'trailer\n<< /Root 1 0 R /Size %d ' % (len(objects) + 1) + trailer + b' >>\n')
    data.extend(b'startxref\n%d\n' % xref + b'%%EOF\n')
    return bytes(data)


_CATALOG = b'<</Type/Catalog/Pages 2 0 R>>'
_TREE = b'<</Type/Pages/Kids[3 0 R]/Count 1/MediaBox[0 0 300 400]>>'
_PAGE = b'<</Type/Page/Parent 2 0 R/Contents 4 0 R>>'


def _update(data, content, *, generation=0, previous=None):
    """Append a sparse section for object 4, inheriting Root and all other objects."""
    if previous is None:
        previous = int(data.rsplit(b'startxref\n', 1)[1].splitlines()[0])
    if content is None:
        entry = b'0000000000 00001 f \n'
    else:
        entry = b'%010d %05d n \n' % (len(data), generation)
        data += b'4 %d obj\n' % generation + _stream(content) + b'\nendobj\n'
    xref = len(data)
    data += b'xref\n4 1\n' + entry + b'trailer\n<</Size 5/Prev %d>>\n' % previous
    return data + b'startxref\n%d\n' % xref + b'%%EOF\n'


class PdfTests(unittest.TestCase):
    def test_incremental_updates_prefer_latest_and_honor_deleted_or_reused_numbers(self):
        data = _pdf(_CATALOG, _TREE, _PAGE, _stream(b'BT (draft) Tj ET'))
        second = _update(data, b'BT (earlier) Tj ET')
        latest = _update(second, b'BT 11 390 Td (  final  ) Tj ET')
        self.assertEqual(pdf.text_layer(latest), (pdf.PositionedCell(1, 11, 10, '  final  '),))
        self.assertEqual(pdf.text_layer(data)[0].text, 'draft')
        for invalid in (_update(latest, None), _update(latest, b'BT (new) Tj ET', generation=1)):
            with self.assertRaises(ValueError):
                pdf.text_layer(invalid)

    def test_revision_cycles_invalid_pointers_depth_and_prior_encryption(self):
        data = _pdf(_CATALOG, _TREE, _PAGE, _stream(b'BT (cell) Tj ET'))
        with self.assertRaisesRegex(ValueError, 'cyclic_pdf_xref'):
            pdf.extract_pdf_pages(_update(data, None, previous=len(data)))
        for bad in (-1, 999999):
            with self.assertRaisesRegex(ValueError, 'invalid_pdf_xref'):
                pdf.extract_pdf_pages(_update(data, None, previous=bad))
        encrypted = _pdf(_CATALOG, _TREE, _PAGE, _stream(b''), trailer=b'/Encrypt 5 0 R')
        with self.assertRaisesRegex(ValueError, 'encrypted_pdf'):
            pdf.extract_pdf_pages(_update(encrypted, b'BT (replacement) Tj ET'))
        for _ in range(32):
            data = _update(data, b'BT (cell) Tj ET')
        with self.assertRaisesRegex(ValueError, 'pdf_revision_limit'):
            pdf.extract_pdf_pages(data)

    def test_word_breaks_only_between_nonblank_runs_at_clear_tj_gaps(self):
        for operation, expected in ((b'[(Export) -250 (limit)] TJ', 'Export limit'),
                                    (b'[(a) -180 (b) -179 (c) 250 (d)] TJ', 'a bcd'),
                                    (b'[(a ) -500 (b) -300 (  c)] TJ', 'a b  c'),
                                    (b'[-250 (a) -190 () -10 (b) -250] TJ', 'a b'),
                                    (b'[(  single  string  )] TJ', '  single  string  '),
                                    (b'(  single  string  ) Tj', '  single  string  ')):
            with self.subTest(operation=operation):
                data = _pdf(_CATALOG, _TREE, _PAGE, _stream(b'BT 7 380 Td ' + operation + b' ET'))
                page, = pdf.extract_pdf_pages(data)
                self.assertEqual(page.cells, (pdf.PositionedCell(1, 7, 20, expected),))
                self.assertEqual(page.text_ops, 1)

    def test_flate_predictor_content_and_cid_text_without_optional_backend(self):
        # Five 3-byte rows encode "BT (grid) Tj ET" with PNG filters 0 through 4.
        encoded = bytes([0, 66, 84, 32, 1, 40, 63, 11, 2, 65, 253, 183, 3, 236, 18, 44, 4, 0, 241, 0])
        attrs = b'/Filter[/FlateDecode]/DecodeParms[<</Columns 3/Predictor 15>>]'
        data = _pdf(_CATALOG, _TREE, _PAGE, _stream(zlib.compress(encoded), attrs))
        self.assertEqual(pdf.text_layer(data)[0].text, 'grid')
        for bad in (encoded[:-1], b'\x05' + encoded[1:]):
            with self.assertRaisesRegex(ValueError, 'invalid_pdf_predictor'):
                pdf.extract_pdf_pages(_pdf(_CATALOG, _TREE, _PAGE, _stream(zlib.compress(bad), attrs)))
        for encoding, codec in (('UniGB-UCS2-H', 'utf-16-be'), ('GBK-EUC-H', 'gbk')):
            text = '  并网 批复  '
            content = b'BT /A 11 Tf <' + text.encode(codec).hex().encode() + b'> Tj ET'
            font = b'<</Type/Font/Subtype/Type0/Encoding/' + encoding.encode() + b'>>'
            data = _pdf(_CATALOG, _TREE, _PAGE[:-2] + b'/Resources<</Font<</A 5 0 R>>>>>>',
                        _stream(content), font)
            self.assertEqual(pdf.text_layer(data)[0].text, text)

    def test_incremental_predictor_xref_stream_with_older_table(self):
        data = _pdf(_CATALOG, _TREE, _PAGE, _stream(b'BT (old) Tj ET'))
        previous = int(data.rsplit(b'startxref\n', 1)[1].splitlines()[0])
        content_pos = len(data)
        data += b'4 0 obj\n' + _stream(b'BT [(Export) -250 (limit)] TJ ET') + b'\nendobj\n'
        xref = len(data)
        first = b'\x01' + content_pos.to_bytes(2, 'big') + b'\0'
        second = b'\x01' + xref.to_bytes(2, 'big') + b'\0'
        delta = bytes((b - a) % 256 for a, b in zip(first, second))
        attrs = (b'/Type/XRef/Index[4 2]/Size 6/W[1 2 1]/Prev %d/Filter/FlateDecode'
                 b'/DecodeParms<</Predictor 12/Columns 4>>' % previous)
        data += b'5 0 obj\n' + _stream(zlib.compress(b'\x02' + first + b'\x02' + delta), attrs) + b'\nendobj\n'
        data += b'startxref\n%d\n' % xref + b'%%EOF\n'
        self.assertEqual(pdf.text_layer(data)[0].text, 'Export limit')
        self.assertEqual(pdf.text_layer(_update(data, b'BT (current) Tj ET'))[0].text, 'current')

    def test_exact_bilingual_layer_and_gaps_in_page_tree_order(self):
        text = '  并网  批复   English\t '
        content = b'BT /F1 11 Tf 1 0 0 1 20 380 Tm (' + text.encode() + b') Tj ET'
        data = _pdf(_CATALOG, b'<</Type/Pages/Kids[4 0 R 3 0 R 5 0 R 6 0 R]/Count 4/MediaBox[0 0 300 400]>>',
                    b'<</Type/Page/Parent 2 0 R/Contents 8 0 R/Resources<</XObject<</Scan 10 0 R>>>>>>',
                    b'<</Type/Page/Parent 2 0 R/Contents 7 0 R/Resources<</Font<</F1 11 0 R>>>>>>',
                    b'<</Type/Page/Parent 2 0 R>>', b'<</Type/Page/Parent 2 0 R/Contents 9 0 R>>',
                    _stream(zlib.compress(content), b'/Filter/FlateDecode'),
                    _stream(b'q /Scan Do Q'), _stream(b'BT (   ) Tj ET'),
                    _stream(b'', b'/Type/XObject/Subtype/Image'), b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>')
        reports = pdf.extract_pdf_pages(data)
        self.assertEqual([(p.page, p.text_ops, p.image_ops, p.has_text_layer) for p in reports],
                         [(1, 1, 0, True), (2, 0, 1, False), (3, 0, 0, False), (4, 1, 0, False)])
        self.assertEqual(pdf.text_layer(data), (pdf.PositionedCell(1, 20, 20, text),))
        self.assertEqual(reports[0].cells[0].text.encode(), text.encode())
        self.assertTrue(all(p.cells == () for p in reports[1:]))
        decoded = _decode('report.pdf', data)
        self.assertEqual(decoded.view, text)
        self.assertEqual([g.blocks_launch for g in decoded.gaps], [False] * 3)

    def test_unicode_font_map_ranges_and_text_array_spacing(self):
        cmap = (b'2 beginbfchar <01> <4E2D> <02> <6587> endbfchar\n'
                b'2 beginbfrange <03> <04> <0041> <05> <06> [<0020> <002E>] endbfrange')
        content = b'BT /A 10 Tf 15 380 Td [<0102> -500 <0505030406>] TJ ET'
        data = _pdf(_CATALOG, _TREE, _PAGE[:-2] + b'/Resources<</Font<</A 5 0 R>>>>>>',
                    _stream(content), b'<</Type/Font/Subtype/Type0/ToUnicode 6 0 R>>', _stream(cmap))
        self.assertEqual(pdf.text_layer(data), (pdf.PositionedCell(1, 15, 20, '中文  AB.'),))
        with self.assertRaisesRegex(ValueError, 'unmapped'):
            pdf.text_layer(data.replace(b'05050304', b'050503ff'))

    def test_transforms_quotes_escapes_and_whitespace_runs(self):
        content = (br'q 1 0 0 1 2 3 cm BT 15 TL 10 300 Td (a\040\(b\)) Tj (   ) Tj '
                   b"(next) ' 0 0 <FEFF4E2D> \" ET Q")
        data = _pdf(_CATALOG, _TREE.replace(b'/Count', b'/Rotate 90/Count'), _PAGE, _stream(content))
        report, = pdf.extract_pdf_pages(data)
        self.assertEqual(report.text_ops, 4)
        self.assertEqual([(c.x, c.y, c.text) for c in report.cells],
                         [(303, 12, 'a (b)   '), (288, 12, 'next'), (273, 12, '中')])

    def test_form_uses_local_matrix_and_ignores_operator_names_in_strings_and_comments(self):
        data = _pdf(_CATALOG, _TREE, _PAGE[:-2] + b'/Resources<</XObject<</F 5 0 R>>>>>>',
                    _stream(b'/F Do % (ignored) Tj /F Do\n'),
                    _stream(b'BT 10 15 Td (Do Tj TJ) Tj ET', b'/Subtype/Form/Matrix[2 0 0 2 10 0]'))
        report, = pdf.extract_pdf_pages(data)
        self.assertEqual((report.image_ops, report.text_ops), (0, 1))
        self.assertEqual(report.cells, (pdf.PositionedCell(1, 30, 370, 'Do Tj TJ'),))

    def test_page_dictionary_in_compressed_object_stream(self):
        data = bytearray(b'%PDF-1.7\n')
        offsets = {}
        container = _stream(zlib.compress(b'3 0 ' + _PAGE), b'/Type/ObjStm/N 1/First 4/Filter/FlateDecode')
        for number, body in ((1, _CATALOG), (2, _TREE), (4, _stream(b'BT (cell) Tj ET')), (5, container)):
            offsets[number] = len(data)
            data.extend(b'%d 0 obj\n' % number + body + b'\nendobj\n')
        offsets[6] = len(data)
        index = bytearray(b'\0\0\0\0')
        for number in range(1, 7):
            if number == 3:
                index.extend(b'\x02\x00\x05\x00')
            else:
                index.extend(b'\x01' + offsets[number].to_bytes(2, 'big') + b'\x00')
        attrs = b'/Type/XRef/Root 1 0 R/Size 7/W[1 2 1]/Filter/FlateDecode'
        data.extend(b'6 0 obj\n' + _stream(zlib.compress(index), attrs) + b'\nendobj\n')
        data.extend(b'startxref\n%d\n' % offsets[6] + b'%%EOF\n')
        self.assertEqual(pdf.text_layer(bytes(data)), (pdf.PositionedCell(1, 0, 400, 'cell'),))
        with self.assertRaisesRegex(ValueError, 'encrypted_pdf'):
            pdf.text_layer(bytes(data).replace(b'/Root', b'/Encrypt 9 0 R/Root'))

    def test_invalid_documents_encryption_and_blank_page_rotation_rejected(self):
        blank = b'<</Type/Page/Parent 2 0 R>>'
        for invalid, reason in ((b'plain', 'invalid_pdf'), (b'%PDF-1.7\n', 'invalid_pdf'),
                                (_pdf(_CATALOG, _TREE, blank, trailer=b'/Encrypt 4 0 R'), 'encrypted_pdf'),
                                (_pdf(_CATALOG, _TREE, blank[:-2] + b'/Rotate 45>>'), 'unsupported_page_rotation'),
                                (_pdf(_CATALOG, _TREE, _PAGE, _stream(b'BT (bad) Tj')), 'incomplete_pdf_content'),
                                (_pdf(_CATALOG, _TREE.replace(b'Count 1', b'Count 2'), blank), 'page_count')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                pdf.text_layer(invalid)

    def test_rows_never_join_pages_and_reject_invalid_positions(self):
        cells = (pdf.PositionedCell(2, 5, 5, 'page two'), pdf.PositionedCell(1, 10, 5, '  two'),
                 pdf.PositionedCell(1, 1, 5, 'one '))
        rows = tuple(pdf.page_rows(cells))
        self.assertEqual([[t.text for t in row] for row in rows], [['one ', '  two'], ['page two']])
        self.assertEqual(rows[1][0].locator, 'page:2:x:5:y:5')
        for args in ((True, 0, 1, 'x'), (0, 0, 1, 'x'), (1, float('nan'), 2, 'x'), (1, 0, 0, '\t')):
            with self.subTest(args=args), self.assertRaises(ValueError):
                pdf.PositionedCell(*args)
        with self.assertRaises(ValueError):
            tuple(pdf.page_rows(('cell',)))


def _drawing(*entities, unit=4):
    return (f'0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n{unit}\n0\nENDSEC\n'
            '0\nSECTION\n2\nENTITIES\n' + ''.join(entities) + '0\nENDSEC\n0\nEOF\n')


def _polyline(layer, points, flags=1, classic=False):
    kind = 'POLYLINE' if classic else 'LWPOLYLINE'
    header = f'0\n{kind}\n8\n{layer}\n70\n{flags}\n'
    header += '' if classic else f'90\n{len(points)}\n'
    body = ''.join(('0\nVERTEX\n' if classic else '') + f'10\n{x}\n20\n{y}\n' for x, y in points)
    return header + body + ('0\nSEQEND\n' if classic else '')


class LayoutTests(unittest.TestCase):
    def test_utf8_layers_preserve_names_metric_rings_and_areas(self):
        roof = _polyline('屋面东坡', [(0, 0), (12000, 0), (12000, 5000), (0, 5000)])
        skylight = _polyline('天窗', [(1000, 1000), (1000, 3000), (3000, 3000), (3000, 1000)], classic=True)
        text = '\ufeff' + _drawing(roof, skylight).replace('\n', '\r\n')
        drawing = layout.extract_dxf(text)
        self.assertEqual((drawing.issues, drawing.unit_scale_m), ((), 0.001))
        outer, inner = drawing.rings
        self.assertEqual((outer.layer, outer.area_m2, outer.vertices_m),
                         ('屋面东坡', 60, ((0, 0), (12, 0), (12, 5), (0, 5))))
        self.assertEqual((inner.layer, inner.area_m2, inner.vertices_m),
                         ('天窗', 4, ((1, 1), (1, 3), (3, 3), (3, 1))))
        self.assertEqual(outer.locator, 'line:15-38:LWPOLYLINE')

    def test_binary_invalid_unicode_and_control_characters_are_rejected(self):
        for text in ('AutoCAD Binary DXF\r\n', '\ufeffAutoCAD Binary DXF', _drawing() + '\0', _drawing() + '\ud800'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                layout.extract_dxf(text)
        for layer in ('屋面\x01东坡', '\t天窗', '屋面\x7f', '天窗\x85', '屋面\u2028东', '屋面\u202e'):
            with self.subTest(layer=layer):
                result = layout.extract_dxf(_drawing(_polyline(layer, [(0, 0), (10, 0), (0, 10)])))
                self.assertFalse(result.rings)
                self.assertEqual(result.issues[0][0], 'invalid_dxf_layer')

    def test_dxf_numeric_syntax_stays_ascii(self):
        entity = _polyline('消防通道', [(0, 0), (10, 0), (0, 10)])
        for text in (_drawing(entity, unit='４'), _drawing(entity).replace('0\nSECTION', '０\nSECTION', 1)):
            with self.subTest(text=text), self.assertRaises(ValueError):
                layout.extract_dxf(text)
        for key, value in (('10\n10', '10\n１０'), ('10\n10', '10\n\u00a010'),
                           ('70\n1', '70\n١'), ('90\n3', '90\n３')):
            with self.subTest(value=value):
                drawing = layout.extract_dxf(_drawing(entity.replace(key, value, 1)))
                self.assertFalse(drawing.rings)
                self.assertEqual(len(drawing.issues), 1)

    def test_mixed_ring_types_units_and_original_citations(self):
        outer = _polyline('Boundary', [(0, 0), (0, 4000), (5000, 4000), (5000, 0), (0, 0)])
        hole = _polyline('EXCLUSION', [(1000, 1000), (2000, 1000), (2000, 2000)], classic=True)
        text = _drawing(outer, hole)
        result = layout.extract_dxf(text)
        self.assertEqual((result.unit_scale_m, result.issues), (0.001, ()))
        boundary, exclusion = result.rings
        self.assertEqual((boundary.layer, boundary.area_m2), ('Boundary', 20))
        self.assertEqual(boundary.vertices_m, ((0, 0), (0, 4), (5, 4), (5, 0)))
        self.assertEqual((exclusion.layer, exclusion.area_m2), ('EXCLUSION', 0.5))
        self.assertTrue(boundary.locator.startswith('line:15-'))
        self.assertTrue(exclusion.locator.endswith(':POLYLINE'))
        source = domain.Source('Drawing.dxf', 'B', sha256(text.encode()).hexdigest(), '1' * 64)
        book = tokens.Evidence(source, 'yard')
        layout.geometry(book, text)
        self.assertEqual([fact.raw for fact in book.batch().facts], [outer.rstrip(), hole.rstrip()])
        self.assertIn('$INSUNITS=4', book.facts[0].locator)

    def test_bad_entities_are_rejected_individually(self):
        points = [(0, 0), (1, 0), (0, 1)]
        good = _polyline('Deck', points)
        data = _drawing(_polyline('Open', points, flags=0), good,
                        _polyline('Cross', [(0, 0), (2, 2), (0, 2), (2, 0)]),
                        good + '42\n0.2\n', _polyline('Bad', [(0, 0), (1, 'inf'), (0, 1)]),
                        '0\nARC\n8\nOther\n', unit=6)
        result = layout.extract_dxf(data)
        self.assertEqual([ring.area_m2 for ring in result.rings], [0.5])
        self.assertEqual([code for code, _ in result.issues],
                         ['open_or_nonplanar_dxf', 'self_intersecting_dxf_ring', 'nonplanar_or_curved_dxf',
                          'invalid_coordinate', 'unsupported_dxf_entity'])
        self.assertEqual(len({locator for _, locator in result.issues}), 5)

    def test_dxf_annotations_require_a_valid_boundary(self):
        ring = _polyline('Roof', [(0, 0), (2, 0), (0, 2)])
        notes = ''.join(f'0\n{kind}\n8\n0\n' for kind in ('TEXT', 'MTEXT', 'DIMENSION', 'LINE', 'CIRCLE'))
        notes += ring.replace('Roof', '0')
        result = _decode('plan.dxf', _drawing(notes, ring).encode())
        self.assertEqual((len(result.facts), [g.blocks_launch for g in result.gaps]), (1, [False] * 6))
        cross = _polyline('Bad', [(0, 0), (2, 2), (0, 2), (2, 0)])
        for text in (_drawing(notes), _drawing(ring, cross)):
            self.assertTrue(any(g.blocks_launch for g in _decode('plan.dxf', text.encode()).gaps))

    def test_unbound_scale_and_malformed_drawing_are_not_assumed(self):
        for text in (_drawing(unit=0), _drawing().replace('$INSUNITS', '$OTHER'), _drawing() + '0\n',
                     _drawing().replace('HEADER', '头'), _drawing().replace('ENDSEC', '')):
            with self.subTest(text=text), self.assertRaises(ValueError):
                layout.extract_dxf(text)


class EmailTests(unittest.TestCase):
    def test_plain_body_with_other_parts_and_decoded_nul(self):
        mail = (b'Content-Type: multipart/mixed; boundary=x\n\n--x\nContent-Type: text/plain\n'
                b'Content-Transfer-Encoding: quoted-printable\n\nOffer\n--x\nContent-Type: text/html\n\n<p>HTML</p>'
                b'\n--x\nContent-Type: text/csv\nContent-Disposition: attachment\n\nA,B\n--x--\n')
        result = _decode('offer.eml', mail)
        self.assertEqual((result.view.splitlines()[-1], [g.blocks_launch for g in result.gaps]), ('Offer', [False, False]))
        for bad in (mail.replace(b'Offer', b'Offer=00'), b'Subject: =?utf-8?q?A=00B?=\n' + mail):
            gap, = _decode('offer.eml', bad).gaps
            self.assertTrue(gap.blocks_launch)
            self.assertRegex(gap.detail, 'offer.eml.*NUL')


class TableTests(unittest.TestCase):
    def test_quoted_fields_empty_columns_and_multiline_citations(self):
        rows = tables.extract_table_rows('\ufeff"A,B";B;C\r\n"  表;""格""\r\n "; ;\r\nlast;;v')
        self.assertEqual([cell.raw for cell in rows[0]], ['A,B', 'B', 'C'])
        self.assertEqual(rows[1][0], tables.TableCell(2, 1, 'line:2-3:column:1', '  表;"格"\r\n '))
        self.assertEqual([cell.raw for cell in rows[1][1:]], [' ', ''])
        self.assertEqual(rows[2][2], tables.TableCell(4, 3, 'line:4:column:3', 'v'))

    def test_spacing_and_blank_rows_do_not_trigger_semantics(self):
        for delimiter in (',', ';', '\t'):
            text = f'  A{delimiter}B\n\nStation ID{delimiter}  a  b  '
            rows = tables.extract_table_rows(text)
            self.assertEqual([[cell.raw for cell in row] for row in rows],
                             [['  A', 'B'], [''], ['Station ID', '  a  b  ']])
        self.assertEqual(tables.extract_table_rows(''), ())
        for invalid in ('A,B;C', 'a,b\n"unclosed,b', 'a,b\nx,\0'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                tables.extract_table_rows(invalid)

    def test_xlsx_cells_hidden_sheets_formulas_and_unsafe_xml(self):
        hidden = ('<worksheet><sheetData><row r="7"><c r="C7"><v>12</v></c>'
                  '<c><v>8</v></c></row></sheetData></worksheet>')

        def build(sheet=hidden, compression=0):
            buf = BytesIO()
            wb = ('<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                  '<sheet name="报价单" sheetId="1" r:id="r1"/>'
                  '<sheet name="Secret" sheetId="2" state="hidden" r:id="r2"/></sheets></workbook>')
            rels = ('<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="r2" Target="worksheets/sheet2.xml"/></Relationships>')
            shared = '<sst><si><r><t>组件</t></r><rPh><t>phonetic</t></rPh></si></sst>'
            sheet1 = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                      '<row r="1"><c r="A1" t="s"><v>0</v></c>'
                      '<c r="B1" t="inlineStr"><is><t>Mono361</t><rPh><t>abc</t></rPh></is></c>'
                      '<c r="C1" t="b"><v>1</v></c><c r="D1"><v>108</v></c><c r="E1"><f>SUM(D1:D1)</f></c></row>'
                      '</sheetData></worksheet>')
            with ZipFile(buf, 'w', compression) as zf:
                zf.writestr('xl/workbook.xml', wb)
                zf.writestr('xl/_rels/workbook.xml.rels', rels)
                zf.writestr('xl/sharedStrings.xml', shared)
                zf.writestr('xl/worksheets/sheet1.xml', sheet1)
                zf.writestr('xl/worksheets/sheet2.xml', sheet)
                zf.writestr('xl/comments1.xml', '<comments/>')
                zf.writestr('xl/charts/chart1.xml', '<c/>')
            return buf.getvalue()

        extracted = tables.extract_xlsx(build())
        self.assertEqual([sheet.name for sheet in extracted.sheets], ['报价单', 'Secret'])
        self.assertEqual([(c.locator, c.raw) for c in extracted.sheets[0].rows[0]],
                         [('sheet:报价单!A1', '组件'), ('sheet:报价单!B1', 'Mono361'),
                          ('sheet:报价单!C1', 'TRUE'), ('sheet:报价单!D1', '108')])
        decoded = _decode('quote.xlsx', build(compression=ZIP_DEFLATED))
        self.assertEqual({(g.code, g.locator) for g in decoded.gaps},
                         {('extraction_gap', 'sheet:报价单!E1'), ('extraction_gap', 'sheet:Secret'),
                          ('extraction_gap', 'xl/comments1.xml'), ('unsupported_format', 'xl/charts/chart1.xml')})
        self.assertEqual(decoded.view, '组件\tMono361\tTRUE\t108\n\t\t12\t8')
        self.assertEqual(decoded.spans[-1][0], 'sheet:Secret:row:7')
        self.assertEqual([g.blocks_launch for g in decoded.gaps], [False] * 4)
        for encoding in ('utf-8', 'utf-16'):
            xml = ' ' * 5000 + '<!DOCTYPE worksheet [<!ENTITY x "v">]>' + hidden
            with self.assertRaisesRegex(ValueError, 'unsafe_xlsx_xml'):
                tables.extract_xlsx(build(xml.encode(encoding)))
        for bad in (build('<broken>'), build().replace(b'<worksheet>', b'<worksheez>')):
            with self.assertRaisesRegex(ValueError, '^invalid_xlsx_archive$'):
                tables.extract_xlsx(bad)
        for ref in ('A0', 'XFE7'):
            with self.assertRaisesRegex(ValueError, 'invalid_cell_ref'):
                tables.extract_xlsx(build(hidden.replace('C7', ref)))
        with self.assertRaisesRegex(ValueError, 'compression'):
            tables.extract_xlsx(build(compression=ZIP_BZIP2))

    def test_xlsx_reads_at_most_one_byte_over_budget_even_if_size_is_understated(self):
        archive = MagicMock()
        archive.getinfo.return_value.file_size = 1
        read = archive.open.return_value.__enter__.return_value.read
        read.side_effect = [b' ' * 65536, b' ']
        with self.assertRaisesRegex(ValueError, 'xml_limit'):
            tables._xml_part(archive, 'xl/workbook.xml', [65536])
        self.assertEqual(read.call_args_list, [call(65536), call(1)])


_CIRCUIT = b'string,plane,module,count,inverter,mppt'
_LEADS = b'circuit_ref,destination,positive_m,negative_m,metal,area_mm2,loop20_ohm,loop55_ohm\n'
_RUNS = b'string_id,inverter_id,mppt,terminal\nB,I,2,Y\nA,I,2,X'
_ROUTES = b'A,I/2/X,12,13.2,Cu,4,.06,.07\nB,I/2/Y,14,13,Al,6,.08,.09'


class RegisterTests(unittest.TestCase):
    def test_ordered_assignments_on_one_tracker_and_source_binding(self):
        data = (_CIRCUIT + b'\nS2,East,M,18,I,1\nS1,West,M,19,I,1').replace(b',', b'\t')
        topology, rows = registers.extract_circuit_register(data, source_id='Wiring.tsv', revision='A')
        self.assertEqual(topology, domain.Topology('Wiring.tsv:A', (
            domain.StringAssignment('S2', 'East', 'M', 18, 'I', 1),
            domain.StringAssignment('S1', 'West', 'M', 19, 'I', 1))))
        self.assertEqual(tuple(row.assignment for row in rows), topology.strings)
        self.assertEqual((rows[0].source_id, rows[0].revision, rows[0].source_sha256, rows[0].conductor),
                         ('Wiring.tsv', 'A', sha256(data).hexdigest(), None))
        self.assertIn('line:2:column:1', rows[0].locator)

    def test_explicit_conductor_columns_are_all_or_none(self):
        data = _CIRCUIT + b',cable_id,length_m,metal,area_mm2\nA,P,"Panel 54",18,I,2,C1,12.5,Cu,4'
        _, (row,) = registers.extract_circuit_register(data, source_id='wire', revision='R1')
        self.assertEqual(row.conductor, registers.Conductor('Cu', 12.5, 4.0, 'C1'))
        for invalid in (data.replace(b'Cu', b'Fe'), data.replace(b'12.5', b'-1'), data.replace(b'12.5', b'NaN'),
                        data.replace(b',metal', b'').replace(b',Cu', b''), data.replace(b'area_mm2', b'area')):
            with self.subTest(data=invalid), self.assertRaises(ValueError):
                registers.extract_circuit_register(invalid, source_id='wire', revision='R1')

    def test_exact_header_positive_integers_and_no_duplicate_strings(self):
        data = _CIRCUIT + b'\nA,P,M,18,I,2'
        for invalid in (_CIRCUIT, data.replace(b'plane,module', b'module,plane'), data.replace(b'plane', b'Plane'),
                        data + b'\nA,N,M,18,J,1', data.replace(b'18', b'0'), data.replace(b'18', b'1_8'),
                        data.replace(b'18', b'18.0'), data + b'.0', data[:-1] + b'0', data.replace(b',I,', b',,'),
                        data.replace(b'mppt', b'mppt,state').replace(b'I,2', b'I,2,active'), data + b'\nX,P,M,4'):
            with self.subTest(data=invalid), self.assertRaises(ValueError):
                registers.extract_circuit_register(invalid, source_id='Wiring.csv', revision='A')
        for source_id, revision in (('../wiring', 'A'), ('wire', ' ')):
            with self.assertRaises(ValueError):
                registers.extract_circuit_register(data, source_id=source_id, revision=revision)

    def test_leads_join_by_exact_endpoint_and_preserve_original_bytes(self):
        data = (_LEADS + _ROUTES).replace(b',', b';').replace(b'mm2', 'mm²'.encode())
        a, b = registers.extract_leads(data, home_runs=_RUNS)
        self.assertEqual((a.string_id, b.string_id, b.destination), ('A', 'B', 'I/2/Y'))
        self.assertEqual((a.positive_m, a.negative_m, a.area_mm2, a.loop20_ohm, a.loop55_ohm),
                         (12, 13.2, 4, 0.06, 0.07))
        self.assertEqual((b.source_sha256, b.home_runs_sha256), (sha256(data).hexdigest(), sha256(_RUNS).hexdigest()))
        self.assertIsNone(registers.extract_leads(data)[0].string_id)

    def test_duplicate_unknown_mismatched_and_missing_terminations(self):
        for runs, routes, code in ((_RUNS.replace(b',Y', b',X'), _ROUTES, 'duplicate_termination'),
                                   (_RUNS.replace(b'B,I', b'A,I'), _ROUTES, 'duplicate_termination'),
                                   (_RUNS, _ROUTES.replace(b'B,I', b'C,I'), 'unknown_lead_circuit'),
                                   (_RUNS, _ROUTES.replace(b'/X', b'/Z'), 'lead_destination_mismatch'),
                                   (_RUNS, _ROUTES.replace(b'/Y', b'/X'), 'duplicate_lead'),
                                   (_RUNS, _ROUTES.splitlines()[0], 'incomplete_lead_coverage')):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                registers.extract_leads(_LEADS + routes, home_runs=runs)

    def test_no_unknown_columns_numeric_shortcuts_or_invalid_metal(self):
        data = _LEADS + _ROUTES
        for before, after in ((b'Cu', b'brass'), (b'13.2', b'inf'), (b'12', b'1e2'), (b'12', b' 12'),
                              (b'4,', b'0,'), (b'.06', b'-1'), (b'/2/', b'/two/'), (b'/X', b'/'),
                              (b'positive_m', b'length'), (b'loop55_ohm', b'loop55_ohm,comment')):
            with self.subTest(after=after), self.assertRaises(ValueError):
                registers.extract_leads(data.replace(before, after))
        with self.assertRaises(ValueError):
            registers.extract_leads(data, home_runs=_RUNS.replace(b'terminal', b'terminal,note'))


class SeriesTests(unittest.TestCase):
    def test_local_utc_eight_leap_and_nonleap_boundaries(self):
        for year, day in ((2024, '29'), (2025, '28')):
            clock = f'{year}-02-{day}T23:00+08:00'
            next_clock = f'{year}-03-01T00:00+08:00'
            data = f'timestamp\tGHI_Wm2\tTamb_C\n{clock}\t9\t0\n{next_clock}\t0\t1'
            series = weather.extract_weather(data.encode(), utc_offset_minutes=480, cadence_seconds=3600)
            load = f'timestamp,load_kwh\n{clock},1.25\n{next_clock},2'
            demand = weather.extract_load(load.encode(), utc_offset_minutes=480, cadence_seconds=3600)
            utc_start = int(datetime(year, 2, int(day), 15, tzinfo=timezone.utc).timestamp())
            self.assertEqual(series.timestamps_utc, (utc_start, utc_start + 3600))
            self.assertEqual(demand.timestamps_utc, series.timestamps_utc)
            self.assertEqual(demand.load_kw, (1.25, 2.0))
        with self.assertRaises(ValueError):
            weather.extract_load(load.replace('02-28', '02-29').encode(), utc_offset_minutes=480, cadence_seconds=3600)

    def test_full_leap_and_common_year_in_local_standard_time(self):
        for year, hours in ((2024, 8784), (2025, 8760)):
            start = datetime(year, 1, 1)
            stamps = [(start + timedelta(hours=hour)).isoformat(timespec='minutes') for hour in range(hours)]
            data = 'timestamp,GHI_Wm2,Tamb_C\n' + '\n'.join(f'{stamp},0,4' for stamp in stamps)
            load = 'timestamp\tload_kW\n' + '\n'.join(f'{stamp}\t0.25' for stamp in stamps)
            series = weather.extract_weather(data.encode(), utc_offset_minutes=480, cadence_seconds=3600)
            demand = weather.extract_load(load.encode(), utc_offset_minutes=480, cadence_seconds=3600)
            first = int(datetime(year - 1, 12, 31, 16, tzinfo=timezone.utc).timestamp())
            last = int(datetime(year, 12, 31, 15, tzinfo=timezone.utc).timestamp())
            self.assertEqual(series.timestamps_utc, tuple(range(first, last + 1, 3600)))
            self.assertEqual(demand.timestamps_utc, series.timestamps_utc)
            self.assertEqual(sum(demand.load_kw), hours / 4)

    def test_no_missing_intervals_no_duplicate_roles_no_unit_guesses(self):
        self.assertTrue(weather.weather_header(['timestamp', 'GHI_Wm2', 'Tamb_C']))
        self.assertTrue(weather.weather_header(['Year', 'Month', 'Day', 'Hour', 'GHI', 'Tamb']))
        for header in ('timestamp,ghi_kw,Tamb_C', 'timestamp,GHI_Wm2,Tamb_C,temp_C',
                       'timestamp,wind_m_s', 'timestamp,Tamb_C,ghi_Wm2,status', 'The day is sunny'):
            with self.subTest(header=header):
                self.assertFalse(weather.weather_header(header.split(',')))
        for extractor, columns, values in ((weather.extract_weather, 'GHI_Wm2,Tamb_C', '15,9'),
                                            (weather.extract_load, 'load_kW', '15')):
            text = f'timestamp,{columns}\n2025-04-01T00:00,{values}\n2025-04-01T02:00,{values}'
            with self.assertRaisesRegex(ValueError, 'missing interval'):
                extractor(text.encode(), utc_offset_minutes=480, cadence_seconds=3600)
            with self.assertRaises(ValueError):
                extractor(text.replace('02:00', '01:00').replace('15', 'NaN').encode(),
                          utc_offset_minutes=480, cadence_seconds=3600)

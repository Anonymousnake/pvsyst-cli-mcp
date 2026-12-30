"""Read positioned PDF text and page coverage without rendering.

Follow the latest page tree across incremental cross-reference tables and
streams. Skip image payloads. Unsupported encodings or document structures fail
explicitly, so no missing page can masquerade as a successful extraction.
"""

from base64 import a85decode
from dataclasses import dataclass
from math import isfinite
from operator import attrgetter
import re
import zlib

from ..domain import ExtractionBatch, Source, require
from .tables import read_rows
from .tokens import Evidence, Token


@dataclass(frozen=True, slots=True)
class PositionedCell:
    page: int
    x: float
    y: float
    text: str

    def __post_init__(self):
        require(type(self.page) is int and self.page >= 1, 'invalid_page')
        for value in (self.x, self.y):
            require(type(value) in (int, float) and isfinite(value), 'invalid_coordinate')
        require(type(self.text) is str and self.text and not self.text.isspace(), 'blank_cell')


@dataclass(frozen=True, slots=True)
class PdfPageReport:
    page: int
    cells: tuple[PositionedCell, ...]
    text_ops: int
    image_ops: int
    has_text_layer: bool

    def __post_init__(self):
        require(type(self.page) is int and self.page >= 1, 'invalid_page')
        require(type(self.cells) is tuple and all(type(cell) is PositionedCell and cell.page == self.page
                                                 for cell in self.cells), 'invalid_page_cells')
        require(type(self.text_ops) is int and self.text_ops >= len(self.cells), 'invalid_text_ops')
        require(type(self.image_ops) is int and self.image_ops >= 0, 'invalid_image_ops')
        require(self.has_text_layer is bool(self.cells), 'invalid_text_layer')


def page_rows(cells):
    """Order cells in display coordinates, keeping coincident cells in stream order."""
    cells = tuple(cells)
    require(all(type(cell) is PositionedCell for cell in cells), 'expected positioned cells')
    row = []
    columns = set()
    for cell in sorted(cells, key=attrgetter('page', 'y', 'x')):
        if row and (cell.page != page or cell.y - baseline > 1.5 or cell.y != baseline and cell.x in columns):
            yield tuple(sorted(row, key=attrgetter('x')))
            row = []
            columns.clear()
        if not row:
            page, baseline = cell.page, cell.y
        where = f'page:{cell.page}:x:{cell.x}:y:{cell.y}'
        row.append(Token(cell.text, where, cell.x))
        columns.add(cell.x)
    if row:
        yield tuple(sorted(row, key=attrgetter('x')))


def extract_cells(cells: tuple[PositionedCell, ...], *, source: Source, scope: str) -> ExtractionBatch:
    book = Evidence(source, scope)
    require(type(cells) is tuple, 'expected positioned cells')
    read_rows(book, page_rows(cells), 'pdf')
    if not cells:
        book.diagnostics.append('missing_text_layer: supply positioned text cells')
    return book.batch()


_SPACE = re.compile(rb'(?:[\x00\t\n\f\r ]|%[^\r\n]*)*')
_WORD = re.compile(rb'<<|>>|[\[\]<(]|/?[^\x00\t\n\f\r ()<>\[\]{}/%]+|/')
_NUM = re.compile(rb'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)')
_REF = re.compile(rb'\s+([0-9]+)\s+R\b')
_ESCAPES = {ord(k): ord(v) for k, v in zip('nrtbf', '\n\r\t\b\f')}
_LIMIT = 32 * 1024 * 1024
_MAX_REVISIONS = 32
_WORD_GAP = -180  # TJ adjustments are in thousandths of the text space unit.


@dataclass(frozen=True, slots=True)
class _Ref:
    number: int
    generation: int


@dataclass(frozen=True, slots=True)
class _Stream:
    attributes: dict
    start: int


class _Syntax:
    """PDF object syntax. Byte strings are distinct from names and operators."""

    def __init__(self, data, pos=0):
        self.data = data
        self.pos = pos

    def skip(self):
        self.pos = _SPACE.match(self.data, self.pos).end()
        return self.pos < len(self.data)

    def _literal(self):
        result = bytearray()
        depth = 1
        while self.pos < len(self.data):
            char = self.data[self.pos]
            self.pos += 1
            if char == ord('('):
                depth += 1
            elif char == ord(')'):
                depth -= 1
                if not depth:
                    return bytes(result)
            elif char == ord('\\'):
                escaped = self.data[self.pos]
                self.pos += 1
                if escaped in b'\r\n':
                    self.pos += int(escaped == 13 and self.data.startswith(b'\n', self.pos))
                    continue
                if escaped in b'01234567':
                    octal = re.match(rb'[0-7]{1,3}', self.data[self.pos - 1:self.pos + 2])[0]
                    self.pos += len(octal) - 1
                    char = int(octal, 8) & 255
                else:
                    char = _ESCAPES.get(escaped, escaped)
            elif char == 13:
                self.pos += int(self.data.startswith(b'\n', self.pos))
                char = 10
            result.append(char)
        raise ValueError('unterminated_pdf_string')

    def _collection(self, sequence, depth):
        values = [] if sequence else {}
        end = b']' if sequence else b'>>'
        while self.skip() and not self.data.startswith(end, self.pos):
            item = self.read(depth + 1)
            if sequence:
                values.append(item)
            else:
                require(isinstance(item, str) and item.startswith('/') and item not in values, 'invalid_pdf_key')
                values[item] = self.read(depth + 1)
        require(self.data.startswith(end, self.pos), 'incomplete_pdf_collection')
        self.pos += len(end)
        return values

    def read(self, depth=0):
        require(depth < 64 and self.skip(), 'invalid_pdf_object')
        word = _WORD.match(self.data, self.pos)
        require(word, 'invalid_pdf_token')
        self.pos = word.end()
        raw = word[0]
        if raw in (b'<<', b'['):
            return self._collection(raw == b'[', depth)
        if raw == b'(':
            return self._literal()
        if raw == b'<':
            end = self.data.index(b'>', self.pos)
            digits = b''.join(self.data[self.pos:end].split())
            self.pos = end + 1
            return bytes.fromhex((digits + b'0' * (len(digits) % 2)).decode('ascii'))
        if _NUM.fullmatch(raw):
            if raw.isdigit() and (ref := _REF.match(self.data, self.pos)):
                self.pos = ref.end()
                return _Ref(int(raw), int(ref[1]))
            return float(raw) if b'.' in raw else int(raw)
        if raw.startswith(b'/'):
            raw = re.sub(rb'#([0-9A-Fa-f]{2})', lambda m: bytes([int(m[1], 16)]), raw)
        return raw.decode('latin1')


def _xref_table(syntax):
    offsets = {}
    while (first := syntax.read()) != 'trailer':
        count = syntax.read()
        require(type(first) is int and first >= 0 and type(count) is int and 0 < count <= 200_000,
                'invalid_pdf_xref')
        for number in range(first, first + count):
            position, generation, status = syntax.read(), syntax.read(), syntax.read()
            require(type(position) is int and type(generation) is int and status in ('n', 'f'), 'invalid_pdf_xref')
            require(number not in offsets and 0 <= generation <= 65535, 'invalid_pdf_xref_entry')
            if status == 'n':
                require(0 <= position < len(syntax.data), 'invalid_pdf_offset')
            offsets[number] = (generation, position) if status == 'n' else None
    trailer = syntax.read()
    return offsets, trailer


@dataclass(frozen=True, slots=True)
class _Packed:
    stream: _Ref
    index: int


def _xref_stream(attrs, data):
    widths = attrs['/W']
    require(len(widths) == 3 and all(type(n) is int and 0 <= n <= 8 for n in widths), 'invalid_pdf_xref_width')
    index = attrs.get('/Index', [0, attrs['/Size']])
    require(len(index) % 2 == 0 and all(type(n) is int and n >= 0 for n in index), 'invalid_pdf_xref_index')
    require(sum(index[1::2]) <= 200_000 and sum(widths) * sum(index[1::2]) == len(data), 'invalid_pdf_xref_size')
    offsets = {}
    pos = 0
    for start, count in zip(index[::2], index[1::2]):
        for number in range(start, start + count):
            fields = []
            for width, default in zip(widths, (1, 0, 0)):
                fields.append(int.from_bytes(data[pos:pos + width], 'big') if width else default)
                pos += width
            kind, offset, detail = fields
            require(kind in (0, 1, 2), 'unsupported_pdf_xref_entry')
            require(number not in offsets, 'duplicate_pdf_xref')
            if kind == 2:
                offsets[number] = (0, _Packed(_Ref(offset, 0), detail))
            else:
                offsets[number] = (detail, offset) if kind == 1 else None
    return offsets


def _paeth(left, above, diagonal):
    estimate = left + above - diagonal
    candidates = (left, above, diagonal)
    return min(candidates, key=lambda value: abs(estimate - value))


def _predictor(content, params):
    """Undo the row predictor for Flate-compressed PDF metadata and text streams."""
    if params == 'null':
        return content
    require(isinstance(params, dict), 'invalid_pdf_filter_parameters')
    predictor = params.get('/Predictor', 1)
    require(type(predictor) is int, 'invalid_pdf_predictor')
    if predictor == 1:
        return content
    require(10 <= predictor <= 15, 'unsupported_pdf_predictor')
    columns = params.get('/Columns', 1)
    colors = params.get('/Colors', 1)
    bits = params.get('/BitsPerComponent', 8)
    require(all(type(n) is int and n > 0 for n in (columns, colors, bits)) and bits in (1, 2, 4, 8, 16),
            'invalid_pdf_predictor_parameters')
    stride = (colors * bits + 7) // 8
    width = (columns * colors * bits + 7) // 8
    require(len(content) % (width + 1) == 0, 'invalid_pdf_predictor_row')
    result = bytearray()
    for start in range(0, len(content), width + 1):
        mode = content[start]
        require(mode <= 4, 'invalid_pdf_predictor_filter')
        row = content[start + 1:start + 1 + width]
        if mode == 0:
            result.extend(row)
            continue
        for col, delta in enumerate(row):
            left = result[-stride] if col >= stride else 0
            above = result[-width] if start else 0
            diagonal = result[-width - stride] if start and col >= stride else 0
            if mode == 4:
                base = _paeth(left, above, diagonal)
            else:
                base = (left, above, (left + above) // 2)[mode - 1]
            result.append((delta + base) & 255)
    return bytes(result)


def _decode_filter(method, content, params, limit):
    if method == '/FlateDecode':
        decoder = zlib.decompressobj()
        content = decoder.decompress(content, limit + 1)
        require(decoder.eof and not decoder.unused_data and len(content) <= limit, 'invalid_pdf_deflate')
        return _predictor(content, params)
    require(params in ('null', {}), 'unsupported_pdf_filter_parameters')
    if method == '/ASCII85Decode':
        return a85decode(content.rstrip(), adobe=True)
    if method == '/ASCIIHexDecode':
        return bytes.fromhex(content.rstrip().removesuffix(b'>').decode('ascii'))
    raise ValueError('unsupported_pdf_filter')


class _Document:
    def __init__(self, data):
        self.data = data
        self.objects = {}
        self.containers = {}
        self.visited = set()
        self.remaining = _LIMIT
        self.offsets = {}
        end = re.search(rb'startxref\s+(\d+)\s+%%EOF\s*\Z', data)
        require(end and int(end[1]) < len(data), 'invalid_pdf_xref')
        self.root = self._revisions(int(end[1]))

    def _revisions(self, position):
        """Newest entry wins by object number, including free entries and generation changes."""
        seen = set()
        entries = {}
        root = None
        while True:
            require(type(position) is int and 0 <= position < len(self.data), 'invalid_pdf_xref')
            require(position not in seen, 'cyclic_pdf_xref')
            require(len(seen) < _MAX_REVISIONS, 'pdf_revision_limit')
            seen.add(position)
            current, trailer = self._index(position)
            if root is None:
                root = trailer.get('/Root')
            for number, entry in current.items():
                entries.setdefault(number, entry)
            require(len(entries) <= 200_000, 'pdf_xref_limit')
            if '/Prev' not in trailer:
                break
            position = trailer['/Prev']
        require(isinstance(root, _Ref), 'invalid_pdf_root')
        self.offsets = {_Ref(number, entry[0]): entry[1] for number, entry in entries.items() if entry is not None}
        return root

    def _index(self, position):
        syntax = _Syntax(self.data, position)
        if syntax.read() != 'xref':
            return self._index_stream(position)
        entries, trailer = _xref_table(syntax)
        require(isinstance(trailer, dict), 'invalid_pdf_trailer')
        require('/Encrypt' not in trailer, 'encrypted_pdf')
        if '/XRefStm' in trailer:
            # A hybrid-reference section stores compressed entries in a supplemental stream.
            extra, _ = self._index_stream(trailer['/XRefStm'])
            entries.update(extra)
        return entries, trailer

    def _index_stream(self, position):
        # Read at the declared byte offset without populating the live object cache from a prior revision.
        index = self._indirect(position)
        require(isinstance(index, _Stream) and index.attributes.get('/Type') == '/XRef', 'invalid_pdf_xref')
        trailer = index.attributes
        require('/Encrypt' not in trailer, 'encrypted_pdf')
        return _xref_stream(trailer, self.stream(index)), trailer

    def _unpack(self, ref, location):
        container = location.stream
        if container not in self.containers:
            require(type(self.offsets[container]) is int, 'invalid_pdf_container')
            stream = self.resolve(container)
            require(isinstance(stream, _Stream) and stream.attributes.get('/Type') == '/ObjStm',
                    'invalid_pdf_container')
            data = self.stream(stream)
            count, first = stream.attributes['/N'], stream.attributes['/First']
            require(0 < count <= 200_000 and 0 < first < len(data), 'invalid_pdf_container_header')
            header = _Syntax(data[:first])
            pairs = [(header.read(), header.read()) for _ in range(count)]
            require(not header.skip(), 'invalid_pdf_container_header')
            self.containers[container] = data[first:], pairs
        body, pairs = self.containers[container]
        number, start = pairs[location.index]
        stop = pairs[location.index + 1][1] if location.index + 1 < len(pairs) else len(body)
        require(number == ref.number and 0 <= start < stop <= len(body), 'invalid_pdf_packed_object')
        syntax = _Syntax(body[start:stop])
        value = syntax.read()
        require(not syntax.skip(), 'invalid_pdf_packed_object')
        return value

    def resolve(self, ref):
        if not isinstance(ref, _Ref):
            return ref
        if ref in self.objects:
            return self.objects[ref]
        position = self.offsets[ref]
        value = self._unpack(ref, position) if isinstance(position, _Packed) else self._indirect(position, ref)
        self.objects[ref] = value
        return value

    def _indirect(self, position, ref=None):
        require(type(position) is int and 0 <= position < len(self.data), 'invalid_pdf_offset')
        syntax = _Syntax(self.data, position)
        number, generation, marker = syntax.read(), syntax.read(), syntax.read()
        require(type(number) is int and type(generation) is int and marker == 'obj', 'invalid_pdf_offset')
        require(ref is None or ref == _Ref(number, generation), 'invalid_pdf_offset')
        value = syntax.read()
        marker = syntax.read()
        if marker == 'stream':
            require(isinstance(value, dict), 'invalid_pdf_stream')
            line = re.match(rb'\r\n?|\n', self.data[syntax.pos:syntax.pos + 2])
            require(line, 'invalid_pdf_stream')
            value = _Stream(value, syntax.pos + line.end())
        else:
            require(marker == 'endobj', 'invalid_pdf_object')
        return value

    def stream(self, ref):
        stream = self.resolve(ref)
        require(isinstance(stream, _Stream), 'expected_pdf_stream')
        attributes = stream.attributes
        require(attributes.get('/Subtype') != '/Image' and '/F' not in attributes, 'invalid_content_stream')
        size = self.resolve(attributes['/Length'])
        require(type(size) is int and 0 <= size <= self.remaining, 'invalid_pdf_length')
        end = stream.start + size
        require(self.data.startswith((b'endstream', b'\nendstream', b'\rendstream', b'\r\nendstream'), end),
                'invalid_pdf_stream_end')
        content = self.data[stream.start:end]
        filters = self.resolve(attributes.get('/Filter', []))
        methods = filters if isinstance(filters, list) else [filters]
        params = self.resolve(attributes.get('/DecodeParms', 'null'))
        if params == 'null':
            params = ['null'] * len(methods)
        elif not isinstance(params, list):
            params = [params]
        require(len(params) == len(methods), 'invalid_pdf_filter_parameters')
        for method, options in zip(methods, params):
            content = _decode_filter(self.resolve(method), content, self.resolve(options), self.remaining)
        self.remaining -= max(len(content), size)
        require(self.remaining >= 0, 'pdf_stream_limit')
        return content

    def pages(self, ref, inherited, depth=0):
        require(isinstance(ref, _Ref) and depth < 64 and ref not in self.visited, 'invalid_pdf_page_tree')
        self.visited.add(ref)
        node = self.resolve(ref)
        attrs = inherited | {k: node[k] for k in ('/Resources', '/MediaBox', '/CropBox', '/Rotate') if k in node}
        if node['/Type'] == '/Page':
            yield attrs | node
            return
        require(node['/Type'] == '/Pages', 'invalid_pdf_page_tree')
        count = 0
        for child in self.resolve(node['/Kids']):
            for page in self.pages(child, attrs, depth + 1):
                count += 1
                yield page
        require(count and count == self.resolve(node['/Count']), 'invalid_pdf_page_count')


def _cmap_range(first, last, target, mapping):
    require(type(first) is bytes and type(last) is bytes and 1 <= len(first) == len(last) <= 4, 'invalid_cmap')
    start, stop = int.from_bytes(first, 'big'), int.from_bytes(last, 'big')
    count = stop - start + 1
    require(0 < count <= 65536 and len(mapping) + count <= 131072, 'invalid_cmap_range')
    if isinstance(target, list):
        require(len(target) == count, 'incomplete_cmap_range')
        values = target
    else:
        require(isinstance(target, bytes) and 0 < len(target) <= 256, 'invalid_cmap_value')
        origin = int.from_bytes(target, 'big')
        values = ((origin + i).to_bytes(len(target), 'big') for i in range(count))
    for index, value in enumerate(values, start):
        code = index.to_bytes(len(first), 'big')
        require(code not in mapping and type(value) is bytes and value, 'invalid_cmap_entry')
        mapping[code] = value.decode('utf-16-be')


def _cmap(data):
    """Decode the bfchar and bfrange sections of a ToUnicode CMap."""
    syntax = _Syntax(data)
    mapping = {}
    previous = None
    while syntax.skip():
        word = syntax.read()
        if word in ('beginbfchar', 'beginbfrange'):
            require(type(previous) is int and 0 <= previous <= 65536, 'invalid_cmap_count')
            for _ in range(previous):
                first = syntax.read()
                last = syntax.read() if word == 'beginbfrange' else first
                _cmap_range(first, last, syntax.read(), mapping)
            require(syntax.read() == word.replace('begin', 'end'), 'invalid_cmap_end')
        previous = word
    require(mapping, 'missing_unicode_mapping')
    return mapping, sorted({len(key) for key in mapping})


def _decode(data, font):
    if isinstance(font, tuple):
        mapping, widths = font
        result = []
        position = 0
        while position < len(data):
            for size in widths:
                code = data[position:position + size]
                if code in mapping:
                    result.append(mapping[code])
                    position += size
                    break
            else:
                raise ValueError('unmapped_pdf_character')
        return ''.join(result)
    if data.startswith((b'\xfe\xff', b'\xff\xfe')):
        return data.decode('utf-16')
    if data.startswith(b'\xef\xbb\xbf'):
        return data.decode('utf-8-sig')
    codecs = {'/WinAnsiEncoding': 'cp1252', '/MacRomanEncoding': 'mac_roman',
              '/UniGB-UCS2-H': 'utf-16-be', '/UniGB-UTF16-H': 'utf-16-be',
              '/GBK-EUC-H': 'gbk', '/GB-EUC-H': 'gb2312', '/GBK2K-H': 'gb18030',
              '/StandardEncoding': 'ascii', None: 'utf-8'}
    require(isinstance(font, (str, type(None))) and font in codecs, 'unsupported_pdf_encoding')
    return data.decode(codecs[font])


_IDENTITY = (1, 0, 0, 1, 0, 0)
_SHOW = ('Tj', 'TJ', "'", '"')


def _text_parts(parts, font):
    """Insert one word gap only between decoded runs with no explicit whitespace at either edge."""
    fragments = []
    adjustment = 0
    for part in parts:
        if type(part) in (int, float):
            require(isfinite(part), 'invalid_pdf_text_adjustment')
            adjustment += part
            continue
        require(isinstance(part, bytes), 'invalid_pdf_text')
        value = _decode(part, font)
        if not value:
            continue
        if adjustment <= _WORD_GAP and fragments and not fragments[-1][-1].isspace() and not value[0].isspace():
            fragments.append(' ')
        fragments.append(value)
        adjustment = 0
    return ''.join(fragments)


def _numbers(args, count):
    require(len(args) == count and all(type(n) in (int, float) and isfinite(n) for n in args),
            'invalid_pdf_coordinates')
    return args


def _compose(first, second):
    """Apply the first affine transformation followed by the second."""
    a, b, c, d, e, f = _numbers(first, 6)
    g, h, i, j, k, l = _numbers(second, 6)
    return (a*g + b*i, a*h + b*j, c*g + d*i, c*h + d*j, e*g + f*i + k, e*h + f*j + l)


def _line_position(operator, args, matrix, leading):
    if operator == 'BT':
        require(matrix is None and not args, 'invalid_pdf_text_begin')
        return _IDENTITY, leading
    require(matrix is not None, 'missing_pdf_text_begin')
    if operator == 'ET':
        require(not args, 'invalid_pdf_text_end')
        return None, leading
    if operator == 'Tm':
        return _numbers(args, 6), leading
    if operator == 'T*':
        require(not args, 'invalid_pdf_line_break')
    dx, dy = _numbers(args, 2) if operator in ('Td', 'TD') else (0, -leading)
    if operator == 'TD':
        leading = -dy
    return _compose((1, 0, 0, 1, dx, dy), matrix), leading


def _operators(content):
    syntax = _Syntax(content)
    args = []
    while syntax.skip():
        item = syntax.read()
        if isinstance(item, str) and not item.startswith('/'):
            if item == 'BI':
                while syntax.read() != 'ID':
                    pass
                end = re.search(rb'\sEI(?=\s|$)', content[syntax.pos:])
                require(end, 'unterminated_inline_image')
                syntax.pos += end.end()
            yield item, args
            args = []
        else:
            args.append(item)
    require(not args, 'incomplete_pdf_operation')


class _Page:
    def __init__(self, doc, page, number):
        self.doc = doc
        self.number = number
        self.cells = []
        self.text_ops = self.image_ops = 0
        rotation = doc.resolve(page.get('/Rotate', 0))
        require(type(rotation) is int and rotation % 90 == 0, 'unsupported_page_rotation')
        self.rotation = rotation % 360
        box = doc.resolve(page.get('/CropBox', page['/MediaBox']))
        self.box = _numbers([float(doc.resolve(x)) for x in box], 4)
        require(self.box[0] < self.box[2] and self.box[1] < self.box[3], 'invalid_pdf_box')
        refs = doc.resolve(page.get('/Contents', []))
        streams = refs if isinstance(refs, list) else [refs]
        if refs == 'null':
            streams = []
        data = b'\n'.join(doc.stream(stream) for stream in streams)
        self._read(data, doc.resolve(page.get('/Resources', {})), _IDENTITY, 0)

    def _position(self, text, matrix, rise):
        _, _, c, d, x, y = _compose(text, matrix)
        x += c * rise
        y += d * rise
        left, bottom, right, top = self.box
        return {0: (x - left, top - y), 90: (y - bottom, x - left),
                180: (right - x, y - bottom), 270: (top - y, right - x)}[self.rotation]

    def _font(self, resources, name):
        fonts = self.doc.resolve(resources.get('/Font', {}))
        font = self.doc.resolve(fonts[name])
        if '/ToUnicode' in font:
            return _cmap(self.doc.stream(font['/ToUnicode']))
        return self.doc.resolve(font.get('/Encoding'))

    def _object(self, name, resources, matrix, depth):
        objects = self.doc.resolve(resources['/XObject'])
        obj = self.doc.resolve(objects[name])
        require(isinstance(obj, _Stream), 'invalid_pdf_xobject')
        attrs = obj.attributes
        if attrs['/Subtype'] == '/Image':
            self.image_ops += 1
            return
        require(attrs['/Subtype'] == '/Form' and depth < 16, 'unsupported_pdf_xobject')
        transform = self.doc.resolve(attrs.get('/Matrix', _IDENTITY))
        local = self.doc.resolve(attrs.get('/Resources', resources))
        self._read(self.doc.stream(obj), local, _compose(transform, matrix), depth + 1)

    def _show(self, operator, args, font):
        self.text_ops += 1
        require(len(args) == (3 if operator == '"' else 1), 'invalid_pdf_text_operation')
        if operator == '"':
            _numbers(args[:2], 2)
        parts = args[-1] if operator == 'TJ' else [args[-1]]
        require(type(parts) is list and (operator == 'TJ' or isinstance(args[-1], bytes)), 'invalid_pdf_text')
        return _text_parts(parts, font)

    def _read(self, data, resources, matrix, depth):
        text = None
        font = None
        leading = rise = 0
        stack, fragments = [], []
        fonts = {}
        for op, args in _operators(data):
            if op in ('ET', 'Tm', 'Td', 'TD', 'T*', "'", '"', 'Ts', 'cm', 'Q', 'Do') and fragments:
                value = ''.join(fragments)
                if value and not value.isspace():
                    self.cells.append(PositionedCell(self.number, *self._position(text, matrix, rise), value))
                fragments.clear()
            if op == 'q':
                stack.append((matrix, font, leading, rise))
            elif op == 'Q':
                matrix, font, leading, rise = stack.pop()
            elif op == 'cm':
                matrix = _compose(args, matrix)
            elif op == 'Do':
                self._object(args[0], resources, matrix, depth)
            elif op == 'BI':
                self.image_ops += 1
            elif op == 'Tf':
                name, size = args
                _numbers((size,), 1)
                if name not in fonts:
                    fonts[name] = self._font(resources, name)
                font = fonts[name]
            elif op == 'Ts':
                rise, = _numbers(args, 1)
            elif op == 'TL':
                leading, = _numbers(args, 1)
            elif op in ('BT', 'ET', 'Tm', 'Td', 'TD', 'T*', "'", '"'):
                text, leading = _line_position(op, args, text, leading)
            if op in _SHOW:
                require(text is not None, 'missing_pdf_text_begin')
                fragments.append(self._show(op, args, font))
        require(text is None and not stack, 'incomplete_pdf_content')

    def report(self):
        return PdfPageReport(self.number, tuple(self.cells), self.text_ops, self.image_ops, bool(self.cells))


def extract_pdf_pages(data: bytes) -> tuple[PdfPageReport, ...]:
    """Return one report per page, including empty, whitespace-only and scanned pages."""
    require(type(data) is bytes and len(data) <= _LIMIT and re.match(rb'%PDF-[12]\.[0-9]\b', data), 'invalid_pdf')
    try:
        doc = _Document(data)
        catalog = doc.resolve(doc.root)
        require(catalog['/Type'] == '/Catalog', 'invalid_pdf_catalog')
        pages = doc.pages(catalog['/Pages'], {})
        return tuple(_Page(doc, page, number).report() for number, page in enumerate(pages, 1))
    except (AttributeError, KeyError, IndexError, TypeError, OverflowError, zlib.error) as error:
        raise ValueError('invalid_pdf_text_layer') from error


def text_layer(data: bytes) -> tuple[PositionedCell, ...]:
    """Retain all decoded characters in nonblank runs and mark explicit TJ word gaps."""
    return tuple(cell for page in extract_pdf_pages(data) for cell in page.cells)

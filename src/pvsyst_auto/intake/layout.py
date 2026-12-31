"""Cite closed planar UTF-8 DXF rings. Do not infer a site, layout or roof authority."""

from dataclasses import dataclass
from io import StringIO
import json
import math
import re
from unicodedata import category

from ..domain import require


_ANNOTATIONS = frozenset({'TEXT', 'MTEXT', 'DIMENSION', 'LINE', 'CIRCLE', 'LEADER', 'MULTILEADER'})
IGNORED_ENTITY = 'ignored_dxf_entity'
METRES = {1: 0.0254, 2: 0.3048, 3: 1609.344, 4: 0.001, 5: 0.01, 6: 1.0, 7: 1000.0,
          8: 1e-6, 9: 0.0000254, 10: 0.9144, 14: 0.1}


@dataclass(frozen=True, slots=True)
class DxfRing:
    layer: str
    vertices_m: tuple[tuple[float, float], ...]
    area_m2: float
    locator: str


@dataclass(frozen=True, slots=True)
class DxfExtraction:
    """Each issue is a (code, entity locator) pair in source order."""

    unit_scale_m: float
    rings: tuple[DxfRing, ...]
    issues: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _Citation:
    text: str
    locator: str


@dataclass(frozen=True, slots=True)
class Group:
    code: int
    value: str
    line: int


def _digits(value):
    return value.isascii() and value.isdecimal()


def groups(lines):
    require(len(lines) % 2 == 0, 'truncated_dxf_group')
    result = []
    for index in range(0, len(lines), 2):
        code = lines[index].strip(' \t\r\n')
        require(_digits(code), f'invalid_dxf_code at line:{index + 1}')
        kind = int(code)
        value = lines[index + 1].rstrip('\r\n')
        result.append(Group(kind, value if kind == 8 else value.strip(' \t'), index + 1))
    return result


def sections(items):
    require(items and items[-1].code == 0 and items[-1].value == 'EOF', 'missing_dxf_eof')
    active = None
    body = {}
    for index, item in enumerate(items):
        if item.code == 0 and item.value == 'SECTION':
            require(not active and index + 1 < len(items), 'invalid_dxf_section')
            name = items[index + 1]
            require(name.code == 2 and name.value and name.value not in body, 'ambiguous_dxf_section')
            active = name.value
            body[active] = []
        elif item.code == 0 and item.value == 'ENDSEC':
            require(active, 'invalid_dxf_endsec')
            active = None
        elif item.code == 0 and item.value == 'EOF':
            require(index == len(items) - 1, 'invalid_dxf_eof')
        elif active:
            body[active].append(item)
        else:
            require(item.code == 999, 'invalid_dxf_section')
    require(not active and 'ENTITIES' in body, 'missing_or_incomplete_entities')
    return body


def units(header):
    indexes = [index for index, item in enumerate(header) if item.code == 9 and item.value == '$INSUNITS']
    require(len(indexes) == 1 and indexes[0] + 1 < len(header), 'missing_or_ambiguous_dxf_units')
    group = header[indexes[0] + 1]
    require(group.code == 70 and _digits(group.value), 'invalid_dxf_units')
    factor = METRES.get(int(group.value))
    require(factor, 'unsupported_dxf_units')
    return factor, _Citation(f'$INSUNITS={group.value}', f'line:{group.line + 1}')


def entities(items):
    start = None
    for index, item in enumerate(items):
        if item.code != 0:
            continue
        if start is not None and items[start].value == 'POLYLINE' and item.value in ('VERTEX', 'SEQEND'):
            continue
        if start is not None:
            yield items[start:index]
        start = index
    if start is not None:
        yield items[start:]


def single(items, code):
    found = [item.value for item in items if item.code == code]
    require(len(found) == 1 and found[0], f'missing_or_duplicate_dxf_group:{code}')
    return found[0]


def coordinate(raw, scale):
    require(re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', raw),
            'invalid_coordinate')
    value = float(raw) * scale
    if not value:
        require(not re.search(r'[1-9]', raw.lower().partition('e')[0]), 'invalid_coordinate')
    require(math.isfinite(value) and abs(value) <= 1e12, 'invalid_coordinate')
    return value if value else 0.0


def vertices(items, scale):
    for item in items:
        if item.code in (30, 38, 42, 210, 220, 230):
            require(coordinate(item.value, 1) == (1 if item.code == 230 else 0), 'nonplanar_or_curved_dxf')
    if items[0].value == 'LWPOLYLINE':
        pairs = [item for item in items if item.code in (10, 20)]
        count = single(items, 90)
        require(_digits(count) and len(pairs) == 2 * int(count),
                'dxf_vertex_count_mismatch')
        for horizontal, vertical in zip(pairs[::2], pairs[1::2]):
            require((horizontal.code, vertical.code) == (10, 20), 'invalid_dxf_vertex')
            yield coordinate(horizontal.value, scale), coordinate(vertical.value, scale)
        return
    offsets = [index for index, item in enumerate(items) if item.code == 0]
    require(items[offsets[-1]].value == 'SEQEND', 'missing_dxf_seqend')
    for start, end in zip(offsets[1:], offsets[2:]):
        vertex = items[start:end]
        require(vertex[0].value == 'VERTEX', 'invalid_dxf_vertex')
        require(all(item.value == '0' for item in vertex if item.code == 70), 'nonplanar_or_curved_dxf')
        yield coordinate(single(vertex, 10), scale), coordinate(single(vertex, 20), scale)


def turn(first, second, third):
    return ((second[0] - first[0]) * (third[1] - first[1])
            - (second[1] - first[1]) * (third[0] - first[0]))


def intersect(first, second, third, fourth):
    for axis in (0, 1):
        low, high = sorted((first[axis], second[axis]))
        start, end = sorted((third[axis], fourth[axis]))
        if end < low or high < start:
            return False
    return (turn(first, second, third) * turn(first, second, fourth) <= 0
            and turn(third, fourth, first) * turn(third, fourth, second) <= 0)


def validate_ring(points):
    if points and points[0] == points[-1]:
        points.pop()
    require(3 <= len(points) <= 2048 and len(set(points)) == len(points), 'invalid_dxf_ring')
    edges = list(zip(points, points[1:] + points[:1]))
    for index, edge in enumerate(edges):
        for other in edges[index + 2:]:
            if index == 0 and other == edges[-1]:
                continue
            require(not intersect(*edge, *other), 'self_intersecting_dxf_ring')
    area = abs(math.fsum(turn(points[0], *edge) for edge in edges)) / 2
    require(area, 'degenerate_dxf_ring')
    return area


def _ring(entity, scale, locator):
    require(entity[0].value in ('LWPOLYLINE', 'POLYLINE'), 'unsupported_dxf_entity')
    stop = next((index for index, item in enumerate(entity[1:], 1) if item.code == 0), len(entity))
    layer = single(entity[:stop], 8)
    require(layer.strip(), 'missing_plane_layer')
    for group in entity:
        if group.code == 8:
            require(all(category(ch) not in {'Cc', 'Cf', 'Zl', 'Zp'} for ch in group.value), 'invalid_dxf_layer')
    flags = single(entity[:stop], 70)
    require(_digits(flags) and int(flags) in (1, 129), 'open_or_nonplanar_dxf')
    points = list(vertices(entity, scale))
    area = validate_ring(points)
    if layer.strip() == '0':
        return None
    return DxfRing(layer, tuple(points), area, locator)


def _drawing(text):
    require(type(text) is str and '\0' not in text, 'expected_utf8_dxf')
    text = text.removeprefix('\ufeff')
    require(not text.startswith('AutoCAD Binary DXF'), 'binary_dxf')
    try:
        text.encode('utf-8')
    except UnicodeEncodeError as error:
        raise ValueError('expected_utf8_dxf') from error
    # Only CR, LF and CRLF delimit DXF groups. Keep Unicode separators in the value for validation.
    lines = StringIO(text, newline='').readlines()
    body = sections(groups(lines))
    scale, unit = units(body.get('HEADER', ()))
    citations = {}
    rings, issues = [], []
    for entity in entities(body['ENTITIES']):
        first, end = entity[0], entity[-1].line + 1
        locator = f'line:{first.line}-{end}:{first.value}'
        citations[locator] = ''.join(lines[first.line - 1:end]).rstrip('\r\n')
        try:
            ring = None if first.value in _ANNOTATIONS else _ring(entity, scale, locator)
            if ring is None:
                issues.append((IGNORED_ENTITY, locator))
            else:
                rings.append(ring)
        except ValueError as error:
            issues.append((str(error), locator))
    return DxfExtraction(scale, tuple(rings), tuple(issues)), unit, citations


def extract_dxf(text: str) -> DxfExtraction:
    """Reject invalid drawing structure or units. Report rejected entities individually."""
    drawing, _, _ = _drawing(text)
    return drawing


def geometry(book, text):
    """Cite the original entity and explicit units for the domain's text-valued geometry field."""
    drawing, unit, citations = _drawing(text)
    for ring in drawing.rings:
        locator = f'{ring.locator} | {unit.locator}={unit.text}'
        token = _Citation(citations[ring.locator], locator)
        normalized = json.dumps({'unit': 'm', 'vertices': ring.vertices_m}, separators=(',', ':'))
        book.add(token, 'geometry', normalized, 'declared', 'plane', ring.layer)
    for code, locator in drawing.issues:
        book.issue(_Citation(citations[locator], locator), code)

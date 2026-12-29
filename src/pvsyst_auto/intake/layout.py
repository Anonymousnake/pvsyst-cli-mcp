"""Cite closed planar ASCII DXF rings. Do not infer a site, layout or roof authority."""

from dataclasses import dataclass
import json
import math

from ..domain import require
from .tokens import Token, cited


METRES = {1: 0.0254, 2: 0.3048, 3: 1609.344, 4: 0.001, 5: 0.01, 6: 1.0, 7: 1000.0,
          8: 1e-6, 9: 0.0000254, 10: 0.9144, 14: 0.1}


@dataclass(frozen=True, slots=True)
class Group:
    code: int
    value: str
    line: int


def groups(lines):
    require(len(lines) % 2 == 0, 'truncated_dxf_group')
    result = []
    for index in range(0, len(lines), 2):
        code = lines[index].strip()
        require(code.isdecimal(), f'invalid_dxf_code at line:{index + 1}')
        result.append(Group(int(code), lines[index + 1].strip(), index + 1))
    return result


def sections(items):
    active = None
    body = {}
    for index, item in enumerate(items):
        if item.code == 0 and item.value == 'SECTION':
            require(not active and index + 1 < len(items), 'invalid_dxf_section')
            name = items[index + 1]
            require(name.code == 2 and name.value not in body, 'ambiguous_dxf_section')
            active = name.value
            body[active] = []
        elif item.code == 0 and item.value == 'ENDSEC':
            require(active, 'invalid_dxf_endsec')
            active = None
        elif active:
            body[active].append(item)
    require(not active and 'ENTITIES' in body, 'missing_or_incomplete_entities')
    return body


def units(header):
    indexes = [index for index, item in enumerate(header) if item.code == 9 and item.value == '$INSUNITS']
    require(len(indexes) == 1 and indexes[0] + 1 < len(header), 'missing_or_ambiguous_dxf_units')
    group = header[indexes[0] + 1]
    require(group.code == 70 and group.value.isdecimal(), 'invalid_dxf_units')
    factor = METRES.get(int(group.value))
    require(factor, 'unsupported_dxf_units')
    return factor, Token(f'$INSUNITS={group.value}', f'line:{group.line + 1}')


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
    try:
        value = float(raw) * scale
    except ValueError as error:
        raise ValueError('invalid_coordinate') from error
    require(math.isfinite(value) and abs(value) <= 1e12, 'invalid_coordinate')
    return value if value else 0.0


def vertices(items, scale):
    for item in items:
        if item.code in (30, 38, 42, 210, 220, 230):
            require(coordinate(item.value, 1) == (1 if item.code == 230 else 0), 'nonplanar_or_curved_dxf')
    if items[0].value == 'LWPOLYLINE':
        pairs = [item for item in items if item.code in (10, 20)]
        require(single(items, 90).isdecimal() and len(pairs) == 2 * int(single(items, 90)),
                'dxf_vertex_count_mismatch')
        for horizontal, vertical in zip(pairs[::2], pairs[1::2]):
            require((horizontal.code, vertical.code) == (10, 20), 'invalid_dxf_vertex')
            yield coordinate(horizontal.value, scale), coordinate(vertical.value, scale)
        return
    offsets = [index for index, item in enumerate(items) if item.code == 0]
    require(items[offsets[-1]].value == 'SEQEND', 'missing_dxf_seqend')
    for start, end in zip(offsets[1:], offsets[2:]):
        vertex = items[start:end]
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
    area = math.fsum(turn(points[0], *edge) for edge in edges)
    require(area, 'degenerate_dxf_ring')
    for index, edge in enumerate(edges):
        for other in edges[index + 2:]:
            if index == 0 and other == edges[-1]:
                continue
            require(not intersect(*edge, *other), 'self_intersecting_dxf_ring')


def geometry(book, text):
    lines = text.splitlines(keepends=True)
    body = sections(groups(lines))
    scale, unit = units(body.get('HEADER', ()))
    for entity in entities(body['ENTITIES']):
        first, end = entity[0], entity[-1].line + 1
        locator = f'line:{first.line}-{end}:{first.value}'
        token = Token(''.join(lines[first.line - 1:end]).rstrip('\r\n'), locator)
        if first.value not in ('LWPOLYLINE', 'POLYLINE'):
            book.issue(token, 'unsupported_dxf_entity')
            continue
        try:
            stop = next((index for index, item in enumerate(entity[1:], 1) if item.code == 0), len(entity))
            layer = single(entity[:stop], 8)
            require(layer != '0', 'missing_plane_layer')
            flags = single(entity[:stop], 70)
            require(flags.isdecimal() and int(flags) in (1, 129), 'open_or_nonplanar_dxf')
            points = list(vertices(entity, scale))
            validate_ring(points)
            normalized = json.dumps({'unit': 'm', 'vertices': points}, separators=(',', ':'))
            book.add(cited(token, unit), 'geometry', normalized, 'declared', 'plane', layer)
        except ValueError as error:
            book.issue(token, str(error))

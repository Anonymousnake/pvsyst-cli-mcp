"""Extract row evidence without joining registers, inventing totals or solving wiring."""

from dataclasses import replace
import json
import re

from ..domain import require
from .equipment import Axes, CONDITIONS, TEST, label, observe
from .tokens import Token, cited


MODELS = ('model', 'model number', 'model column', 'order code', 'article', 'offered model', 'offer')
STRINGS = ('string', 'string id', 'string tag', 'run', 'run id', 'home run', 'homerun', 'home run id', 'circuit')
PLANES = ('plane', 'plane id', 'roof plane', 'roof id')
TRACKERS = ('mppt', 'mppt id', 'tracker', 'tracker id')
ROLES = {'module': 'module', 'pv module': 'module', 'inverter': 'inverter',
         'string inverter': 'inverter', 'converter': 'inverter'}
CONTEXT = {*MODELS, *STRINGS, *PLANES, *TRACKERS, 'condition', 'unit', 'units', 'period', 'band',
           'role', 'item', 'equipment type', 'type', 'manufacturer', 'maker', 'device', 'terminal',
           'inverter id', 'input', 'port', 'terminal id', 'inverter tag', 'state', 'quantity scope',
           'quantity', 'qty', 'modules', 'module count', 'frames', 'basis', 'notes', 'status', 'test condition',
           'scope', 'applicability', 'permit id', 'offer id', 'permit', 'reference'}


def one(row, names):
    found = [row[name] for name in names if name in row and row[name].value]
    require(len(found) <= 1, 'ambiguous_axis')
    return found[0] if found else None


def row_axes(row, kind):
    item = one(row, ('role', 'item', 'equipment type', 'type'))
    role = ROLES.get(item.key, 'unknown') if item else ''
    model = one(row, MODELS)
    if model and item:
        model = cited(model, item)
    condition = one(row, ('condition', 'test condition'))
    for name in ('basis', 'notes'):
        basis = row.get(name)
        if basis and TEST.search(basis.value):
            require(basis.key in CONDITIONS, 'unsupported_condition')
            require(not condition or CONDITIONS.get(condition.key) == CONDITIONS[basis.key], 'ambiguous_condition')
            condition = cited(basis, condition)
    if 'state' in row and row['state'].key == 'installed' and not condition:
        condition = row['state']
    if not condition and kind == 'homeruns':
        condition = Token('installed', 'register:homeruns')
    return Axes(model, condition, role, one(row, PLANES), one(row, STRINGS), one(row, TRACKERS),
                one(row, ('unit', 'units')), one(row, ('period', 'band', 'tou')),
                row.get('scope'), row.get('applicability'))


def endpoint(book, run, device, tracker, terminal, proof):
    values = (run, device, tracker, terminal)
    require(all(token and token.value for token in values), 'incomplete_termination')
    require(all(re.fullmatch(r'[\w.-]+', token.value) for token in values), 'ambiguous_termination')
    link = json.dumps([token.value for token in values], separators=(',', ':'))
    token = cited(proof, *values)
    book.add(token, 'installed_wiring', link, 'installed', 'project', book.project, run.value)


def wiring(book, row, axes, headers):
    if axes.condition and axes.condition.key != 'installed':
        book.issue(axes.condition, 'unconfirmed_installed_wiring')
        return
    device = one(row, ('device', 'inverter', 'inverter id', 'inverter tag', 'position'))
    terminal = one(row, ('terminal', 'terminal id', 'input', 'port'))
    if axes.string and (device or axes.tracker or terminal):
        endpoint(book, axes.string, device, axes.tracker, terminal, axes.string)
    for head in headers:
        token = row[head.key]
        match = re.fullmatch(r'(?:mppt|tracker)\s+(\S+)\s*\(\s*([^,]+),\s*([^)]+)\)', head.value, re.I)
        if not match:
            continue
        runs = token.value.split(',')
        require(len(runs) == 2 and match[2].strip().casefold() != match[3].strip().casefold(), 'ambiguous_termination')
        for run, port in zip(runs, (match[2], match[3])):
            endpoint(book, token.part(run.strip()), device, token.part(match[1]), token.part(port), token)


def setout(book, row, axes):
    line = row['line']
    require(line.value, 'missing_line')
    require(not axes.condition or axes.condition.key == 'installed', 'unconfirmed_installed_setout')
    condition = axes.condition or Token('installed', 'register:roof:setout')
    for side in ('west', 'east'):
        count = row.get(f'{side} frames')
        circuit = row.get(f'{side} circuit')
        if count:
            local = Axes(string=circuit, condition=condition)
            observe(book, line.part('frames per run'), cited(count, line), local)
    for name in ('total frames', 'line frames', 'line total frames'):
        if name in row:
            book.issue(row[name], 'line_total_not_project_total')
    if 'west x m' in row or 'low y m' in row:
        book.issue(line, 'line_origin_not_plane_geometry')


def quantity(book, row, axes, count):
    basis = row.get('quantity scope')
    scope = basis.key if basis else ''
    if scope in ('project total', 'total', 'project') and axes.role in ('', 'module'):
        name = 'total modules'
    elif scope in ('per string', 'per run') or (not scope and axes.string and not axes.plane):
        name = 'modules per string'
    elif scope == 'per plane' or (not scope and axes.plane and not axes.string):
        name = 'modules per plane'
    else:
        book.issue(count, 'ambiguous_quantity_scope')
        return
    observe(book, count.part(name), cited(count, basis), axes)


def identity(book, row, axes):
    if axes.model and axes.role:
        condition = axes.condition if axes.condition and axes.condition.key in ('declared', 'installed') else None
        observe(book, axes.model.part('equipment'), axes.model, Axes(role=axes.role, condition=condition))
    if not axes.model:
        candidates = [(name, value) for name, value in row.items()
                      if name in ('module model', 'inverter model', 'module code', 'inverter code')]
        if len(candidates) == 1:
            name, model = candidates[0]
            return replace(axes, model=model, role=name.split()[0])
    return axes


def read_columns(book, row, headers, kind, axes):
    if kind == 'roof' and 'line' in row:
        setout(book, row, axes)
    for name, token in row.items():
        if name in ('quantity', 'qty', 'modules', 'module count', 'frames') and token.value:
            quantity(book, row, axes, token)
    reference = one(row, ('permit id', 'offer id', 'reference'))
    for head in headers:
        if head.key in CONTEXT or head.key == 'inverter' and (axes.string or kind == 'homeruns'):
            continue
        item = label(head.value)
        if item and row[head.key].value:
            local = Axes() if item.field == 'equipment' else axes
            observe(book, head, cited(row[head.key], reference), local)
    if kind in ('homeruns', 'roof'):
        wiring(book, row, axes, headers)


def register(book, headers, values, kind):
    names = [head.key for head in headers]
    require(len(names) == len(set(names)) and all(names), 'ambiguous_headers')
    require(len(headers) == len(values), 'incomplete_row')
    row = {head.key: cited(value, head) for head, value in zip(headers, values)}
    for name in ('state', 'status'):
        if name in row and row[name].key not in ('installed', 'accepted', 'in service', 'active', 'approved'):
            book.issue(row[name], 'unconfirmed_register_state')
            return
    axes = identity(book, row, row_axes(row, kind))
    if 'value' in row:
        heading = one(row, ('field', 'label', 'parameter', 'property', 'key', 'quantity'))
        require(heading, 'missing_field')
        observe(book, heading, row['value'], axes)
        return
    read_columns(book, row, headers, kind, axes)

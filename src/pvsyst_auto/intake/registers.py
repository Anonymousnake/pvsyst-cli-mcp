"""Extract register evidence and check cited lead destinations without solving wiring."""

from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re

from ..domain import require
from .equipment import Axes, CONDITIONS, TEST, label, observe
from .text import records, test_condition
from .tokens import Token, cited, scaled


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
    if condition:
        condition = test_condition(condition)
    state = one(row, ('state', 'status'))
    for name in ('basis', 'notes'):
        basis = row.get(name)
        if basis and TEST.search(basis.value):
            require(basis.key in CONDITIONS, 'unsupported_condition')
            require(not condition or CONDITIONS.get(condition.key) == CONDITIONS[basis.key], 'ambiguous_condition')
            condition = cited(basis, condition)
    if state and not condition:
        condition = state if state.key == 'installed' else cited(Token('declared', state.locator), state)
    if not condition and kind == 'homeruns' and not state:
        condition = Token('installed', 'register:homeruns')
    plane, string, tracker = (one(row, PLANES), one(row, STRINGS), one(row, TRACKERS))
    if state:
        model, plane, string, tracker = tuple(cited(token, state) if token else None
                                              for token in (model, plane, string, tracker))
    return Axes(model, condition, role, plane, string, tracker,
                one(row, ('unit', 'units')), one(row, ('period', 'band', 'tou')),
                row.get('scope'), row.get('applicability'), state.key if state else '')


def endpoint(book, run, device, tracker, terminal, proof):
    values = (run, device, tracker, terminal)
    require(all(token and token.value for token in values), 'incomplete_termination')
    require(all(re.fullmatch(r'[\w.-]+', token.value) for token in values), 'ambiguous_termination')
    link = json.dumps([token.value for token in values], separators=(',', ':'))
    token = cited(proof, *values)
    book.add(token, 'installed_wiring', link, 'installed', 'project', book.project, run.value)


def wiring(book, row, axes, headers):
    if axes.string and axes.string.value and axes.state in ('energized', 'disconnected', 'locked open'):
        state = one(row, ('state', 'status'))
        value = 'energized' if axes.state == 'energized' else 'disconnected'
        book.add(cited(state, axes.string), 'string_state', value, 'declared', 'string', axes.string.value)
        return
    if axes.state and axes.state != 'installed':
        book.issue(axes.string or axes.model or headers[0], f'{axes.state}_wiring_not_installed')
        return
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


def _observe_register(book, heading, value, axes, legends):
    item = label(heading.value)
    if item and legends and legends.fields and item.field != 'equipment':
        try:
            unit = legends.resolve(item, axes.condition, axes.unit)
        except ValueError as error:
            book.issue(value, str(error))
            return
        axes = replace(axes, unit=unit)
    observe(book, heading, value, axes)


def read_columns(book, row, headers, kind, axes, legends=None):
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
            local = axes
            value = cited(row[head.key], reference)
            if item.field == 'equipment':
                state = one(row, ('state', 'status'))
                local = Axes(condition=state if state and state.key == 'installed' else None)
                value = cited(value, state)
            _observe_register(book, head, value, local, legends)
    if kind in ('homeruns', 'roof'):
        wiring(book, row, axes, headers)


def _unconfirmed(book, row, state):
    book.issue(state, 'unconfirmed_register_state')
    for name in ('module model', 'module code', 'inverter model', 'inverter code'):
        if name in row and row[name].value:
            observe(book, row[name].part(name), cited(row[name], state))
    model = one(row, MODELS)
    role = one(row, ('role', 'item', 'equipment type', 'type'))
    if model and role and role.key in ROLES:
        observe(book, model.part('equipment'), cited(model, role, state), Axes(role=ROLES[role.key]))


def register(book, headers, values, kind, legends=None):
    names = [head.key for head in headers]
    require(len(names) == len(set(names)) and all(names), 'ambiguous_headers')
    require(len(headers) == len(values), 'incomplete_row')
    row = {head.key: cited(value, head) for head, value in zip(headers, values)}
    states = [row[name] for name in ('state', 'status') if name in row]
    require(len(states) <= 1, 'ambiguous_axis')
    if states:
        state = states[0]
        known = ('installed', 'energized', 'required', 'disconnected', 'locked open',
                 'accepted', 'in service', 'active', 'approved')
        condition = one(row, ('condition', 'test condition'))
        if state.key not in known or (condition and condition.key == 'installed' and state.key != 'installed'):
            _unconfirmed(book, row, state)
            return
    axes = identity(book, row, row_axes(row, kind))
    if 'value' in row:
        heading = one(row, ('field', 'label', 'parameter', 'property', 'key', 'quantity'))
        require(heading, 'missing_field')
        _observe_register(book, heading, row['value'], axes, legends)
        return
    read_columns(book, row, headers, kind, axes, legends)


def _named_rows(rows, required):
    headers = rows[0] if rows else ()
    names = tuple(token.key.replace('mm²', 'mm2') for token in headers)
    require(set(required) <= set(names) and len(names) == len(set(names)) and all(names), 'ambiguous_headers')
    require(len(rows) > 1, 'missing_register_rows')
    for row in rows[1:]:
        require(len(row) == len(headers), f'incomplete_row at {row[0].locator}')
        yield {name: cited(value, head) for name, value, head in zip(names, row, headers)}


@dataclass(frozen=True, slots=True)
class Lead:
    source_sha256: str
    locator: str
    circuit_ref: str
    destination: str
    positive_m: float
    negative_m: float
    metal: str
    area_mm2: float
    loop20_ohm: float
    loop55_ohm: float
    string_id: str | None
    home_runs_sha256: str | None


def _register_rows(data):
    require(type(data) is bytes and b'\0' not in data, 'expected_register_bytes')
    return tuple(records(data.decode('utf-8-sig')))


def _destinations(home_runs):
    endpoints = {}
    occupied = set()
    columns = ('inverter id', 'mppt', 'terminal')
    for row in _named_rows(_register_rows(home_runs), ('string id', *columns)):
        run = row['string id']
        destination = '/'.join(row[name].value for name in columns)
        require(run.value not in endpoints and destination not in occupied, 'duplicate_termination')
        endpoints[run.value] = cited(run, *(row[name] for name in columns)), destination
        occupied.add(destination)
    return endpoints


def _lead_number(token):
    require(re.fullmatch(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', token.value), 'invalid_lead_number')
    result = scaled(token.value, '1')
    require(result > 0, 'invalid_lead_number')
    return result


def _lead_rows(rows, digest, home_runs=None):
    endpoints = _destinations(home_runs) if home_runs is not None else None
    home_digest = sha256(home_runs).hexdigest() if home_runs is not None else None
    required = ('circuit ref', 'destination', 'positive m', 'negative m', 'metal', 'area mm2', 'loop20 ohm', 'loop55 ohm')
    circuits, destinations = set(), set()
    for row in _named_rows(rows, required):
        circuit, destination = row['circuit ref'], row['destination'].value
        require(re.fullmatch(r'[\w.-]+', circuit.value) and re.fullmatch(r'[\w.-]+/[\w.-]+/[\w.-]+', destination),
                'ambiguous_lead_identity')
        require(circuit.value not in circuits and destination not in destinations, 'duplicate_lead')
        circuits.add(circuit.value)
        destinations.add(destination)
        run = row.get('string id')
        require(run is None or run.value == circuit.value, 'lead_string_mismatch')
        if endpoints is not None:
            require(circuit.value in endpoints, 'unknown_lead_circuit')
            run, expected = endpoints[circuit.value]
            require(destination == expected, 'lead_destination_mismatch')
        require(row['metal'].key in ('cu', 'al', 'copper', 'aluminium', 'aluminum'), 'unsupported_lead_metal')
        locator = cited(circuit, *(row[name] for name in required[1:]), run).locator
        yield Lead(digest, locator, circuit.value, destination, _lead_number(row['positive m']),
                   _lead_number(row['negative m']), row['metal'].value, _lead_number(row['area mm2']),
                   _lead_number(row['loop20 ohm']), _lead_number(row['loop55 ohm']),
                   run.value if run else None, home_digest)
    require(endpoints is None or circuits == endpoints.keys(), 'incomplete_lead_coverage')


def extract_leads(data: bytes, *, home_runs: bytes | None = None) -> tuple[Lead, ...]:
    """Bind measured routes to optional register endpoints without asserting installed status."""
    return tuple(_lead_rows(_register_rows(data), sha256(data).hexdigest(), home_runs))


def leads(book, rows):
    observations = tuple(_lead_rows(rows, book.source.sha256))
    book.issue(rows[0][0], f'lead_observations: {len(observations)} routes; use extract_leads for typed measurements')

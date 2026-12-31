"""Decode UTF-8 circuit and conductor registers without assigning installation status."""

from dataclasses import dataclass
from hashlib import sha256
import re

from .. import domain
from ..domain import require
from .tables import extract_table_rows
from .tokens import Token, cited, scaled


_CIRCUIT = ('string', 'plane', 'module', 'count', 'inverter', 'mppt')
_CONDUCTOR = {'metal', 'length_m', 'area_mm2'}
_HOME = ('string_id', 'inverter_id', 'mppt', 'terminal')
_LEAD = ('circuit_ref', 'destination', 'positive_m', 'negative_m', 'metal', 'area_mm2', 'loop20_ohm', 'loop55_ohm')


@dataclass(frozen=True, slots=True)
class Conductor:
    metal: str
    length_m: float
    area_mm2: float
    cable_id: str | None = None


@dataclass(frozen=True, slots=True)
class CircuitRow:
    source_id: str
    revision: str
    source_sha256: str
    locator: str
    assignment: domain.StringAssignment
    conductor: Conductor | None = None
    terminal: str | None = None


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


def _register(data, required, optional=()):
    require(type(data) is bytes and b'\0' not in data, 'expected_register_bytes')
    rows = extract_table_rows(data.decode('utf-8'))
    require(len(rows) > 1, 'missing_register_rows')
    headers = rows[0]
    names = tuple('area_mm2' if cell.raw.strip() == 'area_mm²' else cell.raw.strip() for cell in headers)
    keys = set(names)
    require(len(names) == len(keys) and set(required) <= keys, 'ambiguous_headers')
    if required == _CIRCUIT:
        require('state' not in keys, 'unsupported_circuit_state')
        if keys & (_CONDUCTOR | {'cable_id'}):
            require(_CONDUCTOR <= keys, 'incomplete_conductor')
    selected = set(required) | set(optional)
    for row in rows[1:]:
        require(len(row) == len(headers), f'incomplete_row at {row[0].locator}')
        yield {name: cited(Token(cell.raw, cell.locator), Token(head.raw, head.locator))
               for name, cell, head in zip(names, row, headers) if name in selected}


def register_format(text):
    """Identify registers in tables with reordered or additional columns."""
    names = {cell.raw.strip().replace('area_mm²', 'area_mm2') for cell in extract_table_rows(text)[0]}
    if set(_CIRCUIT) <= names:
        return 'register'
    if set(_LEAD) <= names:
        return 'leads'
    return None


def _identifier(value):
    require(re.fullmatch(r'[\w][\w.-]{0,90}', value), 'invalid_register_identifier')
    return value


def _positive_int(value):
    require(re.fullmatch(r'[1-9][0-9]*', value), 'invalid_register_integer')
    return int(value)


def _positive(token):
    require(re.fullmatch(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', token.text), 'invalid_lead_number')
    result = scaled(token.text, '1')
    require(result > 0, 'invalid_lead_number')
    return result


def _metal(token):
    require(token.text.casefold() in {'cu', 'al', 'copper', 'aluminium', 'aluminum'}, 'unsupported_lead_metal')
    return token.text


def _circuit(row, source_id, revision, digest):
    conductor = None
    if 'metal' in row:
        cable = _identifier(row['cable_id'].text) if 'cable_id' in row else None
        conductor = Conductor(_metal(row['metal']), _positive(row['length_m']), _positive(row['area_mm2']), cable)
    run, plane, model, count, inverter, tracker = (row[key].text for key in _CIRCUIT)
    require(model and model.isprintable() and model == model.strip(), 'invalid_module_model')
    assignment = domain.StringAssignment(_identifier(run), _identifier(plane), model, _positive_int(count),
                                         _identifier(inverter), _positive_int(tracker))
    terminal = _identifier(row['terminal'].text) if 'terminal' in row else None
    return CircuitRow(source_id, revision, digest, cited(*row.values()).locator, assignment, conductor, terminal)


def extract_circuit_register(data: bytes, *, source_id: str,
                             revision: str) -> tuple[domain.Topology, tuple[CircuitRow, ...]]:
    """Read string,plane,module,count,inverter,mppt in file order.

    The optional conductor group requires metal, length_m and area_mm2, with an
    optional cable_id. Multiple strings may share an MPPT on distinct terminals.
    """
    require(type(source_id) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,90}', source_id),
            'invalid_source_id')
    require(type(revision) is str and revision and revision.isprintable() and revision == revision.strip(),
            'invalid_revision')
    require(type(data) is bytes, 'expected_register_bytes')
    digest = sha256(data).hexdigest()
    register = _register(data, _CIRCUIT, _CONDUCTOR | {'cable_id', 'terminal'})
    rows = tuple(_circuit(row, source_id, revision, digest) for row in register)
    sockets = [domain.Socket(row.assignment.inverter_id, row.assignment.mppt, row.terminal)
               for row in rows if row.terminal is not None]
    require(len(sockets) == len(set(sockets)), 'duplicate_termination')
    topology = domain.Topology(f'{source_id}:{revision}', tuple(row.assignment for row in rows))
    return topology, rows


def _destination(inverter, mppt, terminal):
    return f'{_identifier(inverter)}/{_positive_int(mppt)}/{_identifier(terminal)}'


def _destinations(home_runs):
    endpoints = {}
    occupied = set()
    for row in _register(home_runs, _HOME):
        run = _identifier(row['string_id'].text)
        destination = _destination(*(row[name].text for name in _HOME[1:]))
        require(run not in endpoints and destination not in occupied, 'duplicate_termination')
        endpoints[run] = cited(*(row[name] for name in _HOME)), destination
        occupied.add(destination)
    return endpoints


def extract_leads(data: bytes, *, home_runs: bytes | None = None) -> tuple[Lead, ...]:
    """Join measured routes to an optional complete set of distinct physical terminations."""
    endpoints = _destinations(home_runs) if home_runs is not None else None
    home_digest = sha256(home_runs).hexdigest() if home_runs is not None else None
    require(type(data) is bytes, 'expected_register_bytes')
    digest = sha256(data).hexdigest()
    circuits, destinations = set(), set()
    leads = []
    for row in _register(data, _LEAD, ('string_id',)):
        circuit = _identifier(row['circuit_ref'].text)
        parts = row['destination'].text.split('/')
        require(len(parts) == 3, 'ambiguous_lead_identity')
        destination = _destination(*parts)
        require(circuit not in circuits and destination not in destinations, 'duplicate_lead')
        circuits.add(circuit)
        destinations.add(destination)
        run = row.get('string_id')
        require(run is None or run.text == circuit, 'lead_string_mismatch')
        if endpoints is not None:
            require(circuit in endpoints, 'unknown_lead_circuit')
            run, expected = endpoints[circuit]
            require(destination == expected, 'lead_destination_mismatch')
        locator = cited(row['circuit_ref'], *(row[name] for name in _LEAD[1:]), row.get('string_id'),
                        run if endpoints is not None else None).locator
        leads.append(Lead(digest, locator, circuit, destination, _positive(row['positive_m']),
                          _positive(row['negative_m']), _metal(row['metal']), _positive(row['area_mm2']),
                          _positive(row['loop20_ohm']), _positive(row['loop55_ohm']),
                          run.text if run else None, home_digest))
    require(endpoints is None or circuits == endpoints.keys(), 'incomplete_lead_coverage')
    return tuple(leads)

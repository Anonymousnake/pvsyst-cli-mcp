"""Index the resolved physical circuit ledger and check its native row mapping."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math

from pvsyst_auto.engineering._routed_inputs import TerminalKey


@dataclass(slots=True)
class Port:
    inverter_id: str
    number: int
    subarray_id: int | None
    strings: int
    series: int
    orientation: int
    current_a: float | None
    current_basis: str | None

    @property
    def key(self) -> TerminalKey:
        return 'mppt', self.inverter_id.casefold(), self.number


@dataclass(slots=True)
class StringGroup:
    id: str | None
    zone_id: str
    port: Port
    count: int
    combiner: str | None
    endpoint_locked: bool | None

    @property
    def target(self) -> TerminalKey:
        return ('combiner', self.combiner, None) if self.combiner is not None else self.port.key


@dataclass(slots=True)
class Inventory:
    named: dict[str, StringGroup] = field(default_factory=dict)
    inferred: list[StringGroup] = field(default_factory=list)
    inverters: dict[str, dict] = field(default_factory=dict)
    ports: dict[TerminalKey, Port] = field(default_factory=dict)
    combiners: dict[str, dict] = field(default_factory=dict)
    by_combiner: dict[str, list[StringGroup]] = field(default_factory=lambda: defaultdict(list))
    unmapped_rows: list[int] = field(default_factory=list)


def unique_key(items: dict, identifier: str, kind: str) -> str:
    key = identifier.casefold()
    if key in items:
        raise ValueError(f'Duplicate {kind} ID {identifier!r}')
    return key


def positive_number(value, field_name):
    if type(value) not in (int, float) or not 0 < value <= 1e9 or not math.isfinite(value):
        raise ValueError(f'{field_name} must be a positive finite number no greater than 1e9')
    return float(value)


def _count(value, field_name, upper=100_000):
    if type(value) is not int or not 1 <= value <= upper:
        raise ValueError(f'{field_name} must be an integer in 1..{upper}')
    return value


def _index_circuit(inv, circuit, rows, fallback):
    search = circuit['search']
    recommended = search['recommended']
    if not recommended or (search.get('status') not in (None, 'ready')):
        raise ValueError('Route against the resolved recommended physical network')
    report = recommended['mapping']
    circuit_imp = search.get('equipment', {}).get('hot_imp')
    circuit_inverters, circuit_combiners = set(), set()
    for device in report['inverters']:
        identifier = device['id']
        identifier_key = unique_key(inv.inverters, identifier, 'physical inverter')
        if bool(device.get('active', device['ports'])) != bool(device['ports']):
            raise ValueError(f'Physical inverter {identifier!r} has inconsistent activity and MPPT mapping')
        inv.inverters[identifier_key] = device
        circuit_inverters.add(identifier_key)
        for entry in device['ports']:
            mppt = _count(entry['mppt'], 'Physical MPPT', 256)
            count = _count(entry['string_count'], 'Physical MPPT string_count')
            sid = entry.get('native_subarray_id')
            if sid is not None:
                _count(sid, 'Physical native_subarray_id', len(rows) or 32)
            current, basis = fallback, 'module_imp_a'
            if current is None:
                if circuit_imp is not None:
                    current, basis = positive_number(circuit_imp, 'Physical circuit hot_imp'), 'network_hot_imp_estimate'
                elif entry.get('operating_current_a') is not None:
                    current = positive_number(entry['operating_current_a'], 'Physical MPPT operating_current_a') / count
                    basis = 'network_mppt_operating_current_estimate'
                else:
                    basis = None
            port = Port(identifier, mppt, sid, count, _count(entry['modules_per_string'], 'Physical series count', 200),
                        _count(entry.get('orientation_id', 1), 'Physical orientation_id', 16), current, basis)
            if port.key in inv.ports:
                raise ValueError(f'Duplicate physical MPPT {identifier!r}/{mppt}')
            inv.ports[port.key] = port
    for combiner in report['combiners']:
        identifier = unique_key(inv.combiners, combiner['id'], 'physical combiner')
        inv.combiners[identifier] = combiner
        circuit_combiners.add(identifier)
        key = 'mppt', combiner['inverter_id'].casefold(), combiner['mppt']
        if key[1] not in circuit_inverters or (combiner['string_count'] and key not in inv.ports):
            raise ValueError(f'Physical combiner {combiner["id"]!r} has an unknown destination MPPT')
    members = Counter()
    for named, group_list in ((True, report['strings']), (False, report['inferred_string_groups'])):
        for group in group_list:
            key = 'mppt', group['inverter_id'].casefold(), group['mppt']
            port = inv.ports.get(key)
            count = _count(group['string_count'], 'Physical string group size')
            if key[1] not in circuit_inverters or port is None or port.series != group['modules_per_string']:
                raise ValueError(f'Physical string group has an inconsistent inverter, MPPT or series count at {key}')
            box_id = group.get('combiner_id')
            box_key = None if box_id is None else box_id.casefold()
            string = StringGroup(group['id'] if named else None, group['zone_id'], port, count, box_key,
                                 group.get('endpoint_locked'))
            members[key] += count
            if box_key is not None:
                box = inv.combiners.get(box_key)
                if box_key not in circuit_combiners or (box['inverter_id'].casefold(), box['mppt']) != key[1:]:
                    raise ValueError(f'Physical combiner {box_id!r} conflicts with its string MPPT')
                inv.by_combiner[box_key].append(string)
            if named:
                if count != 1:
                    raise ValueError(f'Physical string ID {string.id!r} must identify exactly one string')
                inv.named[unique_key(inv.named, string.id, 'physical string')] = string
            else:
                inv.inferred.append(string)
    for key in circuit_combiners:
        if sum(g.count for g in inv.by_combiner.get(key, ())) != inv.combiners[key]['string_count']:
            raise ValueError(f'Physical combiner {inv.combiners[key]["id"]!r} string count conflicts with its membership')
    for identifier_key in circuit_inverters:
        for entry in inv.inverters[identifier_key]['ports']:
            key = 'mppt', identifier_key, entry['mppt']
            if members[key] != inv.ports[key].strings:
                raise ValueError(f'Physical MPPT {key[1:]!r} string count conflicts with its membership')


def _check_rows(inv, rows):
    mapped = defaultdict(list)
    for port in inv.ports.values():
        if port.subarray_id is not None:
            mapped[port.subarray_id].append(port)
    has_unmapped_ports = any(port.subarray_id is None for port in inv.ports.values())
    for sid, row in enumerate(rows, 1):
        ports = mapped.get(sid, [])
        if not ports:
            inv.unmapped_rows.append(sid)
            continue
        series = _count(row['n_mod_serie'], f'Native subarray {sid} n_mod_serie', 200)
        strings = _count(row['n_string_ch'], f'Native subarray {sid} n_string_ch')
        inverters = {port.inverter_id.casefold() for port in ports}
        if any(p.series != series or p.orientation != row.get('orientation_id', 1) for p in ports):
            raise ValueError(f'Physical MPPT series or orientation conflicts with native subarray {sid}')
        observed = (sum(p.strings for p in ports), len(ports), len(inverters))
        declared = (strings, row.get('n_inv_mppt') or len(ports), row.get('n_inverter', len(inverters)))
        if any(actual > expected for actual, expected in zip(observed, declared)) or (
                observed != declared and not has_unmapped_ports):
            raise ValueError(f'Physical MPPT or string counts conflict with native subarray {sid}')
        if row.get('inverter_id') is not None and inverters != {row['inverter_id'].casefold()}:
            raise ValueError(f'Physical inverter conflicts with native subarray {sid}')
        if row.get('strings_per_mppt') is not None:
            actual = Counter(p.strings for p in ports)
            expected = Counter(row['strings_per_mppt'])
            if actual - expected or (actual != expected and not has_unmapped_ports):
                raise ValueError(f'Physical MPPT allocation conflicts with native subarray {sid}')


def index_inventory(rows, networks, module_imp_a):
    if not isinstance(rows, list) or len(rows) > 32 or not isinstance(networks, list):
        raise ValueError('Expected resolved subarrays (up to 32) and a physical network report list')
    if module_imp_a is not None:
        module_imp_a = positive_number(module_imp_a, 'module_imp_a')
    inventory = Inventory()
    try:
        for circuit in networks:
            _index_circuit(inventory, circuit, rows, module_imp_a if len(networks) == 1 else None)
        _check_rows(inventory, rows)
    except (KeyError, AttributeError, TypeError) as exc:
        raise ValueError(f'Invalid resolved physical network report or native subarray rows: {exc}') from exc
    return inventory

"""Locate effective acceptance and payment clauses, not merely equipment or meter mentions."""
from __future__ import annotations

from datetime import date
from itertools import chain
import re

from ._design_facts_extract import _Record, _TAG, _key
from ._equipment_text import superseded


_MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
_INSTANT = re.compile(
    r'\b(?:(\d{4})-(\d\d)-(\d\d)|(\d{1,2}) ([a-z]{3,9}) (\d{4}))'
    r'(?:T|,?\s+(?:at\s+)?)([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(Z|[+-]\d\d:\d\d| UTC)?\b', re.I)
EFFECTIVE = re.compile(r'\beffective\s*[:=]?\s*((?:19|20)\d\d(?:-\d\d-\d\d)?)\b(?!-\d)', re.I)
_PROJECT = re.compile(r'^project(?: (?:id|code|name))?\s*[:=]\s*([^|;]+?)(?:\.\s|\.$|$|\|)', re.I)
_ADDRESS = re.compile(rf'\b({_TAG})[\s/,]+MPPT\s*#?\s*(\d{{1,3}})[\s/,]+(?:socket|port|terminal|input)\s*#?\s*([a-z0-9]+)\b', re.I)
_STATE = re.compile(r'(?<!not )\b(not (?:live|connected|energi[sz]ed)|de[- ]?energi[sz]ed|disconnected|locked[- ]open|capped|isolated|'
                    r'live|connected|energi[sz]ed)\b', re.I)
_ALL_LIVE = re.compile(r'\b(?:all (?:\d+ )?(?:registered |scheduled |installed )?(?:sockets|strings|circuits|modules|terminals)'
                       r'|every (?:numbered )?(?:terminal|string|circuit))(?: in (?:the )?(?:register|schedule|[\w.-]+\.csv))? '
                       r'(?:is |are |were |remain )?(?:occupied and )?(?:live|energi[sz]ed|connected)\b', re.I)
_ENERGIZED = re.compile(r'\b(?:(\d{1,8}) (?:modules (?:are |were )?energi[sz]ed|energi[sz]ed modules)|'
                        r'(?<!de-)(?<!not )energi[sz]ed module(?:s| count)\s*[:=]\s*(\d{1,8}))\b', re.I)
_COUNT = re.compile(r'(?<!de-)(?<!not )\benergi[sz]ed (strings|circuits|terminals)\s*[:=]\s*(\d{1,8})\b(?!\.\d)', re.I)
_DC = re.compile(r'\b(?:connected|energi[sz]ed) DC capacity\s*[:=]\s*(\d{1,9}(?:\.\d{1,9})?)\s*kWp\b', re.I)
_ID = r'[A-Z]{1,12}[-_]?\d{1,8}\b'
_NAMED = re.compile(rf'\b(?:(?:strings?|circuits?|terminals?|including)\s*[:=#]?|(?:locked[- ]open|disconnected)\s*[:=])'
                    rf'\s*({_ID}(?:\s*(?:,\s*(?:and )?|and ){_ID})*)', re.I)
_ACCOUNT = re.compile(r'\baccount(?: (?:id|number|no\.?))?(?:\s*[:=#]\s*|\s+)([\w-]+(?:\.[\w-]+)*)', re.I)
_PERIOD = re.compile(r'(?:\b(?:valid|effective|throughout|during|year|period|term|for|in)\b\s*[:=]?\s*|/\s*)'
                     r'((?:19|20)\d{2}(?:-\d\d(?:-\d\d)?|[ -]Q[1-4])?(?:\s*(?:to|through|–)\s*\d{4}(?:-\d\d(?:-\d\d)?)?)?)\b', re.I)
_PAYABLE = re.compile(r'\b(?:payable export|paid export|export payable|settlement boundary|pay(?:ment)? (?:is )?(?:on|for))'
                      r'\s*(?:is|=|:)?\s*([^.;\n]{1,220})', re.I)
_GROSS = re.compile(r'\b(?:gross|upstream|before (?:the )?(?:service|load|fee|deduction)|positive part of G)\b|max\s*\(\s*G\s*,\s*0\s*\)', re.I)
_NET = re.compile(r'\b(?:net|downstream|after (?:the )?(?:service|load|fee|deduction))\b|max\s*\(\s*(?:N|G\s*[-−]\s*D\s*[-−]\s*L)\s*,\s*0\s*\)', re.I)
_INACTIVE = re.compile(r'\b(?:draft|non[- ]binding|unsigned|not binding|obsolete|withdrawn|superseded by|for illustration only)\b', re.I)
_PRECEDENCE = re.compile(r'\b(?:supersedes|overrides|takes precedence over|prevails over)\b', re.I)
_BOUNDARY = re.compile(r'\b(?:settlement boundary\s*(?:is|:|=)\s*(?:inverter output|grid injection)?\s*\(?'
                       r'|use (?=\w+ only\b))(EOutInv|E_Grid)\b', re.I)
_OPTIONAL = re.compile(r'\b(?:either|optional|alternative|or|comparison|may|could|proposed|not (?:all|every|effective)|do not)\b', re.I)
_SERVICE = re.compile(r'\b(?:service\s*(?:[:=]|of)|deduct(?= [\d.]+ kW (?:station )?service))\s*'
                      r'(\d{1,7}(?:\.\d{1,8})?)\s*kW\b(?: (?:station )?service)?(\s*24/7)?', re.I)


def _instant(match):
    year, month, day, day_text, month_text, year_text, hour, minute, second, zone = match.groups()
    try:
        if day_text:
            month = _MONTHS.index(month_text[:3].lower()) + 1
            year, day = year_text, day_text
        stamp = date(int(year), int(month), int(day))
    except ValueError:
        return None
    return f'{stamp} {int(hour):02}:{minute}:{second or "00"}{zone or ""}'


def _state(match):
    return 'energized' if match[0].lower() in {'connected', 'live', 'energized', 'energised'} else 'disconnected'


def _states(text):
    for address in _ADDRESS.finditer(text):
        clause = re.split(r'[.;]', text[address.end():address.end() + 120], maxsplit=1)[0]
        state = _STATE.search(clause)
        if state:
            inverter, mppt, socket = address.groups()
            scope = {'inverter_id': inverter, 'mppt': str(int(mppt)), 'socket': socket.upper()}
            if length := re.search(r'\b(\d{1,3})[- ]modules?\b', clause, re.I):
                scope['modules_per_string'] = int(length[1])
            yield _state(state), scope
            for extra in re.finditer(r'\binput\s+(\d+)\b', clause[:state.start()], re.I):
                yield _state(state), {**scope, 'socket': extra[1]}
    if _ALL_LIVE.search(text) and not re.search(r'\b(?:except|excluding)\b', text, re.I):
        yield 'energized', {'coverage': 'all'}
    elif match := _ENERGIZED.search(text):
        yield 'energized', {'energized_modules': int(match[1] or match[2])}


def _inventory_items(clause):
    for match in _COUNT.finditer(clause):
        yield 'energized_' + match[1].lower(), int(match[2])
    if match := _DC.search(clause):
        yield 'energized_dc_kw', float(match[1])
    if match := re.search(r'\binstalled modules\s*[:=]\s*(\d{1,8})\b', clause, re.I):
        yield 'installed_modules', int(match[1])
    if (named := _NAMED.search(clause)) and (state := _STATE.search(clause)):
        yield _state(state) + '_ids', re.findall(_ID, named[1].upper())
    for value, address in _states(clause):
        if 'socket' in address:
            yield value + '_ids', [f"{address['inverter_id'].upper()} MPPT {address['mppt']} input {address['socket']}"]
        else:
            yield from address.items()


def _inventory(clauses):
    scope = {}
    citation = None
    for number, text, clause in clauses:
        for key, reading in _inventory_items(clause):
            live = key in {'energized_ids', 'coverage'}
            opposite = (live and 'disconnected_ids' in scope or
                        key == 'disconnected_ids' and ('energized_ids' in scope or 'coverage' in scope))
            if citation and (opposite or not key.endswith('_ids') and key in scope and scope[key] != reading):
                yield 'wiring_status', 'disconnected' if 'disconnected_ids' in scope else 'energized', citation, scope
                scope, citation = {}, None
            if key.endswith('_ids'):
                scope.setdefault(key, []).extend(reading)
                citation = number, text
            else:
                scope.update({key: reading, key + '_line': number})
                if key not in {'installed_modules', 'energized_dc_kw'}:
                    citation = citation or (number, text)
    if citation:
        yield 'wiring_status', 'disconnected' if 'disconnected_ids' in scope else 'energized', citation, scope


def _account(text):
    if (match := _ACCOUNT.search(text)) and _key(match[1]) not in {'and', 'values', 'is', 'boundary', 'for'}:
        return match[1]


def _service(clause, full_year):
    if re.search(r'\bnot\b', clause, re.I):
        return
    if re.search(r'\b(?:service (?:is )?(?:already )?included|includes station service|no further deductions)\b', clause, re.I):
        return {'service_included': True}
    if match := _SERVICE.search(clause):
        return {'service_kw': float(match[1]), 'continuous_service': bool(match[2] and full_year)}
    if re.search(r'\bdeduct (?:additional |extra )?(?:station )?service\b', clause, re.I):
        return {'deduct_service': True}


def _owner_terms(clauses, period):
    active = ' '.join(clause for _, _, clause in clauses)
    if not re.search(r'\bowner settlement\b', active, re.I) and not _account(active):
        return
    if re.search(r'\b(?:non[- ]|not )exclusive\b', active, re.I):
        return
    exclusive = re.search(r'\bexclusive\b', active, re.I)
    full_year = re.search(r'\bfull[- ]year\b', active, re.I)
    account, boundary, citation = 'owner', None, None
    scope = {'period': period}
    for number, text, clause in clauses:
        named = _account(clause)
        match = _BOUNDARY.search(clause)
        meter = None
        if match and (exclusive or re.search(r'\bonly\b', clause, re.I)) and not re.search(r'\bnot\b', clause[:match.start()], re.I):
            meter = 'EOutInv' if match[1].lower() == 'eoutinv' else 'E_Grid'
        changed_account = named and _key(named) != _key(account)
        if boundary and (changed_account or meter and (meter != boundary or 'service_line' in scope)):
            yield 'settlement_boundary', boundary, citation, dict(scope, account=account)
            boundary, scope = None, {'period': period}
        account = named or account
        if meter and not boundary:
            boundary, citation = meter, (number, text)
        if match := re.search(r'\bloss basis\s*[:=]\s*(\w+)\b', clause, re.I):
            scope['loss_basis'] = match[1].lower()
        service = _service(clause, full_year)
        if not service:
            continue
        if boundary and 'service_line' in scope:
            if all(scope.get(key) == value for key, value in service.items()):
                continue
            yield 'settlement_boundary', boundary, citation, dict(scope, account=account)
            scope = {'period': period}
        scope.update(service, service_line=number)
    if boundary:
        yield 'settlement_boundary', boundary, citation, dict(scope, account=account)


def _project(text):
    if match := _PROJECT.match(text):
        return _key(match[1])
    if text.count('|') == 2 and not text.startswith('|'):
        return _key(text.split('|')[0])


def _dated_sections(lines):
    project = effective = None
    clauses = []
    for number, text in lines:
        label = _project(text)
        stamp = EFFECTIVE.search(text)
        if (label or stamp) and effective:
            yield project, effective, clauses
            clauses = []
        if label:
            project = label
        if stamp:
            effective = None
            if not _INSTANT.search(text) and not _OPTIONAL.search(text[:stamp.end()]):
                try:
                    effective = stamp[1] if len(stamp[1]) == 4 else date.fromisoformat(stamp[1]).isoformat()
                except ValueError:
                    continue
        for clause in re.split(r'(?<=[.;])\s+', text):
            if not _OPTIONAL.search(clause):
                clauses.append((number, text, clause))
    if effective:
        yield project, effective, clauses


def term_records(source, block, retired):
    entry = source.entry
    if (source.format not in {'txt', 'text', 'md'} or entry.get('kind') not in {
            'design', 'single_line', 'schedule', 'layout', 'grid_approval', 'tariff', 'meter'} or superseded(entry)
            or _INACTIVE.search(entry.get('revision', ''))):
        return
    lines = [(number, text.strip()) for number, text in enumerate(block.text.splitlines(), 1) if number not in retired]
    active = '\n'.join(text for _, text in lines)
    if _INACTIVE.search(active) or any(not re.search(r'\b(?:neither|does not)\b[^.\n]{0,50}$', active[max(0, match.start() - 60):match.start()], re.I)
                                       for match in _PRECEDENCE.finditer(active)):
        return
    instant = account = period = None
    project = None
    group = entry.get('group')
    if EFFECTIVE.search(active):
        for site, effective, clauses in _dated_sections(lines):
            for field, value, (number, text), scope in chain(_inventory(clauses), _owner_terms(clauses, effective)):
                scope.update(effective=effective, project=site)
                yield _Record(field, value, block, number, group, None, original=text, quantity_scope=tuple(scope.items()))
    for number, text in lines:
        project = _project(text) or project
        for statement in re.split(r'(?<=[.;])\s+', text):
            if match := _INSTANT.search(statement):
                instant = _instant(match)
            if instant:
                for value, scope in _states(statement):
                    scope.update(instant=instant, project=project)
                    yield _Record('wiring_status', value, block, number, group, None, original=statement,
                                  quantity_scope=tuple(scope.items()))
        account = _account(text) or account
        if match := _PERIOD.search(text):
            period = _key(match[1])
        if not account or not period:
            continue
        for match in _PAYABLE.finditer(text):
            clause = match[1]
            gross, net = bool(_GROSS.search(clause)), bool(_NET.search(clause))
            if gross == net or re.search(r'\b(?:not|either|optional|or)\b', clause, re.I):
                continue
            yield _Record('settlement_boundary', 'gross upstream' if gross else 'net downstream', block, number,
                          group, None, original=text, quantity_scope=(('account', account), ('period', period), ('project', project)))

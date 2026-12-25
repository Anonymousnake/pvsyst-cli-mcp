"""Inspection-only ground completion evidence."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import re

from ._constraint_text import COUNT, count
from ._design_facts_extract import _MAX_FACTS, _issue, _key, _question
from ._ground_register_layout import read_field_tables, read_rows, review_field_tables, review_layout
from ._ground_register_options import read_options, read_survey, review_choices
from ._ground_register_wiring import read_terminations, review_connection_rules, review_wiring
from .design_facts import _add_fact


_FIELD = re.compile(
    r'\b(?:ground tables?|rack rows?|field setout|land sheet|ground subarray|rack strips?|field banks?|'
    r'ground array|leased strips|surveyed strips|row within bank|first lane N|buildable field|'
    r'tables per lane|bay within a bank|lane inverter|cassette order lines)\b', re.I)
_EXCLUDED = re.compile(
    r'^\s*(?:illustration|illustrative example|example|obsolete|superseded|sample only)\b|'
    r'^[^\r\n]{0,100}\b(?:an example only|for illustration only)\b|'
    r'\b(?:not (?:a |an )?|no )(?:ground array|ground subarray|field setout|rack rows?)\b', re.I)


def _eligible(doc):
    if _EXCLUDED.search(doc.text):
        return False
    if re.search(r'\b(?:roof|deck|roofing)\b', doc.text, re.I):
        return bool(re.search(r'\b(?:ground (?:tables?|array|subarray)|row within bank|first lane N)\b', doc.text, re.I))
    return True


class Document:
    def __init__(self, source, block):
        self.source = source
        self.text = block.text
        self.starts = [0, *(match.end() for match in re.finditer(r'\n', self.text))]
        self.lines = self.text.splitlines(keepends=True)

    def evidence(self, first, last=None, **extra):
        entry = self.source.entry
        last = last or first
        return {'source_id': entry['id'], 'kind': entry['kind'], 'sha256': self.source.sha256,
                'text': ''.join(self.lines[first - 1:last]).rstrip('\r\n'), 'line': first, 'end_line': last,
                **self.source.metadata(), **extra}

    def matches(self, pattern):
        for match in re.finditer(pattern.replace(' ', r'\s+'), self.text, re.I):
            first = bisect_right(self.starts, match.start())
            last = bisect_right(self.starts, match.end() - 1)
            prefix = self.text[self.starts[first - 1]:match.start()].split('.')[-1]
            if re.search(r'\b(?:no|not|never|ignore|discard|obsolete|superseded|example|proposed|alternative)\b', prefix, re.I):
                continue
            yield match, self.evidence(first, last)


class Register:
    def __init__(self, report, group):
        self.report = report
        self.scope = {'group': group} if group else {}
        self.groups = set()
        self.inputs = defaultdict(list)
        self.local = defaultdict(list)
        self.errors = set()
        self.existing = {fact['id']: fact for fact in report['facts']}

    def issue(self, field, message):
        if field not in self.errors:
            _issue(self.report, 'ground.' + field, message)
        self.errors.add(field)

    def ask(self, field, message):
        _question(self.report, 'ground.' + field, message)

    def explicit(self, doc, field, value, evidence, *, unit='', scope=None, selectable=False, raw=None,
                 local_record=False, raw_unit=None):
        group = doc.source.entry.get('group')
        if group:
            self.groups.add(_key(group))
            if 'group' not in self.scope:
                self.scope = {'group': group}
        local = {'group': group} if group else {}
        fact = _add_fact(self.report, 'ground.' + field, value, raw=evidence['text'] if raw is None else raw,
                         unit=raw_unit if raw_unit is not None else unit, canonical_unit=unit,
                         source=evidence, scope={**local, **(scope or {})},
                         status='selectable' if selectable else evidence['kind'])
        collection = self.local if selectable or local_record else self.inputs
        collection[field].append(fact)
        return fact

    def read(self, doc, field, pattern, convert=lambda match: True, unit='', **options):
        for match, evidence in doc.matches(pattern):
            self.explicit(doc, field, convert(match), evidence, unit=unit, raw=match[0], **options)

    def keyed(self, field, key):
        result = {}
        for fact in self.local.get(field, []):
            label = fact['scope'][key].casefold()
            if label in result:
                self.issue(field, f'Check duplicate {key} records before using the field schedule.')
                return {}
            result[label] = fact
        return result

    def one(self, field):
        facts = self.inputs.get(field, [])
        if not facts:
            return None
        if any((fact['value'], fact['unit']) != (facts[0]['value'], facts[0]['unit']) for fact in facts):
            self.issue(field, 'Conflicting ground records. Identify the governing revision before combining them.')
            return None
        return facts[0]

    def resolved(self, field):
        fact = self.existing.get(self.report.get('resolved', {}).get(field))
        if fact and fact['value'] is not None and not any(
                item['field'] == field for item in self.report.get('conflicts', [])):
            return fact
        return None

    def agrees(self, field, value):
        disputed = any(item['field'] == field for item in self.report.get('conflicts', []))
        invalid = any(item['field'] == field for item in self.report['issues'])
        prior = self.resolved(field)
        label = field.replace('_', ' ')
        if disputed or invalid:
            self.issue(field, f'Reconcile the disputed {label} before using the ground schedule.')
            return False
        if prior and prior['value'] != value:
            self.issue(field, f'The recorded {label} is {prior["value"]}; the ground schedule gives {value}. Confirm the governing record.')
            return False
        return True

    def derive(self, field, value, *parents, unit='', scope=None):
        return _add_fact(self.report, 'ground.' + field, value, status='derived', canonical_unit=unit,
                         scope={**self.scope, **(scope or {})}, depends=[parent['id'] for parent in parents])

    def reserve(self, amount):
        if len(self.report['facts']) + amount > _MAX_FACTS:
            raise ValueError('Ground register exceeds the evidence limit. Narrow the source set before expanding it.')


def _completion(register, doc):
    register.read(doc, 'completion_job', r'(?m)^([\w.-]+) / completion (?:folio|register)\b', lambda match: match[1])
    register.read(doc, 'ticket_type', r'(?m)^([\w.-]+) fabrication ticket\b', lambda match: match[1])
    register.read(doc, 'incomplete_register',
                  r'\b(?:(?:partial|incomplete|sample|draft) (?:field |row )?(?:setout|register|schedule)|'
                  r'(?:setout|row register) (?:is )?(?:partial|incomplete)|(?:missing|omitted) (?:rack )?rows?|'
                  r'(?:each|every|all) (?:line|row)s?,? (?:except|excluding|apart from|other than))\b')
    assigned = r'(?m)^[^\S\r\n]*(?:ground|rack) table ([\w.-]+)(?: / [\w.-]+)? each ([A-Z]+) position\b'
    for match, evidence in doc.matches(assigned):
        register.explicit(doc, 'table_type', match[1], evidence, raw=match[1])
        register.explicit(doc, 'table_position_prefix', match[2], evidence, raw=match[2])
    unit_line = r'(?m)^[^\S\r\n]*(?:conversion unit|inverter|converter)\b(?![^\r\n]*\b(?:not|except|optional|excluded)\b)'
    register.read(doc, 'units_per_row', unit_line + rf'[^\r\n]{{0,140}}?\b{COUNT} per (?:rack|field) row\b',
                  lambda match: count(match[1]))
    register.read(doc, 'units_per_row', rf'\b{COUNT} (?:conversion units?|inverters?) per (?:rack|field) row\b',
                  lambda match: count(match[1]))
    register.read(doc, 'bank_count', rf'\b{COUNT} outgoing (?:groups|banks)\b', lambda match: count(match[1]))
    register.read(doc, 'uniform_build', r'\b(?:identical|uniform) (?:build|construction) across the field\b')
    register.read(doc, 'row_coverage', r'\b(?:setout|row) (?:sheet|register|schedule) (?:records|lists|covers) (?:counts for )?(?:each|every|all) (?:line|row)s?\b')
    register.read(doc, 'declared_rows', rf'\b(?:total rack rows?\s*[:=]\s*{COUNT}|{COUNT} (?:completed|installed) rack rows?)\b(?!\s*(?:to\b|or\b|[-–]|\.\d))',
                  lambda match: count(match[1] or match[2]))
    register.read(doc, 'declared_tables', rf'\btotal (?:ground |rack )?tables\s*[:=]\s*{COUNT}\b(?!\s*(?:to\b|or\b|[-–]|\.\d))',
                  lambda match: count(match[1]))
    register.read(doc, 'table_sequence', r'\b([A-Z]+)(\d{1,5}) onwards? are complete tables, west to east\b',
                  lambda match: {'prefix': match[1], 'first': int(match[2]), 'digits': len(match[2])})
    register.read(doc, 'rack_build', rf'\b{COUNT} (portrait|landscape) courses? up the slope; {COUNT} (?:frames|modules) across per course\b',
                  lambda match: {'courses': count(match[1]), 'orientation': match[2].lower(),
                                 'frames_per_course': count(match[3])})
    register.read(doc, 'flush_west', r'\b(?:both|all) courses flush at west\b')
    for match, evidence in doc.matches(r'\b(?:fabrication ticket|rack details)\b[^\n]*?dimensions in (mm|m)\b'):
        section = re.split(r'\r?\n\s*\r?\n', doc.text[match.end():match.end() + 800], 1)[0]
        for field, pattern in (('frame_gap', r'frame gap along the course'),
                               ('course_gap', r'clear joint between courses')):
            for item in re.finditer(pattern.replace(' ', r'\s+') + r'\s+(\d+(?:\.\d+)?)(?!\d|\.\d|\s*(?:mm|cm|m)\b)', section, re.I):
                last = bisect_right(doc.starts, match.end() + item.end() - 1)
                register.explicit(doc, field, float(item[1]), doc.evidence(evidence['line'], last),
                                  unit=match[1].lower(), raw=item[1])


def review_ground(documents, config, spec, report):
    """A requested scope is not proof of a field register."""
    group = config.get('group') or report.get('selection', {}).get('group')
    register = Register(report, group)
    before = len(report['facts'])
    try:
        candidates = []
        excluded = False
        for source, block in documents:
            entry = source.entry
            if entry.get('kind') in ('weather', 'meter', 'tariff', 'datasheet'):
                continue
            if group and entry.get('group') and _key(entry['group']) != _key(group):
                continue
            doc = Document(source, block)
            if _eligible(doc):
                candidates.append(doc)
            else:
                excluded = True
        field_notes = any(_FIELD.search(doc.text) for doc in candidates)
        if excluded and not field_notes:
            return
        notes = []
        for doc in candidates:
            if not read_rows(register, doc):
                notes.append(doc)
        if not register.inputs and not field_notes:
            return
        for doc in candidates:
            _completion(register, doc)
        for doc in notes:
            read_survey(register, doc)
            read_options(register, doc)
            read_field_tables(register, doc)
            read_terminations(register, doc)
        if len(report['facts']) == before:
            return
        if len(register.groups) > 1:
            register.issue('scope', 'Separate the ground registers by design group before joining rows and completion records.')
            return
        if any(item['field'].startswith('design_sources.sources.') for item in report['issues']):
            register.ask('row_coverage', 'Resolve the source extraction errors before confirming field coverage.')
            return
        for field in register.inputs:
            if field != 'row_setout':
                register.one(field)
        review_choices(register)
        review_field_tables(register)
        if not register.errors:
            review_connection_rules(register)
        layout = review_layout(register)
        if layout:
            review_wiring(register, *layout)
    except ValueError as exc:
        register.issue('register', str(exc))
    finally:
        if len(report['facts']) != before or register.errors:
            report['review_required'] = True

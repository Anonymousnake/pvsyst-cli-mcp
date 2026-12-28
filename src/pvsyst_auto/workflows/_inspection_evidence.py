"""Keep equipment and plane evidence visible when a project input is still missing."""
from __future__ import annotations

import re

from ._design_facts_extract import _Record, _issue, _key
from ._equipment_text import superseded


_PLANE = re.compile(r'Plane ([\w-]+): tilt (\d{1,3}(?:\.\d+)?) deg, azimuth ([+-]?\d{1,3}(?:\.\d+)?) deg\.?', re.I)
_INVENTORY = re.compile(r'Physical inventory:\s*\d+\s+([^;()]+?)\s+([\w./+-]+) modules at \d+(?:\.\d+)? W '
                        r'\(ordered [^()]*\bbin\b[^()]*\)', re.I)
_LIMITS = {
    'inverter.mppt_max_operating_current_a': 'maximum operating current per MPPT',
    'inverter.mppt_max_short_circuit_current_a': 'maximum short-circuit current per MPPT',
    'module.imp_a': 'front STC Imp', 'module.isc_a': 'front STC Isc',
}


def document_records(block, entry, retired, report):
    if superseded(entry) or entry.get('equipment'):
        return
    lines = [(number, line.strip()) for number, line in enumerate(block.text.splitlines(), 1) if number not in retired]
    convention = next((number for number, line in lines if re.search(
        r'\bPVsyst azimuth: south zero, west positive, east negative\.?$', line, re.I)), None)
    group = entry.get('group')
    planes = []
    for number, line in lines:
        if match := _INVENTORY.match(line):
            maker, model = match.groups()
            yield _Record('model', model, block, number, group, 'module', model, original=line,
                          rating_evidence=(('identity_register', 1), ('installed', True)))
            yield _Record('manufacturer', maker, block, number, group, 'module', model, original=line)
        if convention and re.match(r'Plane [\w-]+:', line, re.I):
            match = _PLANE.fullmatch(line)
            if not match:
                if report is not None:
                    _issue(report, 'fixed_planes', f"{entry['id']}, line {number}: supply tilt and PVsyst azimuth for {line.split(':')[0]}.")
                return
            planes.append({'source_id': entry['id'], 'line': number, 'plane': match[1], 'convention_line': convention,
                           'tilt': float(match[2]), 'azimuth': float(match[3]), 'group': group})
    if planes and report is not None:
        report.setdefault('plane_evidence', []).extend(planes)
    if len(planes) == 1:
        plane = planes[0]
        for key in ('tilt', 'azimuth'):
            yield _Record(key, f'{plane[key]} deg', block, plane['line'], group, None,
                          rating_evidence=(('plane', plane['plane']), ('convention_line', convention)))


def review_planes(report, planes):
    if not planes:
        return
    report['plane_evidence'] = planes
    known = {}
    for plane in planes:
        key = _key(plane['plane'])
        angles = plane['tilt'], plane['azimuth']
        if not 0 <= angles[0] <= 90 or not -180 <= angles[1] <= 180 or known.setdefault(key, angles) != angles:
            _issue(report, 'fixed_planes', f"Check angles for plane {plane['plane']} at {plane['source_id']}, line {plane['line']}.")
    for fact in report['facts']:
        source = fact.get('source') or {}
        register = source.get('register') or {}
        if not all(register.get(key) for key in ('plane', 'tilt_deg', 'azimuth_deg')):
            continue
        try:
            angles = float(register['tilt_deg']), float(register['azimuth_deg'])
        except ValueError:
            angles = None
        if known.get(_key(register['plane'])) != angles:
            _issue(report, 'fixed_planes', f"{source['source_id']}, line {source['line']}: reconcile the register angles "
                   f"for plane {register['plane']} with the PVsyst plane schedule.")
            break


def inspection_questions(report, questions):
    tables = report.get('model_tables', [])
    blocked = {item['field'] for item in report['issues']}
    if tables and all(table.get('reason') for table in tables) and not blocked.intersection({'wiring_status', 'settlement_boundary'}):
        table = tables[0]
        location = f"{table['source_id']}, page {table['page']}, table at line {table['header_line']}"
        reason = table['reason']
        for key in {'module', 'module.model', 'module.imp_a', 'module.isc_a', 'module.pnom_wp'} - blocked:
            questions.pop(key, None)
        action = 'Clarify the module STC evidence' if 'unit' in reason.lower() else 'Identify the signed module STC column'
        field = 'design_sources' if 'design_sources' in blocked and not report['facts'] else 'module.model'
        message = f"{location}: {reason}. {action} ({', '.join(table['candidates'])})."
        if field in blocked:
            questions[field]['message'] += ' ' + message
        else:
            questions[field] = {'field': field, 'priority': 'input', 'message': message}
    for role in ('module', 'inverter'):
        model = report.get('selection', {}).get(role)
        if model and role in questions and role not in blocked and role + '.manufacturer' not in report['resolved']:
            questions[role]['message'] = f'Supply the manufacturer for {model} or its verified workspace filename.'
        for field, description in _LIMITS.items():
            if field in questions and field not in blocked and field.startswith(role + '.') and model:
                questions[field]['message'] = f'Supply the {description} in A for {model}.'
    if report.get('plane_evidence') and 'fixed_planes' not in blocked:
        for key in ('tilt', 'azimuth'):
            if key not in blocked:
                questions.pop(key, None)


def inspection_summary(report):
    evidence = {}
    for fact in report['facts']:
        field = fact['field']
        if fact['id'] != report['resolved'].get(field) or not field.startswith(('module.', 'inverter.')):
            continue
        source = fact.get('source') or {}
        if 'source_id' in source:
            evidence[field] = {'value': fact['value'], 'unit': fact['unit'], **{
                key: source[key] for key in ('source_id', 'page', 'line', 'header_line', 'column', 'column_index', 'unit_line') if key in source}}
    summary = report['decision_summary']
    if evidence:
        summary['equipment_evidence'] = evidence
    for key in ('model_tables', 'plane_evidence'):
        if report.get(key):
            summary[key] = report[key]

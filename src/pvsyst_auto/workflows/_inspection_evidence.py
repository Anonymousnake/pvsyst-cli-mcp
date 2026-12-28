"""Keep equipment and plane evidence visible when a project input is still missing."""
from __future__ import annotations

import re

from pvsyst_auto.project.paths import project_name, variant_id
from pvsyst_auto.validation import is_finite_number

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


def _field_check(issues, field, validator, value):
    try:
        validator(value)
    except (ValueError, OSError) as error:
        issues.append({'field': field, 'message': str(error)})


def replay_issues(request, resolve_sfi):
    """Collect independent replay mistakes without launching even the CLI help command."""
    from pvsyst_auto.native.cli import validate_report_language

    issues = []
    if request.get('replay_zip'):
        if any(value not in (None, '', False) or key in ('allow_window_creation', 'recompute_shading', 'log_level') and value is not None
               for key, value in request.items() if key not in ('replay_zip', 'csv_name')):
            issues.append({'field': 'replay_zip', 'message': 'Use replay_zip alone or with a fresh csv_name.'})
        return issues
    for field, validator in (('project', project_name), ('variant', variant_id)):
        _field_check(issues, field, validator, request.get(field, ''))
    if request.get('time_step') not in (None, '', 'hour', 'subhour'):
        issues.append({'field': 'time_step', 'message': 'Time step must be hour or subhour.'})
    if name := request.get('sfi_name'):
        def existing_sfi(filename):
            if not resolve_sfi('Models', filename, '.sfi').is_file():
                raise ValueError('Choose an existing .SFI in Models; use the delivered definition for replay.')
        _field_check(issues, 'sfi_name', existing_sfi, name)
    if language := request.get('report_language'):
        try:
            validate_report_language(None, language)
        except ValueError:
            issues.append({'field': 'report_language', 'message': 'Use an installed language code such as en, or omit report_language.'})
    if request.get('allow_window_creation') is False:
        if request.get('pdf_name'):
            issues.append({'field': 'pdf_name', 'message': 'Simulation preflight: native PDF requires allow_window_creation=true or unset; omit pdf_name for CSV only.'})
        if request.get('recompute_shading'):
            issues.append({'field': 'recompute_shading', 'message': 'Shading recomputation requires allow_window_creation=true or unset.'})
    return issues


def revision_issues(spec):
    issues = []
    for field, validator in (('source_project', project_name), ('source_variant', variant_id),
                             ('new_project', project_name), ('new_variant', variant_id)):
        if field in spec:
            _field_check(issues, field, validator, spec[field])
    for kind in ('project', 'variant'):
        source, target = spec.get('source_' + kind), spec.get('new_' + kind)
        if isinstance(source, str) and isinstance(target, str) and source.casefold() == target.casefold():
            issues.append({'field': 'new_' + kind, 'message': f'Choose a fresh {kind} not used by the source.'})
    for field in ('objective', 'power_source'):
        if isinstance(value := spec.get(field), str) and (not value.strip() or len(value) > 4000):
            issues.append({'field': field, 'message': 'Supply a nonblank description of at most 4000 characters.'})
    if type(year := spec.get('year')) is int and not 1969 <= year <= 2068:
        issues.append({'field': 'year', 'message': 'Choose an annual weather year in 1969..2068.'})
    if 'nominal_dc_power_kw' in spec and (not is_finite_number(spec['nominal_dc_power_kw']) or spec['nominal_dc_power_kw'] <= 0):
        issues.append({'field': 'nominal_dc_power_kw', 'message': 'Declare the positive installed DC power in kWp.'})
    if not spec.get('compare_with_baseline'):
        for field in ('baseline_csv_name', 'economics'):
            if spec.get(field) is not None:
                issues.append({'field': field, 'message': 'Set compare_with_baseline=true or omit this field.'})
    return issues


def design_issues(spec):
    """Check independent declarations together, including on a rejected station schema."""
    from pvsyst_auto.engineering.wiring_search import RATINGS
    from ._dc_wiring import normalize_dc_wiring

    def section(record, key):
        value = record.get(key)
        return value if isinstance(value, dict) else {}

    issues = []
    if section(spec, 'design_sources').get('inspect_only') or spec.get('edit'):
        return issues
    if spec.get('new_project'):
        _field_check(issues, 'new_project', project_name, spec['new_project'])
    weather = section(spec, 'weather')
    site = section(section(weather, 'source_format'), 'site')
    for field, key in (('latitude', 'latitude'), ('longitude', 'longitude'), ('altitude', 'altitude_m')):
        if weather.get(field) is not None and key in site and weather[field] != site[key]:
            issues.append({'field': 'weather.' + field, 'message': f'Reconcile weather.{field} with weather.source_format.site.{key}.'})
    wiring = section(spec, 'wiring')
    if isinstance(spec.get('wiring'), dict):
        if section(spec, 'auto_sizing').get('slot_policy'):
            issues.append({'field': 'auto_sizing.slot_policy', 'message': 'Omit slot_policy for uniform wiring; use wiring.available_slots.'})
        if spec.get('template_project') or spec.get('variant'):
            issues.append({'field': 'wiring', 'message': 'Use wiring without a template, or revise the installed project instead.'})
        if not spec.get('design_sources') and (any(key in wiring for key in (*RATINGS, 'rating_reference'))
                                               or (spec.get('purpose') or wiring.get('purpose')) != 'as_built'):
            for field in RATINGS:
                if not is_finite_number(wiring.get(field)) or not 0.001 <= wiring[field] <= 1e6:
                    issues.append({'field': 'wiring.' + field, 'message': f"Supply the {_LIMITS['inverter.' + field]} in A for the selected inverter model."})
            operating, short = (wiring.get(key) for key in RATINGS)
            if is_finite_number(operating) and is_finite_number(short) and short < operating:
                issues.append({'field': 'wiring.' + RATINGS[1], 'message': 'The per-MPPT short-circuit rating cannot be below its operating limit.'})
            if not isinstance(wiring.get('rating_reference'), str) or not wiring['rating_reference'].strip():
                issues.append({'field': 'wiring.rating_reference', 'message': 'Cite the exact inverter model and source of both per-MPPT ratings, not total DC current.'})
    resistance = section(spec, 'losses').get('dc_wiring')
    if resistance is not None:
        _field_check(issues, 'losses.dc_wiring', normalize_dc_wiring, resistance)
    return issues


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
    from ._intake_records import TERM_FIELDS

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
    if stops := sorted(TERM_FIELDS.intersection(summary.get('unresolved', ()))):
        summary['conflict_stops'] = stops
    if evidence:
        summary['equipment_evidence'] = evidence
    for key in ('model_tables', 'plane_evidence'):
        if report.get(key):
            summary[key] = report[key]

"""Turn a document bundle into a traceable project brief and actionable questions."""
from __future__ import annotations

from collections import Counter
import hashlib
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.workflows._conflict_impact import prioritize_questions
from pvsyst_auto.workflows.attachments import read_attachment
from pvsyst_auto.workflows.design_facts import _add_fact, _issue, _key, _put, _same, _collect, _field, resolve_design_facts


_RATINGS = {
    'module': {'pnom_wp':'pnom_w', 'vmp_v':'vmp_v', 'imp_a':'imp_a', 'voc_v':'voc_v', 'isc_a':'isc_a'},
    'inverter': {'nominal_ac_kw':'pnom_ac_kw', 'max_dc_voltage_v':'vabs_max_v', 'mppt_count':'nb_mppt',
                 'mppt_min_v':'vmpp_min_v', 'mppt_max_v':'vmpp_max_v'},
}


def _match(workspace, role, model, maker, confirmed_file, values):
    """An incomplete designation is never enough to bind a regional equipment variant."""
    store = ComponentStore(workspace)
    kind = 'PAN' if role == 'module' else 'OND'
    folder = store._folder(kind)
    paths = [folder / confirmed_file] if confirmed_file else folder.glob('*.' + kind)
    results, read_errors, inspected = [], 0, 0
    for path in paths:
        inspected += 1
        if inspected > 5000:
            raise ValueError('More than 5,000 equipment candidates. Select an exact file')
        try:
            _, data = read_attachment(workspace, str(path.relative_to(workspace)))
            info = store._inspect(kind, data)
            if info.get('format') != 'text' or info.get('structural_errors') or info.get('known_value_errors'):
                raise ValueError('Unreadable equipment')
            name = info.get('model') or ''
            manufacturer = info.get('manufacturer') or ''
            if maker and not _same(manufacturer, maker):
                continue
            if model and _key(model) not in _key(name):
                continue
            specs = store._extract_specs(kind, store._text(kind, data)[1])
            fields = {f:specs.get(k) for f,k in _RATINGS[role].items()}
            supplied = {f:values[f'{role}.{f}'] for f in fields if f'{role}.{f}' in values}
            if any(fields[f] is None or abs(fields[f] - n) > 1e-6 for f,n in supplied.items()):
                continue
            if not (model or confirmed_file or (maker and supplied)):
                continue
            exact = bool(model and _same(name, model))
            results.append({'name':path.name, 'model':name, 'manufacturer':manufacturer, 'exact':exact,
                            'ratings':fields, 'sha256':hashlib.sha256(data).hexdigest()})
        except (ValueError, OSError):
            read_errors += 1
    results.sort(key=lambda item:(not item['exact'], item['name'].casefold(), item['name']))
    eligible = [i for i in results if (i['exact'] and (maker or confirmed_file)) or (confirmed_file and not model)]
    selected = eligible[0] if len(eligible) == 1 and not read_errors else None
    return {'selected': selected, 'candidates':results[:5], 'candidate_count': len(results), 'unreadable':read_errors}


def bind_equipment(workspace, config, spec, report):
    """Cross-check native file references and explicit equipment against exact workspace data."""
    by_id = {f['id']:f for f in report['facts']}
    values = {field: by_id[ref]['value'] for field,ref in report['resolved'].items()}
    for role in _RATINGS:
        direct = spec.get(role, {})
        files = [item['component_files'][role] for item in report['sources'] if item.get('component_files')
                 and (not item.get('group') or _same(item['group'], report['selection'].get('group')))]
        if direct.get('file_name'):
            files.append(direct['file_name'])
        if len({f.casefold() for f in files}) > 1:
            _issue(report, role, 'Project and supplied equipment filenames differ')
            continue
        if not config.get('match_components') and not any(item.get('component_files') and
                (not item.get('group') or _same(item['group'], report['selection'].get('group'))) for item in report['sources']):
            continue
        model = values.get(role+'.model') or direct.get('model')
        maker = values.get(role+'.manufacturer') or direct.get('manufacturer')
        if not files and not (model or maker):
            continue
        try:
            match = _match(Path(workspace), role, model, maker, files[0] if files else None, values)
        except (ValueError, OSError) as exc:
            _issue(report, role, str(exc) if isinstance(exc, ValueError) else 'Cannot inspect the component folder')
            continue
        report.setdefault('equipment_matches', {})[role] = match
        selected = match.get('selected')
        if not selected:
            _issue(report, role, 'No unique verified equipment. Confirm the exact model, manufacturer and file. Partial matches are suggestions only')
            continue
        spec[role] = {'file_name':selected['name']}
        source = {'kind':'workspace_component', 'path':selected['name'], 'sha256':selected['sha256']}
        for key, value in {'file_name':selected['name'], **selected['ratings']}.items():
            field = f'{role}.{key}'
            if value is not None and field not in values:
                fact = _add_fact(report, field, value, status='native_component', source=source)
                report['resolved'][field] = fact['id']
                values[field] = value
        report['applied'][role+'.file_name'] = selected['name']
        report['review_required'] = True
    if 'module.pnom_wp' in values and 'module_count' in values:
        power = round(values['module.pnom_wp'] * values['module_count'] / 1000, 9)
        if 'target_dc_kw' in values and abs(values['target_dc_kw']-power) > .00050001:
            if spec.get('purpose') == 'new_design':
                report['capacity_difference_kw'] = round(power-values['target_dc_kw'],9)
                report['warnings'].append({'field':'target_dc_kw','message':f'Nameplate inventory gives {power:g} kWp, different from the requested design target'})
            else:
                _issue(report,'target_dc_kw','Matched component power and quantity conflict with the as-built rating')
        if 'target_dc_kw' not in values:
            dependencies = [report['resolved'][f] for f in ('module.pnom_wp','module_count')]
            fact = _add_fact(report, 'target_dc_kw', power, status='derived', canonical_unit='kWp', depends=dependencies)
            report['resolved']['target_dc_kw'] = fact['id']
            _put(spec, report, 'target_dc_kw', power)


def decision_brief(spec, report):
    grades = {}
    for fact in report['facts']:
        kind = (fact.get('source') or {}).get('kind')
        grade = {'invalid':'E', 'unknown':'E', 'assumption':'D', 'derived':'C',
                 'transcribed':'D', 'native_component':'B', 'datasheet':'B'}.get(fact['status'], 'A')
        if kind == 'assumption':
            grade = 'D'
        fact['grade'] = grades[fact['id']] = max([grade, *(grades[d] for d in fact['depends_on'])])
    decisions = {field: {'fact':ref, 'level':grades[ref]} for field, ref in report['resolved'].items()}
    blockers = {entry['field'] for entry in report['issues']}
    optional = {'dc_wire_length_m', 'losses.dc_wiring', 'module.imp_a', 'module.isc_a',
                'inverter.mppt_max_operating_current_a', 'inverter.mppt_max_short_circuit_current_a'}
    questions = {}
    for row in report['issues'] + report['questions']:
        field = row['field']
        if field not in blockers:
            if field in decisions or (field in ('module','inverter') and spec.get(field, {}).get('file_name')):
                continue
            if field in ('tilt', 'azimuth'):
                layout = spec.get('ground_layout') or {}
                if spec.get('scope') == 'ground_tracker' and (field == 'tilt' or 'axis_azimuth_deg' in layout):
                    continue
                if layout.get('sub_orientations') or spec.get('fixed_planes'):
                    continue
            if field == 'dc_wire_length_m' and (spec.get('loss_model') or {}).get('string_routes'):
                continue
            if field == 'subarrays' and (spec.get('subarrays') or report.get('wiring_search', {}).get('recommended')):
                continue
            if field == 'dc_wire_length_m' and (spec.get('losses') or {}).get('dc_wiring_loss_pct') is not None:
                continue
        priority = 'blocker' if field in blockers else 'review' if field in optional or field.endswith('.file_name') else 'input'
        questions.setdefault(field, {**row, 'priority':priority})
    ranked_questions, top_question = prioritize_questions(report, list(questions.values()))
    report['questions'] = ranked_questions
    report['top_decision_question'] = top_question
    report['decisions'] = decisions
    report['decision_summary'] = {
        'levels': dict(Counter(item['level'] for item in decisions.values())),
        'unresolved': sorted(blockers),
        'assumed_or_transcribed': sorted(f for f, d in decisions.items() if d['level'] == 'D'),
        'top_question_field': top_question['field'] if top_question else None,
        'conflict_impact_count': len(report.get('conflict_impacts') or ()),
    }
    report['review_required'] |= bool(ranked_questions or report['decision_summary']['assumed_or_transcribed'])
    if report.get('issues'):
        report['decision_summary']['levels']['E'] = len(blockers)
    report['project_input'] = {k:v for k,v in spec.items() if k not in ('expected_design_digest','edit')}


def resolve_bundle(workspace, spec):
    """Resolve each group against one immutable set of extracted rows in inspection mode."""
    config = spec.get('design_sources') or {}
    if not config or (not config.get('inspect_only') and not spec.get('network')) or config.get('group'):
        return resolve_design_facts(workspace, spec)
    initial = {'sources':[], 'issues':[], 'questions':[], 'warnings':[]}
    rows = _collect(Path(workspace), config, initial)
    groups = {_key(row.group):row.group for _,row in rows if row.group and _field(row)}
    collected = (rows, initial['sources'])
    if len(groups) > 1:
        result, report = resolve_design_facts(workspace, {k:v for k,v in spec.items() if k != 'design_sources'})
        report['groups'] = sorted(groups.values(), key=_key)
        report['group_briefs'] = []
        report['sources'] = initial['sources']
        if len(groups) > 16 or initial['issues']:
            if len(groups) > 16:
                _issue(report, 'design_sources.group', 'Choose a group to inspect more than 16 arrays')
        else:
            for group in report['groups']:
                draft = {**spec,'design_sources':{**config,'group':group}}
                if spec.get('network'):
                    for field in ('tilt','azimuth','target_dc_kw','network'):
                        draft.pop(field, None)
                resolved, sub = resolve_design_facts(workspace, draft, collected=collected)
                if not sub['issues']:
                    try:
                        bind_equipment(workspace, config, resolved, sub)
                    except ValueError as exc:
                        _issue(sub, 'design_sources', exc)
                decision_brief(resolved, sub)
                report['group_briefs'].append({'group':group, **{k:v for k,v in sub.items() if k != 'sources'}})
                if sub['issues']:
                    _issue(report, 'design_sources.group.'+group, 'Resolve the conflicts in this group before use')
            report['questions'].append({'field':'design_sources.group','message':'Select the array to simulate or bind the groups to a network'})
    else:
        result, report = resolve_design_facts(workspace, spec, collected=collected)
    for key in ('issues','questions','warnings'):
        report[key].extend(initial[key])
    return result, report

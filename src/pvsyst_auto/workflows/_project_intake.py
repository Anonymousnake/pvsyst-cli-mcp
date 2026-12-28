"""Turn a document bundle into a traceable project brief and actionable questions."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.workflows._conflict_impact import _OPTIONAL_REVIEW, prioritize_questions
from pvsyst_auto.workflows._intake_records import TERM_FIELDS
from pvsyst_auto.workflows._inspection_evidence import inspection_questions, inspection_summary, review_planes
from pvsyst_auto.workflows._ordered_model import ordered_columns
from pvsyst_auto.workflows._source_basis import review_basis
from pvsyst_auto.workflows.attachments import read_attachment
from pvsyst_auto.workflows.design_facts import (
    _FIELDS, _add_fact, _collect, _groups, _issue, _key, _same, resolve_design_facts, revalidate_equipment,
)
from pvsyst_auto.scene._model_identity import same_pan_model


_RATINGS = {
    'module': {'pnom_wp':'pnom_w', 'vmp_v':'vmp_v', 'imp_a':'imp_a', 'voc_v':'voc_v', 'isc_a':'isc_a'},
    'inverter': {'nominal_ac_kw':'pnom_ac_kw', 'max_ac_kw':'pmax_ac_kw', 'max_dc_voltage_v':'vabs_max_v', 'mppt_count':'nb_mppt',
                 'mppt_min_v':'vmpp_min_v', 'mppt_max_v':'vmpp_max_v'},
}


def _match(workspace, role, model, maker, confirmed_file, values):
    """An incomplete designation is never enough to bind a regional equipment variant."""
    store = ComponentStore(workspace)
    kind = 'PAN' if role == 'module' else 'OND'
    folder = store._folder(kind)
    paths = [folder / confirmed_file] if confirmed_file else folder.glob('*.' + kind)
    results, read_errors, inspected = [], 0, 0
    supplied = {key: values[f'{role}.{key}'] for key in _RATINGS[role] if f'{role}.{key}' in values}
    rejected = Counter()
    for path in paths:
        inspected += 1
        if inspected > 5000:
            raise ValueError('More than 5,000 equipment candidates. Select an exact file')
        try:
            _, data = read_attachment(store.workspace, str(path.relative_to(store.workspace)))
            info = store._inspect(kind, data)
            if info.get('format') != 'text' or info.get('structural_errors') or info.get('known_value_errors'):
                raise ValueError('Unreadable equipment')
            name = info.get('model') or ''
            manufacturer = info.get('manufacturer') or ''
            if maker and not _same(manufacturer, maker):
                continue
            exact = bool(model and (same_pan_model(model, name, manufacturer, filename=path.name)
                                    if role == 'module' else _same(name, model)))
            if model and not exact and _key(model) not in _key(name):
                continue
            specs = store._extract_specs(kind, store._text(kind, data)[1])
            fields = {f:specs.get(k) for f,k in _RATINGS[role].items()}
            for key, value in fields.items():
                desc = _FIELDS[f'{role}.{key}']
                if value is not None and not desc.minimum <= value <= desc.maximum:
                    raise ValueError('Equipment rating outside the supported range')
            mismatches = [key for key, value in supplied.items() if fields[key] is None or abs(fields[key] - value) > 1e-6]
            if mismatches:
                rejected.update(mismatches)
                continue
            if not (model or confirmed_file or (maker and supplied)):
                continue
            results.append({'name':path.name, 'model':name, 'manufacturer':manufacturer, 'exact':exact,
                            'ratings':fields, 'sha256':info['sha256']})
        except (ValueError, OSError):
            read_errors += 1
    results.sort(key=lambda item:(not item['exact'], item['name'].casefold(), item['name']))
    eligible = [i for i in results if (i['exact'] and (maker or confirmed_file)) or (confirmed_file and not model)]
    selected = eligible[0] if len(eligible) == 1 and not read_errors else None
    return {'selected': selected, 'candidates':results[:5], 'candidate_count': len(results), 'unreadable':read_errors,
            'rating_filters': supplied, 'rejected_by_rating': dict(rejected)}


def bind_equipment(workspace, config, spec, report):
    """Cross-check native file references and explicit equipment against exact workspace data."""
    by_id = {f['id']:f for f in report['facts']}
    values = {field: by_id[ref]['value'] for field,ref in report['resolved'].items()}
    components = [item['component_files'] for item in report['sources'] if item.get('component_files')
                  and (not item.get('group') or _same(item['group'], report['selection'].get('group')))]
    added_ratings = False

    def match_issue(role, message):
        if {'field': role, 'message': message} not in report['issues']:
            _issue(report, role, message)

    for role in _RATINGS:
        direct = spec.get(role) or {}
        files = [item[role] for item in components]
        if direct.get('file_name'):
            files.append(direct['file_name'])
        if len({f.casefold() for f in files}) > 1:
            match_issue(role, 'Project and supplied equipment filenames differ')
            continue
        selected_rating = role == 'inverter' and files and (config.get('inverter_rating_source') or
                           (config.get('select_sources') or {}).get('inverter.nominal_ac_kw'))
        if not config.get('match_components') and not selected_rating and not components:
            continue
        model = values.get(role+'.model') or direct.get('model')
        maker = values.get(role+'.manufacturer') or direct.get('manufacturer')
        if not files and not (model or maker):
            continue
        try:
            match = _match(Path(workspace), role, model, maker, files[0] if files else None, values)
        except (ValueError, OSError) as exc:
            match_issue(role, str(exc) if isinstance(exc, ValueError) else 'Cannot inspect the component folder')
            continue
        previous = report.get('equipment_matches', {}).get(role, {}).get('selected')
        if previous:
            if not match['selected'] or match['selected']['sha256'] != previous['sha256']:
                match_issue(role, 'Equipment changed after document matching')
            continue
        report.setdefault('equipment_matches', {})[role] = match
        selected = match.get('selected')
        if not selected:
            message = 'No unique verified equipment. Confirm the exact model, manufacturer and file. Partial matches are suggestions only.'
            if match['rating_filters']:
                message += f" Supplied ratings filter candidates before selection; {match['candidate_count']} remain."
            if match['rejected_by_rating']:
                names = ', '.join(f'{role}.{key}' for key in match['rejected_by_rating'])
                message += f' Check missing or mismatched {names} in the workspace file.'
            if role == 'inverter' and 'nominal_ac_kw' in match['rejected_by_rating']:
                message += ' Compare rated AC power to OND PNomConv, not maximum AC power (PMaxOUT).'
            match_issue(role, message)
            continue
        spec[role] = {'file_name':selected['name']}
        source = {'kind':'workspace_component', 'path':selected['name'], 'sha256':selected['sha256']}
        for key, value in {'file_name':selected['name'], **selected['ratings']}.items():
            field = f'{role}.{key}'
            if value is not None and field not in values:
                unit = _FIELDS[field].unit if field in _FIELDS else ''
                fact = _add_fact(report, field, value, status='native_component', source=source,
                                 scope={'equipment': role, 'model': selected['model']}, canonical_unit=unit)
                report['resolved'][field] = fact['id']
                values[field] = value
                added_ratings |= key != 'file_name'
        report['applied'][role+'.file_name'] = selected['name']
        report['review_required'] = True
    if added_ratings:
        revalidate_equipment(spec, report)
    if report.get('equipment_matches') or report['issues']:
        decision_brief(spec, report)


def decision_brief(spec, report):
    grades = {}
    for fact in report['facts']:
        kind = (fact.get('source') or {}).get('kind')
        grade = {'invalid':'E', 'unknown':'E', 'selectable':'D', 'assumption':'D', 'derived':'C',
                 'transcribed':'D', 'native_component':'B', 'datasheet':'B'}.get(fact['status'], 'A')
        if kind == 'assumption':
            grade = 'D'
        fact['grade'] = grades[fact['id']] = max([grade, *(grades[d] for d in fact['depends_on'])])
    blockers = {entry['field'] for entry in report['issues']}
    decisions = {} if blockers & TERM_FIELDS else {
        field: {'fact':ref, 'level':grades[ref]} for field, ref in report['resolved'].items()
    }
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
        priority = 'blocker' if field in blockers else 'review' if field in _OPTIONAL_REVIEW or field.endswith('.file_name') else 'input'
        questions.setdefault(field, {**row, 'priority':priority})
    inspection_questions(report, questions)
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
    inspection_summary(report)
    report['review_required'] |= bool(ranked_questions or report['decision_summary']['assumed_or_transcribed'])
    if report.get('issues'):
        report['decision_summary']['levels']['E'] = len(blockers)
    report['project_input'] = {k:v for k,v in spec.items() if k not in ('expected_design_digest','edit')}
    if blockers & TERM_FIELDS and (ref := report['resolved'].get('purpose')):
        purpose = next(fact['value'] for fact in report['facts'] if fact['id'] == ref)
        report['project_input'].setdefault('purpose', purpose)


def resolve_bundle(workspace, spec):
    """Resolve each group against one immutable set of extracted rows in inspection mode."""
    config = spec.get('design_sources') or {}
    if not isinstance(config, dict) or not isinstance(config.get('sources'), list):
        return resolve_design_facts(workspace, spec)
    initial = {'sources':[], 'issues':[], 'questions':[], 'warnings':[]}
    documents = []
    rows = _collect(Path(workspace), config, initial, document_blocks=documents)
    groups = _groups(rows)

    def resolve_scope(draft):
        settings = draft['design_sources']
        group = settings.get('group')

        def included(name):
            return not name or not group or _key(name) == _key(group)

        tables = [dict(table) for table in initial.get('model_tables', ()) if included(table.get('group'))]
        scoped = [(source, row) for source, row in rows if included(row.group)] if tables else rows
        scoped = ordered_columns(scoped, tables, settings, draft)
        collected = (scoped, initial['sources'], *initial['issues'])
        resolved, brief = resolve_design_facts(workspace, draft, collected=collected)
        if tables:
            brief['model_tables'] = tables
        review_planes(brief, [plane for plane in initial.get('plane_evidence', ()) if included(plane['group'])])
        review_basis(documents, settings, resolved, brief)
        return resolved, brief

    if len(groups) > 1 and not config.get('group') and (config.get('inspect_only') or spec.get('network')):
        result, report = resolve_design_facts(workspace, {k:v for k,v in spec.items() if k != 'design_sources'})
        report['groups'] = sorted(groups.values(), key=_key)
        report['group_briefs'] = []
        report['sources'] = initial['sources']
        if len(groups) > 16:
            _issue(report, 'design_sources.group', 'Choose a group to inspect more than 16 arrays')
        report['issues'].extend(initial['issues'])
        if not report['issues']:
            for group in report['groups']:
                draft = {**spec,'design_sources':{**config,'group':group}}
                if spec.get('network'):
                    for field in ('tilt','azimuth','target_dc_kw','network'):
                        draft.pop(field, None)
                resolved, sub = resolve_scope(draft)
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
        result, report = resolve_scope(spec)
    for key in ('questions','warnings'):
        report[key].extend(initial[key])
    return result, report

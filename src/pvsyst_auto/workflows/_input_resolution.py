"""Resolve caller documents and physical wiring before starting any native workflow."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pvsyst_auto.engineering.wiring_search import solve_wiring
from pvsyst_auto.workflows._design_quantity_scope import quantity_identifiers
from pvsyst_auto.workflows._intake_records import TERM_FIELDS
from pvsyst_auto.workflows._project_intake import bind_equipment, decision_brief, resolve_bundle
from pvsyst_auto.workflows.design_facts import _get, _put, _same


def _issue(report, field, message):
    report['issues'].append({'field': field, 'message': str(message)})


def _source_minimum(report):
    if any(conflict['field'] in TERM_FIELDS for conflict in report['conflicts']):
        return None
    reference = report.get('resolved', {}).get('design_min_temp_c')
    if reference is not None:
        return next(fact['value'] for fact in report['facts'] if fact['id'] == reference)
    return None


def _apply_design_minimum(spec, report, minimum):
    """Bind the selected site minimum to the envelope that actually qualifies cold Voc."""
    if minimum is None:
        return
    paths = ('auto_sizing.min_ambient_c', 'capacity.design_min_temperature_c',
             'electrical_design.temperatures.min_ambient_c', 'electrical_basis.min_ambient_temp_c')
    destination = next((path for path in paths[1:] if spec.get(path.split('.')[0]) is not None), paths[0])
    if spec.get('scope') == 'roof_house':
        destination = 'electrical_basis.min_ambient_temp_c'
    for path in paths:
        explicit = _get(spec, path)
        if explicit is not None and not _same(explicit, minimum):
            _issue(report, path, f'Explicit {path} ({explicit}) conflicts with design_min_temp_c ({minimum}); '
                                 'reconcile the cold Voc design temperature')
            return
    _put(spec, report, destination, minimum)


def _bind_design_minimum(spec, report):
    _apply_design_minimum(spec, report, _source_minimum(report))
    for group in report.get('group_briefs', ()):
        minimum = _source_minimum(group)
        if minimum is None:
            continue
        _apply_design_minimum(group['project_input'], group, minimum)
        if group['issues'] and not any(issue['field'] == 'design_sources.group.' + group['group']
                                       for issue in report['issues']):
            _issue(report, 'design_sources.group.' + group['group'], 'Resolve the group design temperature conflict')
        if spec.get('network'):
            _apply_design_minimum(spec, report, minimum)


def as_built_issues(spec):
    if not spec.get('subarrays'):
        yield 'subarrays', 'as_built requires declared subarrays. Supply the physical wiring or resolve missing facts first'
    for role in ('module', 'inverter'):
        if not ((spec.get(role) or {}).get('file_name') or '').strip():
            yield role + '.file_name', f'Lock the installed {role} file before as-built sizing'


def layout_conflict(spec, *, wiring=None, network=None, explicit_rows=False):
    """Explain incompatible geometry and circuit choices before solving or normalizing them."""
    scope = spec.get('scope', 'fixed_unshaded_grid')
    fixed = scope == 'fixed_unshaded_grid'
    ground = spec.get('ground_layout')
    planes = spec.get('fixed_planes')
    nested = (network or {}).get('fixed_planes')
    rows = spec.get('subarrays') or []
    if not fixed and (planes or nested or wiring is not None):
        reason = 'Incompatible geometry and wiring'
    elif fixed and ground is not None:
        reason = 'ground_layout requires a ground scope'
    elif planes and nested and planes != nested:
        return (f'fixed_planes={planes!r} conflicts with network.fixed_planes={nested!r}. '
                'Declare the planes once or match both lists in orientation order.')
    elif network and (explicit_rows or wiring is not None):
        reason = 'network replaces explicit subarrays and wiring search'
    elif wiring is not None and (len(planes or []) > 1 or len(rows) > 1
                                 or rows and rows[0].get('power_sharing_inverter_id', -1) >= 0):
        reason = 'Uniform wiring search requires one plane and at most one unshared subarray'
    else:
        return None

    fields = [f'scope={scope!r}']
    if ground is not None:
        fields.append(f"ground_layout.shed_count={ground['shed_count']}" if 'shed_count' in ground else 'ground_layout')
    for name, items in (('fixed_planes', planes), ('network.fixed_planes', nested), ('subarrays', rows)):
        if items:
            fields.append(f'{name}={len(items)}')
    if wiring is not None:
        fields.append(f"wiring.inverter_count={wiring['inverter_count']}" if 'inverter_count' in wiring else 'wiring')
        if len(rows) == 1 and rows[0].get('power_sharing_inverter_id', -1) >= 0:
            fields.append(f"subarrays[0].power_sharing_inverter_id={rows[0]['power_sharing_inverter_id']}")
    if network:
        fields.extend(f'network.{key}={len(network[key])}' for key in ('zones', 'inverters') if key in network)
    return (f"{reason}: {', '.join(fields)}. "
            "ground_sheds/ground_tracker: use ground_layout with subarrays or network; omit fixed_planes, "
            "network.fixed_planes and wiring. fixed_unshaded_grid: omit ground_layout; use fixed_planes with "
            "subarrays or network, or wiring for one uniform plane.")


def _source_purpose(report, declared_rows):
    statuses = {row['status'].casefold() for fact in report['facts']
                if fact['field'] == 'feeder_summary' and fact['status'] != 'assumption'
                and (row := (fact['source'] or {}).get('register')) and row.get('status')}
    if statuses == {'required'}:
        return 'new_design'
    circuit = {'modules_per_string', 'string_count', 'inverter_count', 'used_mppt_count'}
    if declared_rows or circuit <= report['topology'].keys() or statuses & {'connected', 'energized', 'energised', 'live'}:
        return 'as_built'
    return 'new_design'


class _SourceReport(dict):
    source_binding: dict


def binding_digest(binding):
    def checksum(value):
        encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
        return hashlib.sha256(encoded.encode()).hexdigest()

    base = checksum(binding['base'])
    extension = binding['extension']
    return base if extension is None else checksum([base, *extension])


def resolve_project_inputs(store, spec, *, manifest=None):
    raw = spec.get('design_sources')
    wiring = spec.get('wiring')
    network = spec.get('network')
    loss_model = spec.get('loss_model')
    placement = spec.get('placement')
    routes = spec.get('routed_network')
    if raw is None and wiring is None and network is None and loss_model is None and not placement and not routes:
        return spec, None
    requested = {k:spec[k] for k in ('subarrays','electrical_design','capacity','template_project','wiring','edit','shade_aware_mppt','variant') if spec.get(k)}
    spec, report = resolve_bundle(store.workspace, spec)
    _bind_design_minimum(spec, report)
    if manifest:
        report['manifest'] = manifest
    if raw and not report['issues'] and not report.get('group_briefs'):
        try:
            bind_equipment(store.workspace, raw, spec, report)
        except ValueError as exc:
            _issue(report, 'design_sources', exc)
    if placement and not report['issues']:
        from pvsyst_auto.workflows.ground_placement import resolve_placement
        try:
            spec, plan = resolve_placement(store,spec)
            report['placement'] = plan
            report['issues'].extend(plan['issues'])
            network = spec.get('network')
            routes = plan.get('routed_network') or routes
        except (ValueError, KeyError, OSError, ArithmeticError) as exc:
            _issue(report,'placement',exc)
    spec.pop('routed_network', None)
    spec.pop('wiring', None)
    spec.pop('network', None)
    conflict = layout_conflict(spec, wiring=wiring, network=network, explicit_rows='subarrays' in requested)
    if conflict:
        _issue(report, 'network' if network else 'wiring' if wiring is not None else 'fixed_planes', conflict)
    elif network and requested:
        _issue(report, 'network', 'Do not combine network with ' + ', '.join(requested))
    if (raw and 'purpose' not in spec and wiring is None and not report['issues']
            and not report['conflicts'] and not report.get('group_briefs')):
        spec['purpose'] = _source_purpose(report, 'subarrays' in requested)
    if network and not report['issues']:
        from pvsyst_auto.workflows._network_design import resolve_network
        try:
            resolve_network(store, spec, report, network)
            if placement and not report['issues']:
                from pvsyst_auto.workflows.physical_design import bind_ground
                bind_ground(report)
        except (ValueError, KeyError, OSError) as exc:
            _issue(report, 'network', exc)
    if spec.get('scope') == 'stand_alone' or spec.get('zones') or spec.get('variant_policy') == 'independent':
        _issue(report, 'scope', 'Resolve design sources separately for each grid project')
    if raw and not report['facts'] and not report.get('group_briefs'):
        _issue(report, 'design_sources', 'No labelled design values could be bound to the supplied sources')
    spec.setdefault('weather', {}).setdefault('mode', 'existing')
    if wiring is not None and not report['issues']:
        try:
            _resolve_wiring(store, spec, wiring, report)
        except (ValueError, KeyError, OSError) as exc:
            _issue(report, 'wiring', exc)
    if (spec.get('purpose') == 'as_built' and spec.get('scope') != 'roof_house'
            and not (raw or {}).get('inspect_only') and not report['issues']):
        for field, message in as_built_issues(spec):
            _issue(report, field, message)
    if routes and not report['issues']:
        from pvsyst_auto.workflows.physical_design import bind_routes
        try:
            bind_routes(spec, report, routes)
            loss_model = spec.get('loss_model')
        except (ValueError, KeyError, OSError, ArithmeticError) as exc:
            _issue(report,'routed_network',exc)
    if loss_model and not report['issues']:
        from pvsyst_auto.workflows._loss_model import resolve_losses
        try:
            report['loss_decisions'] = resolve_losses(spec,loss_model)
            report['review_required'] = True
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            _issue(report, 'loss_model', exc)
    report = _SourceReport(report)
    base = [raw, manifest, wiring, network, loss_model, report.get('network_hashes'),
            report['sources'], report.get('equipment_matches')]
    extension = [placement, routes, report.get('asset_summary')] if placement or routes else None
    report.source_binding = json.loads(json.dumps(dict(base=base, extension=extension), allow_nan=False))
    report['binding_sha256'] = binding_digest(report.source_binding)
    if spec.get('scope') == 'roof_house':
        if (
            spec.get('auto_layout')
            or spec.get('layout')
            or spec.get('physical_layout')
            or not report.get('topology')
        ):
            report['questions'] = [
                q for q in report.get('questions', [])
                if not (isinstance(q, dict) and q.get('field') == 'subarrays'
                        and q.get('message') == 'Map the extracted wiring manually for this design scope.')
            ]
    if raw or network:
        if report.get('issues') and report.get('wiring_search'):
            report['wiring_search']['recommended'] = None
        decision_brief(spec, report)
    return spec, report


def _resolve_wiring(store, spec, wiring, report):
    explicit = wiring.get('purpose') or (spec.get('purpose') and 'purpose' not in report.get('applied', {}))
    if report.get('sources') and not explicit:
        raise ValueError("Document-backed wiring search requires an explicit purpose ('as_built' or 'new_design') "
                         "to prevent altering installed wiring")
    if any(spec.get(k) is not None for k in ('electrical_design', 'capacity', 'template_project', 'variant')):
        raise ValueError('Choose either wiring search or a template/declared design envelope')
    if spec.get('purpose') and wiring.get('purpose') and spec['purpose'] != wiring['purpose']:
        raise ValueError('Conflicting design purpose')
    w = {**wiring, 'purpose':spec.get('purpose') or wiring.get('purpose', 'new_design')}
    rows = spec.get('subarrays')
    known = dict(report['topology'])
    if rows:
        for field, qty in [('modules_per_string','n_mod_serie'),('string_count','n_string_ch'),('inverter_count','n_inverter')]:
            value = rows[0].get(qty, 1)
            if known.setdefault(field, value) != value:
                raise ValueError(f'Locked {field} conflicts with explicit subarrays')
    for field in ('modules_per_string','module_count','string_count','inverter_count','combiner_boxes'):
        if field in known:
            if w.get(field,known[field]) != known[field]:
                raise ValueError(f'Locked {field} conflicts with source wiring')
            w[field] = known[field]
    for role in ('module', 'inverter'):
        if not ((spec.get(role) or {}).get('file_name') or '').strip():
            raise ValueError(f'Provide an exact {role}.file_name for constrained wiring search')
    opts = dict(spec.get('auto_sizing') or {})
    if opts.get('allow_asymmetric_mppt') or opts.get('slot_policy'):
        raise ValueError('Uniform search uses all declared MPPTs. Supply available_slots and uniform groups')
    report['requested_target_dc_kw'] = spec.get('target_dc_kw')
    report['wiring_constraints'] = w
    search = solve_wiring(store, pan_name=spec['module']['file_name'], ond_name=spec['inverter']['file_name'],
                          target_dc_kw=spec.get('target_dc_kw'), wiring=w, **opts)
    report['wiring_search'] = search
    report['review_required'] = True
    report['issues'].extend(search['issues'])
    report['questions'].extend({'field':'wiring','message':message} for message in search.get('questions', []))
    plan = search['recommended']
    if search['issues']:
        return
    if not plan:
        raise ValueError('Multiple feasible as-built connections. Confirm a locked quantity before simulation')
    old = rows[0] if rows else {}
    ports = plan['inverter_count'] * plan['mppt_per_inverter']
    if w['purpose'] == 'as_built':
        if not w.get('modules_per_string') or not (w.get('module_count') or w.get('string_count')):
            raise ValueError('Lock the installed modules_per_string and string_count or module_count before as-built sizing')
        target = spec.get('target_dc_kw')
        if target is not None and abs(plan['installed_dc_kw'] - target) > 0.00050001:
            raise ValueError('As-built wiring cannot change the declared target_dc_kw')
    for field, actual in (('modules_per_string', plan['series_modules']), ('string_count', plan['string_count']),
                          ('module_count', plan['series_modules'] * plan['string_count']),
                          ('inverter_count', plan['inverter_count'])):
        if field in w and w[field] != actual:
            raise ValueError(f'Proposed wiring would change locked {field}')
    if known.get('used_mppt_count', ports) != ports:
        raise ValueError('Proposed wiring would change the source used_mppt_count')
    loading = plan['parallel_strings_per_mppt']
    if known.get('strings_per_mppt', loading) != loading or any(
            count != loading for count in known.get('mppt_allocation', {}).values()):
        raise ValueError('Proposed wiring would change the source MPPT allocation')
    if old.get('n_inv_mppt', ports) != ports:
        raise ValueError('Declared MPPT count differs from the proposed wiring')
    if old.get('strings_per_mppt') and any(n != plan['parallel_strings_per_mppt'] for n in old['strings_per_mppt']):
        raise ValueError('Declared port wiring is not uniform')
    spec['subarrays'] = [{**old, 'n_mod_serie':plan['series_modules'], 'n_string_ch':plan['string_count'],
                          'n_inv_mppt':ports, 'n_inverter':plan['inverter_count']}]
    spec.update(target_dc_kw=plan['installed_dc_kw'], purpose=w['purpose'], sizing_mode='strict')
    for k in ('min_dc_ac_ratio','max_dc_ac_ratio','capacity_tolerance_pct','allow_asymmetric_mppt','slot_policy'):
        opts.pop(k, None)
    spec['auto_sizing'] = opts


def bind_source_evidence(report, spec, components):
    """Cross-check explicit component files with named STC and converter ratings."""
    if not report:
        return
    for role, kind in [('module','PAN'), ('inverter','OND')]:
        digest = report.get('device_check',{}).get('sha256',{}).get(kind)
        if digest and digest != components[kind].get('sha256'):
            raise ValueError(f'{role} changed after device qualification')
        match = report.get('equipment_matches', {}).get(role, {}).get('selected')
        if match and match['sha256'] != components[kind].get('sha256'):
            raise ValueError(f'{role} changed after document matching')
    for group in report.get('group_briefs',[]):
        for role, kind in [('module','PAN'),('inverter','OND')]:
            match = group.get('equipment_matches',{}).get(role,{}).get('selected')
            if match and match['sha256'] != components[kind].get('sha256'):
                raise ValueError(f'Equipment changed after matching group {group["group"]}')
    facts = {f['id']: f for f in report['facts']}
    for field, kind, key in [('module.pnom_wp','PAN','PNom'), ('inverter.nominal_ac_kw','OND','PNomConv'),
                              ('inverter.max_ac_kw','OND','PMaxOUT'),
                              ('inverter.mppt_count','OND','NbMPPT'), ('inverter.max_dc_voltage_v','OND','VAbsMax')]:
        record = facts.get(report['resolved'].get(field))
        declared = components[kind]['electrical']['fields'].get(key, {})
        if record and declared.get('status') == 'declared' and abs(record['value']-declared['value']) > 1e-6:
            raise ValueError(f'{field} disagrees with {Path(components[kind]["name"]).name} {key}')
    if spec.get('purpose') == 'as_built' and report.get('topology') and not spec.get('subarrays'):
        raise ValueError('Unresolved as-built equipment connections')


def _compact_decisions(decisions):
    if not isinstance(decisions, dict):
        return None
    out = {}
    for field, item in list(decisions.items())[:80]:
        if isinstance(item, dict):
            entry = {k: item[k] for k in ('fact', 'level') if k in item and item[k] is not None}
            if entry:
                out[field] = entry
        elif isinstance(item, str):
            out[field] = item
    return out


def _redacted_sources(sources):
    if not isinstance(sources, list):
        return []
    return [
        {k: src[k] for k in ('id', 'kind', 'format', 'sha256') if k in src and src[k] is not None}
        for src in sources[:50]
        if isinstance(src, dict)
    ]


def _local_quantity_count(report):
    return sum(1 for fact in report.get('facts') or () if isinstance(fact, dict) and quantity_identifiers(fact))


def summarize_sources(report):
    raw_sources = report.get('sources') or []
    raw_conflicts = report.get('conflicts') or []
    summary = {
        **{k: report[k] for k in (
            'issues', 'warnings', 'questions', 'review_required', 'selection', 'topology',
            'groups', 'verified_totals', 'capacity_difference_kw', 'network_summary', 'device_check',
            'asset_summary', 'routing_summary', 'decision_summary', 'top_decision_question',
            'loss_decisions', 'manifest', 'equipment_matches', 'applied', 'binding_sha256', 'source_basis',
            'wiring_search', 'wiring_constraints', 'requested_target_dc_kw',
        ) if k in report},
        'sources': _redacted_sources(raw_sources),
        'source_count': len(raw_sources) if isinstance(raw_sources, list) else int(report.get('source_count', 0)),
        'fact_count': len(report['facts']) if isinstance(report.get('facts'), list) else int(report.get('fact_count', 0)),
        'conflicts': raw_conflicts[:20] if isinstance(raw_conflicts, list) else [],
        'conflict_count': len(raw_conflicts) if isinstance(raw_conflicts, list) else int(report.get('conflict_count', 0)),
    }
    if count := _local_quantity_count(report):
        summary['local_quantity_count'] = count
    local_groups = [{'group': brief.get('group'), 'local_quantity_count': count}
                    for brief in report.get('group_briefs') or ()
                    if isinstance(brief, dict) and (count := _local_quantity_count(brief))]
    if local_groups:
        summary['local_quantity_groups'] = local_groups[:16]
    if 'conflict_impacts' in report and isinstance(report['conflict_impacts'], list):
        summary['conflict_impacts'] = report['conflict_impacts'][:10]
    if report.get('constraint_checks'):
        summary['constraint_checks'] = [{key: check[key] for key in ('field', 'status', 'message', 'action', 'fact')
                                         if key in check} for check in report['constraint_checks']]
    if 'decisions' in report:
        compact_dec = _compact_decisions(report['decisions'])
        if compact_dec is not None:
            summary['decisions'] = compact_dec
    return summary

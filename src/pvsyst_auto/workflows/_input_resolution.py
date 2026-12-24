"""Resolve caller documents and physical wiring before starting any native workflow."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pvsyst_auto.engineering.wiring_search import solve_wiring
from pvsyst_auto.workflows._project_intake import bind_equipment, decision_brief, resolve_bundle


def _issue(report, field, message):
    report['issues'].append({'field': field, 'message': str(message)})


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
    if network and requested:
        _issue(report, 'network', 'Do not combine network with ' + ', '.join(requested))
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
    if spec.get('subarrays') and raw and 'purpose' not in spec and not wiring:
        spec['purpose'] = 'as_built'
    if raw and not report['facts'] and not report.get('group_briefs'):
        _issue(report, 'design_sources', 'No labelled design values could be bound to the supplied sources')
    spec.setdefault('weather', {}).setdefault('mode', 'existing')
    if wiring is not None and not report['issues']:
        try:
            _resolve_wiring(store, spec, wiring, report)
        except (ValueError, KeyError, OSError) as exc:
            _issue(report, 'wiring', exc)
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
    report['binding_sha256'] = hashlib.sha256(json.dumps([raw, manifest, wiring, network, loss_model, report.get('network_hashes'), report['sources'], report.get('equipment_matches')], sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    if placement or routes:
        report['binding_sha256'] = hashlib.sha256(json.dumps([report['binding_sha256'], placement, routes,
            report.get('asset_summary')],sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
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
        decision_brief(spec, report)
    return spec, report


def _resolve_wiring(store, spec, wiring, report):
    if report.get('sources') and not (spec.get('purpose') or wiring.get('purpose')):
        raise ValueError("Document-backed wiring search requires an explicit purpose ('as_built' or 'new_design') "
                         "to prevent altering installed wiring")
    if spec.get('scope', 'fixed_unshaded_grid') != 'fixed_unshaded_grid':
        raise ValueError('Uniform wiring search supports fixed planes. Use explicit groups for other layouts')
    if any(spec.get(k) is not None for k in ('electrical_design', 'capacity', 'template_project', 'variant')):
        raise ValueError('Choose either wiring search or a template/declared design envelope')
    if spec.get('purpose') and wiring.get('purpose') and spec['purpose'] != wiring['purpose']:
        raise ValueError('Conflicting design purpose')
    w = {**wiring, 'purpose':spec.get('purpose') or wiring.get('purpose', 'new_design')}
    rows = spec.get('subarrays')
    if rows and (len(rows) != 1 or rows[0].get('power_sharing_inverter_id', -1) >= 0):
        raise ValueError('Use separate explicit subarrays for shared or mixed wiring')
    known = dict(report['topology'])
    if rows:
        for field, qty in [('modules_per_string','n_mod_serie'),('string_count','n_string_ch'),('inverter_count','n_inverter')]:
            if qty in rows[0]:
                known[field] = rows[0][qty]
    for field in ('modules_per_string','module_count','string_count','inverter_count','combiner_boxes'):
        if field in known:
            if w.get(field,known[field]) != known[field]:
                raise ValueError(f'Locked {field} conflicts with source wiring')
            w[field] = known[field]
    for role in ('module', 'inverter'):
        if not (spec.get(role) or {}).get('file_name'):
            raise ValueError(f'Provide an exact {role}.file_name for constrained wiring search')
    opts = dict(spec.get('auto_sizing') or {})
    if opts.get('allow_asymmetric_mppt') or opts.get('slot_policy'):
        raise ValueError('Uniform search uses all declared MPPTs. Supply available_slots and uniform groups')
    search = solve_wiring(store, pan_name=spec['module']['file_name'], ond_name=spec['inverter']['file_name'],
                          target_dc_kw=spec.get('target_dc_kw'), wiring=w, **opts)
    report['wiring_search'] = search
    report['review_required'] = True
    report['issues'].extend(search['issues'])
    report['questions'].extend({'field':'wiring','message':message} for message in search.get('questions', []))
    plan = search['recommended']
    if not plan:
        if not search['issues']:
            raise ValueError('Multiple feasible as-built connections. Confirm a locked quantity before simulation')
        return
    old = rows[0] if rows else {}
    ports = plan['inverter_count'] * plan['mppt_per_inverter']
    if old.get('n_inv_mppt', ports) != ports:
        raise ValueError('Declared MPPT count differs from the proposed wiring')
    if old.get('strings_per_mppt') and any(n != plan['parallel_strings_per_mppt'] for n in old['strings_per_mppt']):
        raise ValueError('Declared port wiring is not uniform')
    spec['subarrays'] = [{**old, 'n_mod_serie':plan['series_modules'], 'n_string_ch':plan['string_count'],
                          'n_inv_mppt':ports, 'n_inverter':plan['inverter_count']}]
    report['requested_target_dc_kw'] = spec.get('target_dc_kw')
    report['wiring_constraints'] = w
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


def summarize_sources(report):
    raw_sources = report.get('sources') or []
    raw_conflicts = report.get('conflicts') or []
    summary = {
        **{k: report[k] for k in (
            'issues', 'warnings', 'questions', 'review_required', 'selection', 'topology',
            'groups', 'verified_totals', 'capacity_difference_kw', 'network_summary', 'device_check',
            'asset_summary', 'routing_summary', 'decision_summary', 'top_decision_question',
            'loss_decisions', 'manifest', 'equipment_matches', 'applied', 'binding_sha256',
            'wiring_search', 'wiring_constraints', 'requested_target_dc_kw',
        ) if k in report},
        'sources': _redacted_sources(raw_sources),
        'source_count': len(raw_sources) if isinstance(raw_sources, list) else int(report.get('source_count', 0)),
        'fact_count': len(report['facts']) if isinstance(report.get('facts'), list) else int(report.get('fact_count', 0)),
        'conflicts': raw_conflicts[:20] if isinstance(raw_conflicts, list) else [],
        'conflict_count': len(raw_conflicts) if isinstance(raw_conflicts, list) else int(report.get('conflict_count', 0)),
    }
    if 'conflict_impacts' in report and isinstance(report['conflict_impacts'], list):
        summary['conflict_impacts'] = report['conflict_impacts'][:10]
    if 'decisions' in report:
        compact_dec = _compact_decisions(report['decisions'])
        if compact_dec is not None:
            summary['decisions'] = compact_dec
    return summary

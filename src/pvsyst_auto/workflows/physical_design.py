"""Bind physical assets and loss estimates to one native design and its evidence."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import math


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(',',':')).encode()).hexdigest()


def _asset_summary(modules, strings, inverter_ids, table_count):
    # A cell may be available without being installed. Only connected cells enter the BOM.
    connected = {k:v for k,v in modules if v is not None}
    members = [k for s in strings for k in s['module_ids']]
    if (len(connected) != len(members) or len(set(members)) != len(members) or
            any(connected.get(k) != s['string_id'] for s in strings for k in s['module_ids'])):
        raise ValueError('Physical assignment must conserve every installed module exactly once')
    if len({s['string_id'] for s in strings}) != len(strings):
        raise ValueError('Duplicate physical string ID')
    ports = {(s['inverter_id'], s['port_id']) for s in strings}
    devices = {device for device,_ in ports}
    if devices != set(inverter_ids):
        raise ValueError('Inverter inventory and physical port assignments disagree')
    return dict(module_count=len(members), string_count=len(strings), used_mppt_count=len(ports),
                inverter_count=len(devices), table_count=table_count, connectivity_sha256=_digest(strings))


def prepare_roof(store, spec):
    from pvsyst_auto.workflows.physical_layout import resolve_physical_layout
    resolved, layout = resolve_physical_layout(store,spec)
    summary = _asset_summary(((m['module_id'],m['string_id']) for m in layout['modules']),layout['strings'],
        [inv['inverter_id'] for inv in layout['inverters'] if inv['used_strings']],layout['table_count'])
    if summary['module_count'] != layout['module_count'] or summary['string_count'] != layout['string_count']:
        raise ValueError('Roof BOM disagrees with table or string placement')
    lengths = [s['total_length_estimate_m'] for s in layout['strings']]
    summary.update(known_conductor_m=round(math.fsum(d for d in lengths if d is not None),6),
                   incomplete_routes=lengths.count(None), length_basis='estimated_polarity_runs_and_series_links',
                   native_loss_applied=False, unconfirmed=dict(Counter(item['code'] for item in layout['unconfirmed'])))
    summary['conductor_requested'] = bool((spec.get('roof_evidence') or {}).get('conductor'))
    layout['asset_summary'] = summary
    return resolved, layout


def attach_roof(result, layout, verbose):
    layout['native_consumption_verified'] = result.get('native_consumption_verified') is True
    layout['asset_summary']['native_loss_applied'] = layout['native_consumption_verified'] and layout['asset_summary']['conductor_requested']
    if layout['unconfirmed'] and result.get('status') in ('ok','completed'):
        result['status'] = 'needs_review'
    result['physical_layout'] = layout if verbose else {k:layout[k] for k in (
        'status','asset_summary','projection','nominal_dc_kw','nominal_ac_kw','native_consumption_verified','shade_basis')}


def bind_ground(report):
    plan = report['placement']
    inventory = plan['inventory']
    mapping = report['networks'][0]['search']['recommended']['mapping']
    ports = {(inv['id'],p['mppt']):p['native_subarray_id'] for inv in mapping['inverters'] for p in inv['ports']}
    if any(ports.get((p['inverter_id'],p['mppt']))!=p['native_subarray_id'] for p in inventory['ports']):
        raise ValueError('Ground MPPT ownership changed after physical placement')
    assigned = {s['id']:(s['inverter_id'],s['mppt'],s['modules_per_string']) for s in mapping['strings']}
    if mapping['inferred_string_groups'] or len(assigned)!=len(inventory['strings']):
        raise ValueError('Ground placement needs explicit physical endpoints')
    strings = []
    for row in inventory['strings']:
        device,port = row['inverter_id'],row['mppt']
        if assigned.get(row['id'])!=(device,port,len(row['module_ids'])):
            raise ValueError('A physical string moved after network sizing')
        row['native_subarray_id'] = ports[device,port]
        strings.append(dict(string_id=row['id'],module_ids=row['module_ids'],inverter_id=device,
                            port_id=port,native_subarray_id=row['native_subarray_id']))
    summary = _asset_summary(((m['id'],m['string_id']) for m in inventory['modules']),strings,
        [inv['id'] for inv in mapping['inverters'] if inv['active']],len(inventory['tables']))
    if any(summary[k]!=report['network_summary'][k] for k in ('string_count','module_count','inverter_count')):
        raise ValueError('Ground inventory disagrees with the network BOM')
    report['asset_summary'] = {**summary,'selected':plan['selected'],'candidate_count':len(plan['candidates']),
                               'reference':plan['reference'],'inventory_sha256':_digest(inventory)}


def bind_routes(spec, report, routes):
    from pvsyst_auto.engineering.routed_network import resolve_routed_network
    networks = report.get('networks',[])
    rows = spec.get('subarrays',[])
    if not networks:
        raise ValueError('routed_network requires an explicit resolved network or placement with named endpoints')
    outcome = resolve_routed_network(routes,rows=rows,networks=networks)
    dc, ac = outcome['dc_wiring'], outcome['ac_cabling']
    model, losses = spec.get('loss_model') or {}, spec.get('losses') or {}
    stages = {c['kind'] for c in routes['cables']}
    if stages & {'dc_string','dc_feeder'} and (model.get('string_routes') or {'dc_wiring','dc_wiring_loss_pct'} & losses.keys()):
        raise ValueError('A DC cable has more than one loss model')
    if 'lv_ac' in stages and model.get('ac_cabling'):
        raise ValueError('LV branch lengths already supplied by routed_network')
    if dc:
        spec.setdefault('losses',{})['dc_wiring'] = dc
    if ac:
        config = spec.setdefault('loss_model',{'reference':routes['reference'],'budget':0})
        config['ac_cabling'] = ac
    report['routed_network'] = outcome
    report['routing_summary'] = {k:outcome[k] for k in ('reference','basis','losses','projection','grid','bom')}
    report['routing_summary']['complete'] = outcome['completeness']['complete']
    report['review_required'] = True
    if not outcome['completeness']['complete'] or outcome['losses']['report_only_w']:
        report['warnings'].append({'field':'routed_network','message':'Only documented native projections affect simulation. Check missing and report-only segments separately.'})

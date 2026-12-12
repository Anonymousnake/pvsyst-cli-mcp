"""Only allow local meter IDs when a bound native export covers that entire circuit."""
from __future__ import annotations

import json
from pathlib import Path

from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.results import fingerprint


def native_coverage(csv_path, evidence, plan):
    networks = (evidence.get('source_report') or {}).get('networks') or []
    if not networks:
        return None
    invs, strings, subarrays, meters = [], [], [], {}
    modules = 0
    for network in networks:
        confirmed = network['search']['recommended']
        mapping = confirmed['mapping']
        modules += confirmed['module_count']
        for inv in mapping['inverters']:
            if not inv['active']:
                continue
            invs.append(inv['id'])
            if inv.get('ac_meter_id'):
                meters.setdefault(inv['ac_meter_id'],[]).append(inv['id'])
        strings.extend(row['id'] for row in mapping['strings'])
        subarrays.extend(row['label'] for row in confirmed['subarrays'])
    if modules != plan['module_count'] or len(invs) != plan['inverter_count']:
        raise ValueError('Meter topology does not cover the native array inventory')
    scopes = []
    for meter, members in meters.items():
        if len(members)==len(invs):
            scopes.append({'kind':'ac_meter','id':meter,'boundary':'inverter_ac'})
    if len(invs) == 1:
        scopes.append({'kind':'inverter','id':invs[0],'boundary':'inverter_ac'})
    if len(subarrays) == 1:
        scopes.append({'kind':'subarray','id':subarrays[0],'boundary':'array_dc'})
    if len(strings)==1 and plan['string_count']==1:
        scopes.append({'kind':'string','id':strings[0],'boundary':'array_dc'})
    return {'file':csv_path.name,'sha256':fingerprint(csv_path),'design_digest':evidence.get('design_digest'),
            'whole_export_scopes': scopes, 'partial_branches':'independent_export_required'}


def verify_meter_manifest(workspace: Path, csv_path: Path, name: str, scope, boundary):
    path = workspace_file(workspace,'Results',name,'.json')
    if path.stat().st_size > 64*1024**2:
        raise ValueError('Oversized simulation manifest')
    try:
        result = json.loads(path.read_text(encoding='utf-8-sig'))
        data = result['native_meter_coverage']
        digest = data['design_digest']
        expected = {**scope.model_dump(), 'boundary':boundary}
        rebuilt = native_coverage(csv_path,result['design_evidence'],result['capacity_plan'])
        if (rebuilt != data or result['metrics']['sha256'] != data['sha256']
                or not digest or digest != result['design_digest'] or result['stage'] != 'completed'
                or result['native_consumption_verified'] is not True or result['dry_run'] is not False
                or result['design_evidence']['saved_readback']['verified'] is not True
                or csv_path.parent.resolve() != path.parent.resolve() or data['file'] != csv_path.name
                or expected not in data['whole_export_scopes']):
            raise ValueError('No complete native export for the specified branch, meter and boundary')
        return {'status':'verified_export_coverage','design_digest':digest,'manifest_sha256':fingerprint(path),**expected}
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError('Meter evidence requires a completed native network manifest') from exc

"""Bridge documented string endpoints, physical networks and native subarrays."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import re

from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.component_limits import _resolve_loose_component
from pvsyst_auto.engineering.network import solve_network
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows.design_facts import _WIRE, _same


def _lock(data, key, value, label):
    if value is None:
        return
    if key in data and not _same(data[key], value):
        raise ValueError(f'{label}.{key} conflicts with the project evidence')
    data[key] = value


def _evidence(zones, inverters, report, spec, planes):
    """Map a group only by exact ID, never by table order or similar capacities."""
    groups = report.get('group_briefs') or [report]
    inventory = {z['id'].casefold():z for z in zones}
    names = {inv['id'].casefold():inv['id'] for inv in inverters}
    if report.get('group_briefs'):
        if set(inventory) != {b['group'].casefold() for b in groups}:
            raise ValueError('Every source group must have one corresponding network zone ID')
        report['questions'] = [q for q in report['questions'] if q['field'] != 'design_sources.group']
    for group in groups:
        name = group.get('group') or group.get('selection', {}).get('group')
        topology = group['topology']
        if not name and len(zones) != 1:
            for key in ('module_count','string_count'):
                if key in topology and all(key in z for z in zones) and sum(z[key] for z in zones) != topology[key]:
                    raise ValueError(f'Zone totals contradict source {key}')
            if topology.get('mppt_allocation') or topology.get('modules_per_string'):
                raise ValueError('Scope string connections and lengths to named zones')
            continue
        zone = inventory.get(name.casefold()) if name else zones[0]
        if zone is None:
            raise ValueError(f'No electrical zone for design group {name}')
        for key in ('module_count','string_count'):
            _lock(zone,key,topology.get(key),zone['id'])
        if 'modules_per_string' in topology:
            length = topology['modules_per_string']
            if length not in zone.get('allowed_string_lengths',[length]):
                raise ValueError(f"Incompatible series length in {zone['id']}")
            zone['allowed_string_lengths'] = [length]
        scoped = group.get('project_input', {})
        for key in ('module','inverter','year','weather'):
            if scoped.get(key):
                if isinstance(scoped[key],dict):
                    for field, value in scoped[key].items():
                        _lock(spec.setdefault(key,{}),field,value,key)
                else:
                    _lock(spec,key,scoped[key],zone['id'])
        if planes:
            idx = zone.get('orientation_id',1)
            if idx > len(planes):
                raise ValueError(f'Unknown fixed orientation {idx}')
            for key in ('tilt','azimuth'):
                _lock(planes[idx-1],key,scoped.get(key),zone['id'])
        elif group.get('group'):
            for key in ('tilt','azimuth'):
                origin = ((spec.get('ground_layout') or {}).get('sub_orientations') or [spec])
                idx = zone.get('orientation_id',1)
                if idx > len(origin):
                    raise ValueError(f'Unknown orientation {idx}')
                _lock(origin[idx-1],key,scoped.get(key),zone['id'])
        strings = zone.setdefault('strings',[])
        indexed = {item['id'].casefold():item for item in strings}
        for fact in group['facts']:
            if fact['field'] != 'string_connection' or not fact['value']:
                continue
            sid, inv, mppt = _WIRE.fullmatch(fact['value']).groups()
            if not mppt.isascii() or not mppt.isdecimal() or inv.casefold() not in names:
                raise ValueError(f'Unknown inverter or non-numeric port for string {sid}')
            if sid.casefold() not in indexed:
                item = indexed[sid.casefold()] = {'id':sid}
                strings.append(item)
            item = indexed[sid.casefold()]
            _lock(item,'inverter_id',names[inv.casefold()],sid)
            _lock(item,'mppt',int(mppt),sid)


def _equipment(store, kind, name):
    path, library, text = _resolve_loose_component(store.components, kind, name)
    return {'name':path.name,'library':library,'sha256':fingerprint(path),'path':str(path),
            'electrical':electrical_inventory(kind,text)}


def _active_input_equivalent(store, ond, selection):
    if not selection['basis'].strip():
        raise ValueError('Provide the engineering basis for a reduced input count')
    def fields(name):
        path, _, text = _resolve_loose_component(store.components,'OND',name)
        lines = text.splitlines()
        pairs = [line.split('=',1) for line in lines if re.match(r'^\s*NbMPPT\s*=',line)]
        if len(pairs)!=1:
            raise ValueError('Require a single NbMPPT field in each OND')
        other = [line.rstrip() for line in lines if line.strip() and not re.match(r'^\s*NbMPPT\s*=',line)]
        return fingerprint(path),int(pairs[0][1]),other
    old_hash, physical, old = fields(ond)
    new_hash, used, new = fields(selection['ond_name'])
    if not 1 <= used < physical or old != new:
        raise ValueError('Only NbMPPT may differ in an active-input equivalent. Preserve the full converter, ratings and curves')
    return {**selection, 'physical_ond':ond,'physical_sha256':old_hash,'physical_mppt':physical,
            'equivalent_sha256':new_hash,'connected_mppt':used,'status':'engineering_assumption'}


def _meter_scope(mapping):
    active = {inv['id'] for inv in mapping['inverters'] if inv['active']}
    for meter in mapping['ac_meters']:
        full = set(meter['inverter_ids']) == active
        meter.update(whole_inverter_output=full, column='EOutInv' if full else None,
                     comparison='project_inverter_output' if full else 'needs_independent_export')
    mapping['local_outputs'] = 'Topology identifies coverage only. Never scale project totals to a string, MPPT or partial inverter set.'


def _verify_declared(report, plan):
    mapping = plan['mapping']
    ports = [p for inv in mapping['inverters'] for p in inv['ports']]
    for key in ('string_count','module_count','inverter_count','used_mppt_count','strings_per_mppt'):
        if key in report['topology']:
            expected = report['topology'][key]
            if key == 'strings_per_mppt':
                if any(p['string_count'] != expected for p in ports):
                    raise ValueError('MPPT loading differs from the declared uniform allocation')
            elif (len(ports) if key == 'used_mppt_count' else plan[key]) != expected:
                raise ValueError(f'Network conflicts with documented {key}')
    for group in report.get('group_briefs',[]):
        key = group['group'].casefold()
        used = [s for s in mapping['strings'] + mapping['inferred_string_groups'] if s['zone_id'].casefold()==key]
        counts = defaultdict(int)
        for link in used:
            counts[link['inverter_id'],link['mppt']] += link['string_count']
        topology = group['topology']
        if 'used_mppt_count' in topology and len(counts) != topology['used_mppt_count']:
            raise ValueError(f'Group {key} uses a different number of inputs')
        if 'inverter_count' in topology and len({id for id, _ in counts}) != topology['inverter_count']:
            raise ValueError(f'Group {key} uses a different number of inverters')
        if 'strings_per_mppt' in topology and any(n != topology['strings_per_mppt'] for n in counts.values()):
            raise ValueError(f'Group {key} contradicts the stated MPPT allocation')


def resolve_network(store, spec, report, request):
    primary = deepcopy(request)
    if spec.get('scope') not in ('fixed_unshaded_grid','ground_sheds','ground_tracker'):
        raise ValueError('Choose a supported grid-connected array for network sizing')
    if len((spec.get('ground_layout') or {}).get('sub_orientations') or [])>8:
        raise ValueError('One physical network cannot be split across independent variants')
    planes = primary.pop('fixed_planes', None) or spec.get('fixed_planes')
    fixed = spec.get('scope','fixed_unshaded_grid') == 'fixed_unshaded_grid'
    if not planes and fixed and report.get('group_briefs'):
        by_id = {g['group'].casefold():g['project_input'] for g in report['group_briefs']}
        angles = {}
        for z in primary['zones']:
            origin = by_id.get(z['id'].casefold(), {})
            if all(k in origin for k in ('tilt','azimuth')):
                pair = (origin['tilt'],origin['azimuth'])
                angles.setdefault(pair,len(angles)+1)
                if 'orientation_id' in z and z['orientation_id'] != angles[pair]:
                    raise ValueError('Declared orientation IDs conflict with the ordered source planes')
                z['orientation_id'] = angles[pair]
        if angles:
            if len(angles)>8 or any(not all(k in by_id.get(z['id'].casefold(),{}) for k in ('tilt','azimuth')) for z in primary['zones']):
                raise ValueError('Supply a complete set of at most eight fixed planes')
            planes = [dict(tilt=t,azimuth=a) for t,a in angles]
    if planes:
        if not fixed or (spec.get('fixed_planes') and spec['fixed_planes'] != planes):
            raise ValueError('Fixed planes require one consistent fixed-plane design')
        spec['fixed_planes'] = planes
        for key in ('tilt','azimuth'):
            _lock(spec,key,planes[0][key],'fixed_planes.0')
    extra = primary.pop('additional_circuits', [])
    target = primary.pop('primary_dc_kw',None)
    limit = primary.pop('search_limit',250000)
    if extra and (not fixed or report.get('group_briefs') or report['topology']):
        raise ValueError('Additional independent equipment circuits require explicitly scoped fixed-plane inventories')
    if not extra and target is not None:
        _lock(spec,'target_dc_kw',target,'network')
    requested = spec.get('target_dc_kw')
    purpose = spec.get('purpose', 'as_built' if report['facts'] or report.get('group_briefs') else 'new_design')
    if report.get('group_briefs') or report['facts']:
        _evidence(primary['zones'],primary['inverters'],report,spec,planes)
    auto = dict(spec.get('auto_sizing') or {})
    if auto.get('allow_asymmetric_mppt') or auto.get('slot_policy'):
        raise ValueError('Use network limits and available_slots instead of a separate sizing policy')
    if purpose == 'new_design':
        auto.setdefault('min_dc_ac_ratio',0.85)
        auto.setdefault('max_dc_ac_ratio',1.25)
    count = len(planes or (spec.get('ground_layout') or {}).get('sub_orientations') or [1])
    if (spec.get('ground_layout') or {}).get('pvc_name'):
        count = 8
    primary.update(pan_name=spec['module'].get('file_name'),ond_name=spec['inverter'].get('file_name'),
                   target_dc_kw=target if extra else requested)
    circuits = report['networks'] = []
    hashes = report['network_hashes'] = {}
    summary = report['network_summary'] = {'circuits':[], 'requested_target_dc_kw':requested}
    seen = defaultdict(set)
    rows, offset = [], 0
    report['review_required'] = True
    for index, config in enumerate([primary, *extra], 1):
        pan, ond, goal = (config.pop(k,None) for k in ('pan_name','ond_name','target_dc_kw'))
        if not pan or not ond:
            raise ValueError('Select exact PAN and OND file names or enable exact document matching')
        choice = config.pop('active_input_equivalent',None)
        if choice and not fixed:
            raise ValueError('An active-input equivalent requires a fixed-plane circuit')
        equivalent = _active_input_equivalent(store,ond,choice) if choice else None
        extra_options = {}
        if equivalent:
            hashes[f'{index}/active_ond'] = equivalent['equivalent_sha256']
            extra_options['active_inputs'] = equivalent['connected_mppt']
            report['warnings'].append({'field':'network', 'message':'Using an explicitly declared equivalent OND for unused MPPTs. Verify power sharing and per-input limits'})
        for kind, name in [('PAN',pan),('OND',ond)]:
            hashes[f'{index}/{kind}'] = _equipment(store,kind,name)['sha256']
        for kind in ('zones','inverters','combiners','strings'):
            items = config.get(kind,[]) if kind!='strings' else [i for z in config['zones'] for i in z.get('strings',[])]
            for item in items:
                key = item['id'].casefold()
                if key in seen[kind]:
                    raise ValueError(f'Duplicate {kind} identifier across circuits: {key}')
                seen[kind].add(key)
        search = solve_network(store,pan_name=pan,ond_name=ond,network=config,target_dc_kw=goal,purpose=purpose,
            scope=spec.get('scope','fixed_unshaded_grid'),orientation_count=count,declared_mppt_envelope=fixed,
            search_limit=limit,**extra_options,**auto)
        circuits.append({'pan':pan,'ond':ond,'search':search,'equivalent':equivalent})
        report['issues'].extend(search['issues'])
        report['questions'].extend({'field':'network','message':q} for q in search['questions'])
        report['warnings'].extend({'field':'network','message':msg} for msg in search.get('warnings',[]))
        selected = search['recommended']
        compact = {'id':index,'status':search['status'],'search':search['search'],'pan':pan,'ond':ond}
        if equivalent:
            compact['active_input_equivalent'] = equivalent
        if not selected:
            compact['alternatives'] = [{k:c[k] for k in ('module_count','string_count','installed_dc_kw','inverter_count','subarrays')} for c in search['alternatives']]
            compact['questions'] = search['questions']
        summary['circuits'].append(compact)
        if not selected:
            if not search['issues']:
                raise ValueError(search['questions'][0] if search['questions'] else 'No confirmed network solution')
            return
        _meter_scope(selected['mapping'])
        if not extra:
            _verify_declared(report,selected)
            for group in report.get('group_briefs',[]):
                resolved = {f['field']: f['value'] for f in group['facts'] if group['resolved'].get(f['field'])==f['id']}
                for key,expected in [('module.pnom_wp',search['equipment']['module_kw']*1000),
                                    ('inverter.nominal_ac_kw',search['equipment']['ac_kw']),('inverter.mppt_count',search['equipment']['ports'])]:
                    if key in resolved and abs(resolved[key]-expected)>1e-6:
                        raise ValueError(f'Group {group["group"]} contradicts the selected equipment rating {key}')
                if 'target_dc_kw' in resolved:
                    row = next(z for z in selected['mapping']['zones'] if _same(z['id'],group['group']))
                    if abs(row['module_count']*search['equipment']['module_kw']-resolved['target_dc_kw'])>.00050001:
                        raise ValueError(f'Source capacity differs from the network in group {group["group"]}')
        compact.update({k:selected[k] for k in ('module_count','string_count','inverter_count','installed_dc_kw','installed_ac_kw')})
        compact['meter_coverage'] = selected['mapping']['ac_meters']
        compact['projection'] = selected['subarrays']
        for inv in selected['mapping']['inverters']:
            for port in inv['ports']:
                port['native_subarray_id'] += len(rows)
        for row in selected['subarrays']:
            if row['power_sharing_inverter_id'] >= 0:
                row['power_sharing_inverter_id'] += offset
            row['label'] = f'Network subarray {len(rows)+1}'
            rows.append(row)
        offset = max(row['power_sharing_inverter_id'] for row in rows)+1
    if not 1 <= len(rows) <= 32:
        raise ValueError('Network needs more than 32 native subarrays')
    for key in ('module_count','string_count','inverter_count','installed_dc_kw','installed_ac_kw'):
        total = sum(c[key] for c in summary['circuits'])
        summary[key] = round(total,3) if key.startswith('installed') else total
    if extra:
        active = {i['id'] for c in circuits for i in c['search']['recommended']['mapping']['inverters'] if i['active']}
        for circuit in summary['circuits']:
            for meter in circuit['meter_coverage']:
                members = {i for c in summary['circuits'] for m in c['meter_coverage'] if m['id'] == meter['id'] for i in m['inverter_ids']}
                full = members == active
                meter.update(whole_inverter_output=full, column='EOutInv' if full else None,
                             comparison='project_inverter_output' if full else 'needs_independent_export')
        if requested and abs(summary['installed_dc_kw']-requested) > (0.00050001 if purpose=='as_built' else requested*auto.get('capacity_tolerance_pct',8)/100):
            raise ValueError('Combined equipment circuits disagree with total requested DC capacity')
    spec.update(target_dc_kw=summary['installed_dc_kw'], purpose=purpose, subarrays=rows, sizing_mode='strict')
    report['applied']['subarrays'] = rows
    spec['auto_sizing'] = {k:v for k,v in auto.items() if k not in ('min_dc_ac_ratio','max_dc_ac_ratio','capacity_tolerance_pct','allow_asymmetric_mppt','slot_policy')}


def fixed_network_capacity(store, spec, components, target, report):
    """Check each independent equipment circuit, then preserve native IDs across the project."""
    from pvsyst_auto.workflows._fixed_design import fixed_capacity
    plans, assets, offset = [], {}, 0
    for index, circuit in enumerate(report['networks'],1):
        search = circuit['search']
        recommendation = search['recommended']
        devices = components if index == 1 else {kind:_equipment(store,kind,circuit[kind.lower()]) for kind in ('PAN','OND')}
        for kind in ('PAN','OND'):
            digest = report['network_hashes'][f'{index}/{kind}']
            if devices[kind].get('sha256') != digest:
                raise ValueError(f'{kind} changed during network resolution')
            if index > 1:
                assets[f'circuit{index}_{kind}'] = {k:devices[kind][k] for k in ('name','sha256','library')}
        if equivalent := circuit.get('equivalent'):
            devices = dict(devices, OND=_equipment(store,'OND',equivalent['ond_name']))
            if devices['OND']['sha256'] != equivalent['equivalent_sha256']:
                raise ValueError('Active-input equivalent changed before synthesis')
            assets[f'equivalent{index}_OND'] = {k:devices['OND'][k] for k in ('name','sha256','library')}
        count = len(recommendation['subarrays'])
        rows = spec['subarrays'][offset:offset+count]
        if rows != recommendation['subarrays']:
            raise ValueError('Network projection changed after sizing')
        plan = fixed_capacity(store,{**spec,'subarrays':rows},devices,recommendation['installed_dc_kw'],
            {'wiring_search':search, 'wiring_constraints':search})
        for key in ('module_count','string_count','inverter_count','installed_dc_kw','installed_ac_kw'):
            if recommendation[key] != plan[key]:
                raise ValueError(f'Circuit {index}: native projection changed {key}')
        for row in plan['subarray_allocations']:
            row.update(subarray_id=row['subarray_id']+offset,pan_name=circuit['pan'],ond_name=devices['OND']['name'])
        for inv in plan['physical_inverters']:
            inv['subarray_indices'] = [idx+offset for idx in inv['subarray_indices']]
            for group in inv['port_groups']:
                group['subarray_id'] += offset
        offset += count
        plans.append(plan)
    result = dict(plans[0])
    for key in ('subarray_allocations','physical_inverters','warnings'):
        result[key] = [row for plan in plans for row in plan[key]]
    result['network_assets'] = assets
    result['network_checks'] = [plan['electrical_checks'] for plan in plans]
    for key in ('module_count','string_count','inverter_count','installed_dc_kw','installed_ac_kw'):
        result[key] = report['network_summary'][key]
    result['dc_ac_ratio'] = round(result['installed_dc_kw']/result['installed_ac_kw'], 5)
    if len(plans)>1:
        result['electrical_checks'] = {'circuits': result['network_checks']}
        result['mppt_per_inverter'] = None
    if abs(result['installed_dc_kw'] - target) > .00050001:
        raise ValueError('Native plan disagrees with the declared network capacity')
    return result


def verify_network_assets(store, plan):
    assets = {}
    for label, asset in plan.get('network_assets',{}).items():
        kind = label.split('_')[-1]
        path = store.components._path(kind,asset['name'],asset['library'])
        if fingerprint(path) != asset['sha256']:
            raise ValueError(f'{label} changed before project synthesis')
        assets[label] = {**asset,'path':str(path)}
    return assets

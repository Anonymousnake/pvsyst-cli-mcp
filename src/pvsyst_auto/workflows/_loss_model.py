"""Engineering decisions from mounting, routed conductors and supplied loss evidence."""
from __future__ import annotations

from collections import defaultdict
import math

from pvsyst_auto.engineering.electrical_bom import _rho_at_temp
from pvsyst_auto.energy.dc import iam_model_state, replace_iam_model
from pvsyst_auto.pvobject import objects
from pvsyst_auto.workflows._wind_native import thermal_pair


# Constant heat transfer coefficient with zero wind term, PVsyst thermal model guidance.
_MOUNT = {'open_rack':29.0, 'semi_integrated':20.0, 'insulated_back':15.0}
_FIELDS = {'u_factor':'UFactor','soiling_pct':'soiling','mismatch_pct':'PMismMPP',
           'module_quality_pct':'ModuleQualityLoss', 'lid_pct':'LIDLoss'}


def _wire_estimate(routes, rows):
    if not rows:
        raise ValueError('String routes require explicit or network-resolved subarrays')
    counts, weighted = defaultdict(int), defaultdict(float)
    ledger = []
    for route in routes:
        idx, count = route['subarray_id'],route['string_count']
        if idx>len(rows):
            raise ValueError(f'Unknown routed subarray {idx}')
        if 'one_way_enu_m' in route:
            points = route['one_way_enu_m']
            length = 2 * math.fsum(math.dist(a,b) for a,b in zip(points,points[1:]))
        elif 'one_way_m' in route:
            length = 2 * route['one_way_m']
        else:
            length = route['loop_m']
        if not 0 < length <= 200000:
            raise ValueError('Require a positive loop length no greater than 200 km')
        rho = _rho_at_temp(route['metal'],route['conductor_c'])
        ohms = rho * length / route['section_mm2']
        counts[idx] += count
        weighted[idx] += count * ohms
        ledger.append({'subarray_id':idx,'strings':count,'loop_m':length,'rho_ohm_mm2_m':rho,
                       'per_string_mohm':ohms*1000,'reference':route['reference']})
    result = []
    for idx,row in enumerate(rows,1):
        n = row['n_string_ch']
        if counts[idx] != n:
            raise ValueError(f'Routed strings for subarray {idx} do not cover the installed strings exactly')
        # Equal branch currents: sum(I_s^2 R_s) = (N I_s)^2 R_equivalent.
        r = round(weighted[idx]*1000 / n**2,3)
        if r <= 0:
            raise ValueError('Equivalent resistance rounds to zero at native resolution')
        result.append({'label':str(idx),'equivalent_mohm':r})
    return {'mode':'resistance','by_subarray':result},ledger


def _alternatives(spec, config):
    suggestions = list(config.get('alternatives',[]))
    if config.get('mounting') and 'u_factor' not in config and not any(t['parameter']=='u_factor' for t in suggestions):
        mounting = config['mounting']
        for alternative in (('open_rack','insulated_back') if mounting=='semi_integrated' else ('semi_integrated',)):
            suggestions.append({'parameter':'u_factor','value':_MOUNT[alternative],
                'basis':f'Ventilation scenario {alternative} from the PVsyst constant U-value guidance. Confirm mounting on site.'})
    if not suggestions:
        return []
    if 'sensitivity' in spec:
        if config['budget'] or 'alternatives' in config:
            raise ValueError('Choose loss_model alternatives or an explicit sensitivity request')
    elif config['budget']:
        spec['sensitivity'] = {'trials':suggestions,'budget':config['budget']}
    return suggestions


def resolve_losses(spec, config):
    """Apply supported choices to native inputs once, before preflight and all controlled trials."""
    if spec.get('zones') or spec.get('scope')=='stand_alone' or spec.get('variant_policy')=='independent':
        raise ValueError('Resolve one grid project at a time for a loss model')
    evidence = {'basis':config['reference'],'parameters':{},'assumptions':[], 'missing_evidence':[]}
    direct = spec.get('losses') or {}
    has_wind = 'wind_factor' in config or 'wind_factor' in direct
    if has_wind:
        if 'wind_factor' in direct:
            thermal_pair(direct.get('UFactor'), direct['wind_factor'])
        if 'wind_factor' in config:
            thermal_pair(config.get('u_factor'), config['wind_factor'])
        if 'wind_factor' in direct and 'wind_factor' in config and direct['wind_factor'] != config['wind_factor']:
            raise ValueError('Conflicting explicit loss for wind_factor')
    if config.get('mounting') and 'u_factor' not in config and 'UFactor' in (spec.get('losses') or {}):
        config = {**config,'u_factor':spec['losses']['UFactor']}
    if config.get('mounting') and 'u_factor' not in config:
        config = {**config, 'estimated_u_factor':_MOUNT[config['mounting']]}
        evidence['assumptions'].append('UFactor estimated from mounting and ventilation. Wind term not explicit; site fit unverified')
    losses = spec.setdefault('losses',{})
    if has_wind:
        losses['wind_factor'] = config.get('wind_factor', direct.get('wind_factor'))
        evidence['assumptions'].append('Native heat coefficients only; a prescribed owner temperature law is unverified.')
        evidence['parameters']['wind_factor'] = {'value': losses['wind_factor'], 'basis': 'declared',
                                                'unit': 'W/m2K per m/s', 'native_field': 'UVFactor'}
    for key,field in _FIELDS.items():
        value = config.get(key,config.get('estimated_u_factor') if key=='u_factor' else None)
        if value is None:
            if field not in losses:
                evidence['missing_evidence'].append(field)
            continue
        if field in losses and losses[field] != value:
            raise ValueError(f'Conflicting explicit loss for {field}')
        digits = 3 if key == 'u_factor' and has_wind else 1 if key in ('u_factor','soiling_pct') else 2
        if any(round(v,digits)!=v for v in (value if isinstance(value,list) else [value])):
            raise ValueError(f'{field} supports {digits} decimal places')
        losses[field] = value
        evidence['parameters'][field] = {'value':value,'basis': 'mounting_estimate' if key not in config else 'declared'}
    if 'ground_albedo' in config:
        bf = spec.get('bifacial') or {}
        if not bf.get('enabled') or bf.get('ground_albedo',config['ground_albedo'])!=config['ground_albedo']:
            raise ValueError('A ground albedo needs an enabled bifacial model and consistent rear reflection settings')
        bf['ground_albedo'] = config['ground_albedo']
        evidence['parameters']['ground_albedo'] = {'value':bf['ground_albedo'],'basis':'declared'}
    if config.get('string_routes'):
        if 'dc_wiring' in losses or 'dc_wiring_loss_pct' in losses:
            raise ValueError('Choose measured string routes or explicit DC wiring, not both')
        losses['dc_wiring'],evidence['routes'] = _wire_estimate(config['string_routes'],spec.get('subarrays'))
        evidence['parameters']['dc_wiring'] = losses['dc_wiring']
        evidence['assumptions'].append('Equal current in each string. One-way paths use an equal return length. Shared feeders are excluded')
    elif not any(k in losses for k in ('dc_wiring','dc_wiring_loss_pct')):
        evidence['missing_evidence'].append('dc_wiring')
    for field in ('ac_cabling','iam'):
        if field in config:
            if spec.get('scope','fixed_unshaded_grid')=='fixed_unshaded_grid' and not spec.get('subarrays'):
                raise ValueError(f'{field} requires resolved wiring on a new fixed project or a ground design')
            evidence['parameters'][field] = config[field]
        else:
            evidence['missing_evidence'].append(field)
    if config.get('ac_cabling'):
        evidence['assumptions'].append('All inverters use the same one-way AC cable length, metal and section')
    evidence['proposed_trials'] = _alternatives(spec,config)
    evidence['budget'] = config['budget']
    if not losses:
        spec.pop('losses')
    return evidence


def _iam_slices(lines):
    return [(b.line-1,b.end_line) for b in objects(''.join(lines)) if b.object_type=='pvSubArray']


def apply_loss_settings(text, config):
    body = text.lstrip('\ufeff').splitlines(keepends=True)
    if 'ac_cabling' in config:
        from pvsyst_auto.workflows.repower_ops import apply_ac_cabling_multi
        body = apply_ac_cabling_multi(body,config['ac_cabling'])
    if config.get('iam'):
        requested = {'mode':config['iam']}
        if 'ashrae_b0' in config:
            requested['ashrae_b0'] = config['ashrae_b0']
        for start,end in reversed(_iam_slices(body)):
            part = body[start:end]
            replace_iam_model(part,(0,len(part)-1),requested)
            body[start:end] = part
    return ('\ufeff' if text.startswith('\ufeff') else '')+''.join(body)


def verify_loss_settings(text, config):
    from pvsyst_auto.energy.cable_sections import section_index
    if 'wind_factor' in config:
        from pvsyst_auto.workflows._wind_native import read_native_thermal
        if read_native_thermal(text) != thermal_pair(config.get('u_factor'), config['wind_factor']):
            raise ValueError('Saved UFactor/UVFactor differ from the selected thermal model')
    lines = text.lstrip('\ufeff').splitlines(keepends=True)
    records = []
    if ac := config.get('ac_cabling'):
        main = next((b for b in objects(''.join(lines)) if b.object_type == 'pvMainArray'), None)
        if main is None or main.one('ACWireMetal')[1] != ac['metal']:
            raise ValueError('Saved AC conductor differs from the supplied material')
    for start,end in _iam_slices(lines):
        part = lines[start:end]
        record = {}
        if 'iam' in config:
            actual = iam_model_state(part,(0,len(part)-1))
            if actual['effective'] != config['iam'] or (config['iam']=='ashrae' and actual['stored_ashrae_b0']!=config['ashrae_b0']):
                raise ValueError('Saved IAM model differs from the selected optical evidence')
            record['iam'] = actual
        if ac := config.get('ac_cabling'):
            block = objects(''.join(part))[0]
            if (block.one('ACWireNoSect')[1]!=section_index(ac['section']) or
                    abs(float(block.one('ACWireLength')[1])-ac['length_m'])>0.00001):
                raise ValueError('Saved AC geometry differs from the supplied run')
            record['ac_metal'] = ac['metal']
            record['ac_section_id'] = block.one('ACWireNoSect')[1]
            record['ac_length_m'] = float(block.one('ACWireLength')[1])
        if record:
            records.append(record)
    if (config.get('iam') or config.get('ac_cabling')) and not records:
        raise ValueError('No native subarray for optical and cable readback')
    return records

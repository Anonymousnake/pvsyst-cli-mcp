"""Resolve loose equipment, preserving source claims separately from measured performance."""
from __future__ import annotations

import hashlib
import math
import re

from pvsyst_auto.components.electrical import electrical_inventory
from pvsyst_auto.components.source_evidence import inspected_source_evidence
from pvsyst_auto.components.single_diode import infer_cell_technology
from pvsyst_auto.project.paths import is_reparse_point, safe_filename
from pvsyst_auto.pvobject import objects

_PRIORITY = ('manufacturer','builtin','public_manufacturer','datasheet','unverified','series_proxy','generic')


def _label(x):
    return ' '.join(str(x or '').casefold().split())


def _read(components, kind, path, library, citation):
    if is_reparse_point(path):
        raise ValueError('A component cannot be a link')
    data = components._read(path)
    info = components._inspect(kind, data)
    components._require_valid(info, complete=True)
    text = data.decode('utf-8-sig')
    origin = inspected_source_evidence(components, path.name, library, info['sha256'])
    reconstructed = origin.get('artifact_origin') in ('synthesis','template_reconstruction')
    source = 'builtin' if library == 'builtin' else 'datasheet' if reconstructed else 'unverified'
    proxy = origin.get('classification') == 'series_proxy' or bool(re.search(
        r'(?i)(?:^|[^a-z0-9])(?:proxy|substitute|surrogate)(?:$|[^a-z0-9])', f"{path.name} {info.get('model','')}"))
    if proxy:
        source = 'series_proxy'
    if citation:
        if proxy and citation['origin'] not in ('series_proxy','generic'):
            raise ValueError('A labelled proxy cannot be promoted to an exact device')
        if info['sha256'] != citation['sha256']:
            raise ValueError(f'{path.name} no longer matches its source digest')
        source = citation['origin']
        if reconstructed and source in ('manufacturer','public_manufacturer'):
            raise ValueError('An existing reconstruction cannot be promoted to an original equipment file')
    native = electrical_inventory(kind, text)
    fields = {k:v['value'] for k,v in native['fields'].items() if v['status']=='declared'}
    specs = components._extract_specs(kind, text)
    def num(name):
        values = info['fields'].get(name, [])
        if len(values)==1 and math.isfinite(float(values[0])):
            return float(values[0])
    if kind == 'PAN':
        specs.update(width_m=num('LargApp') or num('Width'), height_m=num('LongApp') or num('Height'))
    for key, check in [('power_w','pnom_w'), ('width_m','width_m'), ('height_m','height_m'), ('efficiency_pct','effic_max_pct')]:
        if citation and key in citation and (specs.get(check) is None or not math.isclose(citation[key],specs[check],abs_tol=1e-6)):
            raise ValueError(f'{path.name} conflicts with the declared {key}')
    if not info.get('model') or not info.get('manufacturer'):
        raise ValueError('Equipment identity is missing')
    entry = {k:info[k] for k in ('manufacturer','model','sha256')}
    entry.update(name=path.name, library=library, origin=source, source_claim=citation, specs=specs,
                 reconstructed=reconstructed, manufacturer_authenticated=False,
                 native_file_version=(info['fields'].get('Version') or [None])[0])
    return entry, data, fields


def select_pair(components, spec, options):
    """A caller lock cannot be silently substituted, even by a better-ranked source."""
    claims = {}
    for item in options.get('candidates', []):
        kind = item['filename'].split('.')[-1].upper()
        if kind not in ('PAN','OND'):
            raise ValueError('Only workspace PAN and OND candidate files are supported')
        key = safe_filename(item['filename'], '.'+kind, 180).casefold()
        if key in claims:
            raise ValueError('Duplicate equipment citation')
        target = components._path(kind, item['filename'])
        if not target.is_file() or hashlib.sha256(components._read(target)).hexdigest() != item['sha256']:
            raise ValueError('A cited workspace device is missing or differs from its source digest')
        claims[key] = item
    result, data, fields = {}, {}, {}
    for role, kind in (('module','PAN'), ('inverter','OND')):
        q = spec.get(role) or {}
        explicit = q.get('file_name')
        maker, model = _label(q.get('manufacturer')), _label(q.get('model'))
        if not explicit and not (maker and model):
            raise ValueError(f'Supply an exact {role} file, or manufacturer and model')
        if explicit:
            safe_filename(explicit, '.'+kind, 180)
        pool, skipped = [], 0
        for lib in ('workspace','builtin'):
            if lib == 'builtin' and not components.builtin:
                continue
            folder = components._folder(kind,lib)
            files = [components._path(kind,explicit,lib)] if explicit else folder.glob('*.'+kind)
            for n, path in enumerate(files, 1):
                if n > 5000:
                    raise ValueError('Provide a filename to narrow the device library')
                if not path.is_file():
                    continue
                claim = claims.get(path.name.casefold()) if lib=='workspace' else None
                try:
                    entry, raw, values = _read(components, kind, path, lib, claim)
                except (ValueError, OSError, UnicodeError):
                    if explicit or claim:
                        raise
                    skipped += 1
                    continue
                is_proxy = entry['origin'] in ('series_proxy','generic')
                exact = (not maker or maker == _label(entry['manufacturer'])) and (not model or model == _label(entry['model']))
                if is_proxy and (not options.get('allow_proxy') or spec.get('purpose')=='as_built'):
                    continue
                if not exact and (not is_proxy or not claim):
                    continue
                if lib=='builtin' and components._path(kind,path.name).exists():
                    # Native selection is workspace-first. Never attest a shadowed library file.
                    skipped += 1
                    continue
                pool.append((_PRIORITY.index(entry['origin']),entry,raw,values))
            if explicit and pool:
                break
        pool.sort(key=lambda t:(t[0], t[1]['name']))
        if not pool:
            raise ValueError(f'No eligible {kind} device. Check identity, source and file format')
        if len({e[1]['sha256'] for e in pool if e[0]==pool[0][0]})>1:
            raise ValueError(f'Ambiguous {kind} revision. Lock an exact filename')
        _,chosen,content,values = pool[0]
        result[kind] = {**chosen, 'skipped':skipped, 'eligible_count':len(pool)}
        data[kind], fields[kind] = content, values
    return result,data,fields


def _number(root, key, *aliases):
    values = [v for k in (key,*aliases) for _,v in root.fields.get(k,())]
    if len(values)!=1 or not math.isfinite(float(values[0])):
        raise ValueError(f'Need one finite {key} in the device file')
    return float(values[0])


def module_check(data, fields, name, tolerance):
    """A silicon matrix remains an independent reference only. Thin films need native evidence."""
    from pvsyst_auto.components._single_diode_matrix import evaluate_single_diode_matrix
    root = next(o for o in objects(data.decode('utf-8-sig')) if not o.path)
    p, v, i, voc, isc = (fields[key] for key in ('PNom','Vmp','Imp','Voc','ISC'))
    if not (0 < v < voc and 0 < i < isc and p > 0):
        raise ValueError('Invalid reference I-V ordering')
    if fields.get('GRef',1000)!=1000 or fields.get('TRef',25)!=25:
        raise ValueError('Non-STC ratings require conversion to a documented STC reference')
    technology = fields.get('Technol','unknown')
    specs = {}
    for key in ('NCelS','NCelP','NDiode','BifacialityFactor','muPmpReq','muVocSpec','MuISC','Gamma','RSerie','RShunt','Rp_0','Rp_Exp','muGamma'):
        aliases = ('muISC',) if key=='MuISC' else ()
        if any(k in root.fields for k in (key,*aliases)):
            specs[key] = _number(root,key,*aliases)
    for k in ('NCelS','NCelP','NDiode'):
        if k in specs and (specs[k] < 1 or not specs[k].is_integer()):
            raise ValueError(f'{k} should be a positive integer')
    cell,basis = infer_cell_technology(model=name,technol=technology,mu_pmp_pct_per_c=specs.get('muPmpReq'),
                                      bifaciality_factor=specs.get('BifacialityFactor'))
    silicon = technology in ('mtSiMono','mtSiPoly')
    film = technology in ('mtCdTe','mtCIS','mtSiAmor','mtSiThin')
    if not silicon and cell not in ('cdte','cis'):
        cell,basis = technology,'native technology'
    result = dict(technology=technology, technology_hint=cell, hint_source=basis, parameters=specs,
                  submodule_layout=(root.fields.get('SubModuleLayout') or [(0,None)])[0][1],
                  face='front_only', stc_declared_w=p, iv_product_w=round(i*v,6),
                  iv_product_delta_pct=round(100*(i*v/p-1),6), native_only=not silicon,
                  model_scope='single_diode_reference' if silicon else 'native_thin_film' if film else 'unverified_technology',
                  issues=[], limitations=[])
    if abs(100*(i*v/p-1)) > tolerance:
        result['issues'].append('stc_product_mismatch')
    if not silicon:
        result['limitations'].append('Technology-specific recombination and low-light behavior require a native model. Do not substitute a silicon fit.')
    elif all(x in specs for x in ('NCelS','Gamma','RSerie','RShunt','MuISC','muGamma')):
        if min(specs['Gamma'],specs['RShunt'])<=0 or specs['RSerie']<0:
            raise ValueError('Invalid single-diode parameters')
        matrix = evaluate_single_diode_matrix(isc_ref=isc,voc_ref=voc,rs=specs['RSerie'],rsh=specs['RShunt'],
            gamma=specs['Gamma'],mu_isc_a_per_c=specs['MuISC']/1000,mu_gamma=specs['muGamma'],ncels=int(specs['NCelS']),
            rp_0=specs.get('Rp_0'),rp_exp=specs.get('Rp_Exp',5.5),conditions=[(1000,25),(200,25),(500,25),(1000,0),(1000,50),(1000,70)])
        pts=matrix['points']
        if len(pts)!=6 or any(not math.isfinite(y) for row in pts for y in row.values()):
            raise ValueError('Nonfinite or incomplete single-diode response')
        result.update(matrix=matrix, stc_fit_delta_pct=round(100*(pts[0]['pmp_w']/p-1),6))
        if abs(result['stc_fit_delta_pct'])>tolerance:
            result['issues'].append('stc_fit_mismatch')
        if not (0 < pts[1]['pmp_w'] < pts[2]['pmp_w'] < pts[0]['pmp_w'] and pts[3]['pmp_w']>pts[0]['pmp_w']>pts[4]['pmp_w']>pts[5]['pmp_w']):
            result['issues'].append('nonphysical_temperature_or_irradiance_response')
    else:
        result['limitations'].append('Insufficient serialized parameters for an independent temperature matrix')
    return result


def diagnostic_wiring(pan,ond,options):
    """Size a single converter test fixture independently of the site wiring."""
    ports = int(ond['NbMPPT'])
    lower,upper = ond['VMppMin'],ond['VMPPMax']
    if not (ports==ond['NbMPPT'] and 1<=ports<=128 and 0<lower<upper<=ond['VAbsMax']):
        raise ValueError('Invalid MPPT voltage window or port count')
    selected = options.get('series_modules')
    max_voltage = min([ond['VAbsMax'],*[pan[k] for k in ('VMaxIEC','VMaxUL') if k in pan]])
    ns = [n for n in range(1,201) if (not selected or n==selected) and lower<=n*pan['Vmp']<=upper
          and n*pan['Voc']*1.08<=max_voltage]
    if not ns:
        raise ValueError('No diagnostic series length meets the MPPT window and reference voltage margin')
    limit = ond.get('IDCMax') or ond.get('IMaxDC')
    target_w = ond['PNomConv'] * 1150
    choices = []
    for n in ns:
        ideal = target_w/(ports*n*pan['PNom'])
        for parallel in {options['strings_per_mppt']} if 'strings_per_mppt' in options else {1,max(1,math.floor(ideal)),math.ceil(ideal)}:
            if ports*parallel>100000 or (limit and pan['Imp']*parallel*ports>limit):
                continue
            ratio = ports*n*parallel*pan['PNom']/target_w
            choices.append((abs(ratio-1)+0.25*abs(n*pan['Vmp']-(lower+upper)/2)/upper,n,parallel))
    if not choices:
        raise ValueError('No test circuit within the inverter current rating')
    _,series,parallel = min(choices)
    return dict(series_modules=series, strings_per_mppt=parallel,ports=ports,strings=ports*parallel,
                modules=series*parallel*ports, dc_kw=series*parallel*ports*pan['PNom']/1000,
                inverter_kw=ond['PNomConv'],voltage_window_v=[lower,upper],absolute_limit_v=ond['VAbsMax'],
                dc_current_limit_a=limit, basis='One converter, uniform inputs, 8% Voc margin. Diagnostic fixture only.')


def refit_candidate(data, fields, check):
    """Only modify the six root-level fit terms of a silicon model using its own STC data."""
    from pvsyst_auto.components._physics_calib import calibrate_mu_gamma_for_pmp
    from pvsyst_auto.components.editor import replace_value
    from pvsyst_auto.components.single_diode import derive_single_diode_parameters
    p = check['parameters']
    if check['native_only'] or not all(k in p for k in ('NCelS','MuISC','muPmpReq','muVocSpec')):
        raise ValueError('Refitting requires a crystalline silicon PAN with documented cell count and temperature coefficients')
    if not (-1 < p['muPmpReq'] < 0 and p['muVocSpec'] < 0 and 0 <= p['MuISC'] < fields['ISC']*10):
        raise ValueError('Confirm the sign and units of the source temperature coefficients')
    if 'stc_product_mismatch' in check['issues']:
        raise ValueError('Resolve inconsistent nameplate data before fitting')
    stc = dict(voc=fields['Voc'], isc=fields['ISC'], n_cells_s=int(p['NCelS']))
    params = derive_single_diode_parameters(**stc, vmp=fields['Vmp'], imp=fields['Imp'], cell_technology=check['technology_hint'])
    if params['fallback'] or params['gamma_window_fallback']:
        raise ValueError('No supported physical fit within the technology window')
    gamma, slope = calibrate_mu_gamma_for_pmp(**stc, target_mu_pmp_pct_per_c=p['muPmpReq'],
        gamma_ref=params['Gamma'], rs=params['RSerie'], r_sh=params['RShunt'], rp_0=params['Rp_0'],
        rp_exp=params['Rp_Exp'], i_0_ref=params['I0Ref_A'], mu_isc_a_per_c=p['MuISC']/1000)
    if not math.isfinite(slope) or abs(slope-p['muPmpReq'])>.02:
        raise ValueError('Requested temperature coefficient cannot be reproduced by the fit')
    params['muGamma'] = round(gamma,7)
    text = data.decode('utf-8-sig')
    root = next(o for o in objects(text) if not o.path)
    lines = text.splitlines(keepends=True)
    changes = {}
    for key in ('RShunt','Rp_0','Rp_Exp','RSerie','Gamma','muGamma'):
        if len(entries := root.fields.get(key, ())) != 1:
            raise ValueError(f'Refitting requires one existing root {key}')
        index, previous = entries[0]
        lines[index] = replace_value(lines[index],str(params[key]))
        changes[key] = {'from':float(previous), 'to':params[key]}
    return ''.join(lines).encode('utf-8-sig' if data.startswith(b'\xef\xbb\xbf') else 'utf-8'), changes

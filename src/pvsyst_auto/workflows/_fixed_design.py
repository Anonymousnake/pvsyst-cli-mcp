"""Explicit fixed-plane design, identity binding and native file readback."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.modeling.contracts import SOLVER_VERSION, COMPILER_VERSION
from pvsyst_auto.modeling.electrical import build_physical_inverters
from pvsyst_auto.project.paths import workspace_file, project_path
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.temperatures import design_limits
from pvsyst_auto.pvobject import objects
from pvsyst_auto.results import fingerprint
from pvsyst_auto.validation import is_finite_number
from pvsyst_auto.workflows._input_resolution import _source_minimum, as_built_issues


def disclose_design_losses(spec, result, input_report, *, completed=False):
    """Attach loss evidence and flag only executed as-built simulations for review."""
    report = input_report or {}
    sources = set(report.get("applied") or ()) | set(report.get("resolved") or ())
    if "dc_wiring_equivalent_mohm" in sources:
        sources.add("losses.dc_wiring")
    ledger = build_loss_provenance(spec, purpose=spec.get("purpose", "new_design"),
                                   metrics=result.get("metrics"), source_fields=sources)
    result["loss_provenance"] = ledger
    evidence = result.get("design_evidence")
    if isinstance(evidence, dict):
        evidence["loss_provenance"] = ledger
    if completed and ledger["as_built_loss_confirmation_required"]:
        result["status"] = "needs_review"
        if isinstance(result.get("warnings"), list):
            result["warnings"].append("Confirm as-built loss assumptions: " +
                                      ", ".join(ledger["defaulted_losses"] + ledger["zero_unmodeled_losses"]))


def _normalize_dome_wiring(spec, rows):
    """A native dome planner splits one uniform array across its reciprocal faces."""
    hint = ("ground_dome requires one combined total-array subarray with even n_string_ch; "
            "choose ground_layout.dome_wiring='mixed' or 'dual_mppt' (separate faces)")
    if len(rows) != 1:
        raise ValueError(hint)
    row = rows[0]
    n = row.get('n_string_ch')
    if type(n) is not int or n < 2 or n % 2:
        raise ValueError(hint + "; n_string_ch must be an even integer >= 2")
    if row.get('orientation_id', 1) != 1 or row.get('power_sharing_inverter_id', -1) != -1:
        raise ValueError(hint + "; omit per-face orientation and shared-inverter assignments")
    layout = spec.get('ground_layout')
    if not isinstance(layout, dict):
        return spec  # The ordinary utility validator handles invalid/missing geometry.
    layout = dict(layout)
    if layout.get('dome_wiring') == 'separate':
        layout['dome_wiring'] = 'dual_mppt'
    # Infer only the unique integer width consistent with the declared circuits and grid.
    series, sheds, height = row.get('n_mod_serie'), layout.get('shed_count'), layout.get('module_rows')
    if (layout.get('module_columns') is None and all(type(v) is int and v > 0 for v in (series, sheds, height))
            and not any(layout.get(k) is not None for k in ('pvc_name', 'dxf_name', 'gis_name', 'site_polygon'))):
        columns, rem = divmod(series * n, 2 * sheds * height)
        if rem or not columns:
            raise ValueError('Declared dome wiring does not fill equal rectangular faces; reconcile shed_count and module_rows')
        layout['module_columns'] = columns
    return {**spec, 'ground_layout': layout}


def dome_native_plan(plan, target, *, as_built):
    """Keep validated electrical totals; let the native dome compiler assign the two faces."""
    if len(plan.get('subarray_allocations') or ()) != 1:
        raise ValueError('A ground_dome needs one uniform total-array circuit; uneven MPPT groups cannot be remapped')
    if as_built and target is not None and abs(target - plan['installed_dc_kw']) > 0.00050001:
        raise ValueError(f"As-built dome wiring gives {plan['installed_dc_kw']} kWp, inconsistent with target_dc_kw={target}")
    return {k: v for k, v in plan.items() if k != 'subarray_allocations'}


def _shared_port_rows(rows):
    """Represent a declared, uniformly wired shared bank as siblings of one native inverter node."""
    from collections import Counter
    groups = Counter(row.get('power_sharing_inverter_id', -1) for row in rows)
    for row in rows:
        group = row.get('power_sharing_inverter_id', -1)
        if group < 0 or groups[group] > 1:
            yield row
            continue
        count = row.get('n_inverter', 1)
        ports = row['n_inv_mppt']
        if (row.get('independent_mppt') is False or type(count) is not int or count < 1
                or ports % count or ports < count * 2):
            raise ValueError('A shared power stage needs at least two independent MPPTs per inverter')
        first = (ports // count // 2) * count
        for quantity in (first, ports - first):
            member = dict(row, n_inv_mppt=quantity, n_string_ch=quantity * (row['n_string_ch'] // ports))
            if row.get('strings_per_mppt') is not None:
                member['strings_per_mppt'] = row['strings_per_mppt'][:quantity]
            yield member


def normalize_fixed(spec: dict) -> dict:
    """Preserve submitted physical circuits. Never repartition a locked connection."""
    fixed = spec.get('scope', 'fixed_unshaded_grid') == 'fixed_unshaded_grid'
    purpose = spec.get('purpose', 'new_design')
    if purpose not in ('new_design', 'as_built'):
        raise ValueError('Choose as_built or new_design')
    rows = spec.get('subarrays')
    planes = spec.get('fixed_planes')
    if planes is not None:
        if not fixed or not rows or not isinstance(planes,list) or not 1 <= len(planes) <= 8:
            raise ValueError('Use one to eight fixed planes with locked wiring')
        if {row.get('orientation_id',1) for row in rows} != set(range(1,len(planes)+1)):
            raise ValueError('Every plane must have a connected subarray with a valid orientation ID')
        for i, plane in enumerate(planes):
            for key, lo, hi in [('tilt',0,90),('azimuth',-180,180)]:
                value = plane.get(key) if isinstance(plane,dict) else None
                if not is_finite_number(value) or not lo <= value <= hi or round(value,3) != value:
                    raise ValueError(f'Invalid fixed plane {i+1} {key}')
                if i==0 and spec.get(key,value)!=value:
                    raise ValueError(f'{key} must match the first fixed plane')
        spec = {**spec, **planes[0]}
    if spec.get('monthly_albedo') is not None:
        months = spec['monthly_albedo']
        if fixed and not rows:
            raise ValueError('Fixed-plane monthly_albedo requires explicit subarrays')
        if not isinstance(months, list) or len(months) != 12 or any(
                not is_finite_number(v) or not 0 <= v <= 1 or round(v, 3) != v for v in months):
            raise ValueError('monthly_albedo requires 12 ratios in [0, 1] with at most 3 decimals')
    if fixed and rows and any(is_finite_number(spec.get(k)) and round(spec[k], 3) != spec[k] for k in ('tilt', 'azimuth')):
        raise ValueError('Fixed angles require at most three decimal places in the native project')
    if purpose == 'as_built':
        for field, message in as_built_issues(spec):
            raise ValueError(f'{field}: {message}')
    if not rows:
        return spec
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('subarrays must contain explicit objects')
    if spec.get('scope') == 'ground_dome':
        spec = _normalize_dome_wiring(spec, rows)
    if fixed and any(spec.get(k) for k in ('variant', 'template_project', 'shade_aware_mppt', 'shade_mppt_groups')):
        raise ValueError('Explicit fixed wiring uses a new unshaded project, without template or shade grouping')
    normalized = []
    groups = {}
    identities = {}
    for i, row in enumerate(rows, 1):
        row = dict(row)
        ports = row.get('strings_per_mppt')
        if ports is not None:
            if (not isinstance(ports, list) or not ports or any(type(n) is not int or n < 1 for n in ports)
                    or len(ports) != row.get('n_inv_mppt', len(ports)) or sum(ports) != row.get('n_string_ch')):
                raise ValueError(f'subarrays[{i-1}] inconsistent MPPT port or string totals')
            if len(set(ports)) != 1:
                raise ValueError('Unequal port loading needs separate uniform subarrays with a shared inverter group')
            row['n_inv_mppt'] = len(ports)
        if 'independent_mppt' in row:
            if type(row['independent_mppt']) is not bool:
                raise ValueError('independent_mppt must be a boolean')
            if not fixed:
                raise ValueError(
                    "independent_mppt is only accepted on scope='fixed_unshaded_grid'; "
                    "omit it on ground_sheds/ground_dome (MPPT mode is derived from n_inv_mppt)"
                )
        if fixed or purpose == 'as_built':
            if fixed and not planes and row.get('orientation_id', 1) != 1:
                raise ValueError('A fixed project uses orientation_id=1')
            n, m = row.get('n_string_ch'), row.get('n_inv_mppt')
            if type(n) is not int or type(m) is not int or m < 1 or n < 1 or n % m:
                raise ValueError('Locked strings must divide evenly per subarray. Declare separate shared groups for unequal wiring')
        group = row.get('power_sharing_inverter_id', -1)
        if type(group) is not int or group < -1:
            raise ValueError('Invalid shared inverter group')
        physical = ('shared', group) if group >= 0 else ('dedicated', i)
        if 'inverter_id' in row:
            name = row['inverter_id']
            if not fixed or not isinstance(name, str) or not name.strip() or not name.isprintable() or name != name.strip():
                raise ValueError('inverter_id must be a nonblank fixed-plane equipment ID')
            key = name.casefold()
            if groups.setdefault(physical, key) != key or identities.setdefault(key, physical) != physical:
                raise ValueError('inverter_id must have a unique correspondence to the physical inverter group')
        normalized.append(row)
    if fixed:
        normalized = list(_shared_port_rows(normalized))
    return {**spec, 'scope': spec.get('scope', 'fixed_unshaded_grid'), 'subarrays': normalized}


def fixed_capacity(store, spec, components, target, input_report=None):
    from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan, SUBARRAY_ENV_KEYS, _pan_float, _ond_field
    from pvsyst_auto.workflows.utility_validation import _pan_physical_fields, _ond_pnom_kw
    if (input_report or {}).get('networks'):
        from pvsyst_auto.workflows._network_design import fixed_network_capacity
        return fixed_network_capacity(store,spec,components,target,input_report, plan_circuit=fixed_capacity)
    pan, ond = components['PAN'], components['OND']
    env = {k: v for k, v in (spec.get('auto_sizing') or {}).items() if k in SUBARRAY_ENV_KEYS}
    capacity = spec.get('capacity')
    if capacity:
        env = dict(min_ambient_c=capacity['design_min_temperature_c'], min_operating_c=capacity['design_min_operating_temperature_c'],
                   max_operating_c=capacity['design_max_operating_temperature_c'], voltage_standard=capacity['voltage_standard'])
    minimum = _source_minimum(input_report or {})
    if minimum is not None and env.setdefault('min_ambient_c', minimum) != minimum:
        raise ValueError('Locked cold Voc qualification conflicts with source design_min_temp_c')
    pf = _pan_physical_fields(store, pan)
    inv = ond['electrical']
    if (input_report or {}).get('wiring_search'):
        e = input_report['wiring_search']['equipment']
        ratings = input_report['wiring_constraints']
        capacity = dict(cold_voc_v=e['cold_voc'], hot_vmp_v=e['hot_vmp'], cold_vmp_v=e['cold_vmp'],
            module_max_operating_current_a=e['hot_imp'], module_max_short_circuit_current_a=e['hot_isc'],
            mppt_max_operating_current_a=e['i_mppt'], mppt_max_short_circuit_current_a=e['isc_mppt'],
            max_dc_ac_ratio=2.5, design_min_temperature_c=env.get('min_ambient_c',-10),
            design_min_operating_temperature_c=env.get('min_operating_c',0),
            design_max_operating_temperature_c=env.get('max_operating_c',65),
            design_basis=ratings.get('rating_reference') or 'Single-MPPT OND current limit')
    if capacity:
        from pvsyst_auto.engineering.wiring_search import check_declared_envelope
        check_declared_envelope(pan['electrical'], inv, capacity)
    elif pf.get('Technol') not in (['mtSiMono'], ['mtSiPoly']):
        raise ValueError('Fixed explicit wiring needs supported module coefficients. Use a verified electrical envelope for other technologies')
    if not all((_ond_field(pan['electrical'], k) or 0) > 0 for k in ('VMax'+env.get('voltage_standard', 'IEC'), 'Voc', 'Vmp', 'ISC', 'Imp')):
        raise ValueError('Missing module reference currents, voltages or system voltage for the selected standard')
    if not all((_ond_field(inv, k) or 0) > 0 for k in ('VMppMin', 'VMPPMax', 'VAbsMax', 'NbMPPT', 'IDCMax')):
        raise ValueError('Explicit fixed wiring requires inverter MPPT voltage, absolute voltage, port count and DC current data')
    plan = build_explicit_subarrays_plan(store, pan, ond, spec['subarrays'], target_dc_kw=target,
                                         orientations_count=len(spec.get('fixed_planes') or [1]), enforce_mppt_window=True, declared_envelope=capacity, **env)
    if target and abs(target - plan['installed_dc_kw']) > 0.00050001:
        raise ValueError(f"Locked circuits give {plan['installed_dc_kw']} kWp, inconsistent with target_dc_kw={target}")
    if capacity and not capacity.get('min_dc_ac_ratio', 0) <= plan['installed_dc_kw']/plan['installed_ac_kw'] <= capacity['max_dc_ac_ratio']:
        raise ValueError('Declared DC/AC limits do not cover the locked wiring')
    for source, row in zip(spec['subarrays'], plan['subarray_allocations']):
        row['independent_mppt'] = source.get('independent_mppt', True)
        if row['independent_mppt'] is False and (plan['mppt_per_inverter'] != 1 or row['n_inv_mppt'] != 1 or row['power_sharing_inverter_id'] >= 0):
            raise ValueError('Ordinary connection mode requires one inverter with a single MPPT')
    checks = plan['electrical_checks']
    for key in ('beta_vmp_pct_per_c', 'alpha_isc_pct_per_c'):
        if not capacity and key not in env:
            checks['assumptions'].append(f'{key} uses the crystalline silicon design default')
    if checks['declared_uniform_mppt_isc_limit_a'] is None:
        checks['assumptions'].append('Per-MPPT short-circuit limit is not verified. Confirm the equipment rating')
    rows = plan['subarray_allocations']
    physical = build_physical_inverters(rows, ond_name=Path(ond['name']).name, pnom_ac_kw=_ond_pnom_kw(inv),
                                        mppt_per_inv=plan['mppt_per_inverter'], pnom_w=_pan_float(pf, 'PNom'))
    ledger = []
    for unit in physical:
        data = unit.to_dict()
        for i in unit.subarray_indices:
            if name := spec['subarrays'][i-1].get('inverter_id'):
                data['inverter_id'] = name
        if unit.used_mppt_total != unit.available_mppt_total:
            raise ValueError('Explicit fixed groups must account for all hardware MPPTs, including shared groups')
        data['port_groups'] = [{'subarray_id': i, 'mppt_count': rows[i-1]['n_inv_mppt'],
                                'strings_per_mppt': rows[i-1]['n_string_ch'] // rows[i-1]['n_inv_mppt']}
                               for i in unit.subarray_indices]
        ledger.append(data)
    if len({x['inverter_id'].casefold() for x in ledger}) != len(ledger):
        raise ValueError('Duplicate physical inverter identity')
    plan['physical_inverters'] = ledger
    return plan


def synthesize_fixed(store, spec, *, pan_name, ond_name, site_name, met_name, plan, allow_missing_site,
                     allow_missing_met, horizon):
    losses = spec.get('losses') or {}
    orientations = [{'id':i, 'field_type':'FixedPlane', 'tilt_deg':p['tilt'], 'azimuth_deg':p['azimuth']}
                    for i,p in enumerate(spec.get('fixed_planes', []),1)] or None
    rows = [dict(row, pan_name=row.get('pan_name',pan_name), ond_name=row.get('ond_name',ond_name),
                 lid_loss=losses.get('LIDLoss', 0), pmism_mpp=losses.get('PMismMPP'),
                 module_quality_loss=losses.get('ModuleQualityLoss')) for row in plan['subarray_allocations']]
    limits = design_limits(plan['design'])
    data = synthesize_project_and_variant(store, project_comment=Path(spec['new_project']).stem,
        site_name=site_name, met_name=met_name, tilt_deg=spec['tilt'], azimuth_deg=spec['azimuth'],
        subarrays=rows, orientations=orientations, u_factor=losses.get('UFactor', 29), ageing=losses.get('ageing'),
        p50_p90=spec.get('p50_p90'), horizon=horizon, limits=limits,
        allow_missing_site=allow_missing_site, allow_missing_met=allow_missing_met)
    data['utility_summary'] = {'field_type': 'FixedPlane', 'fixed_planes': orientations, 'bifacial_enabled': False, 'include_3d_scene': False,
        'physical_inverters': plan['physical_inverters'], 'subarray_allocations': plan['subarray_allocations'],
        'monthly_albedo': spec.get('monthly_albedo', [0.2]*12), 'module_count': plan['module_count'],
        'string_count': plan['string_count'], 'installed_dc_kw': plan['installed_dc_kw'], 'installed_ac_kw': plan['installed_ac_kw']}
    return {'limits': limits}, data


def bind_fixed_design(workspace, spec, plan, template, evidence, result):
    """Use content hashes rather than absolute paths. Exclude output location and requested digest."""
    inputs = {k: v for k, v in spec.items() if k not in ('expected_design_digest', 'new_project')}
    hashes = {k: evidence['components'][k]['sha256'] for k in ('PAN', 'OND')}
    if evidence.get('source_report'):
        hashes['design_sources'] = evidence['source_report']['binding_sha256']
    if not all(hashes.values()):
        if spec.get('expected_design_digest'):
            raise ValueError('Design digest mismatch. Unverifiable equipment identity')
        evidence['digest_unavailable'] = 'Missing equipment file hashes'
        return
    if template:
        for key, variant in (('project', None), ('variant', template['variant'])):
            path = project_path(workspace, template['project'], variant)
            hashes[key] = fingerprint(path)
    weather = spec['weather']
    for key, folder, ext in [('sit_name', 'Sites', '.SIT'), ('met_name', 'Meteo', '.MET'),
                             ('csv_name', 'Meteo', '.csv'), ('weather_manifest_name', 'Results', '.json')]:
        if weather.get(key) and weather['mode'] in ('existing', 'synthetic_from_site', 'csv'):
            path = workspace_file(workspace, folder, weather[key], ext)
            if path.is_file():
                hashes[key] = fingerprint(path)
    envelope = [2, SOLVER_VERSION, COMPILER_VERSION, inputs, hashes, plan]
    digest = hashlib.sha256(json.dumps(envelope, allow_nan=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    evidence.update(design_digest=digest, design_input_sha256=hashes, purpose=spec.get('purpose', 'new_design'))
    result['design_digest'] = digest
    expected = spec.get('expected_design_digest')
    if expected and expected.lower() != digest:
        raise ValueError('Design digest mismatch. Recheck device, template, weather, wiring, orientation and loss inputs before running')


def check_fixed_readback(store, project, variant, *, tilt, azimuth, pan, ond, rows, losses, evidence, albedo=None, planes=None):
    """Compare the saved fields independently of the writer and fail before simulating a divergent design."""
    text, _ = store._text(store._read(store._path(project, variant)))
    blocks = list(objects(text.lstrip('\ufeff')))
    subs = [b for b in blocks if b.object_type == 'pvSubArray']
    orientations = store.inspect_parameters(project, variant)['orientations']
    planes = planes or [{'tilt':tilt,'azimuth':azimuth}]
    if len(orientations) != len(planes) or len(subs) != len(rows):
        raise ValueError('Unexpected saved subarray or orientation count')
    values = orientations[0]['values']
    if values.get('FieldType') != 'FixedPlane':
        raise ValueError('Saved orientation is not the requested fixed plane')
    checked = {}
    def check(key, actual, expected, precision=1e-8):
        if isinstance(expected, str):
            matches = actual.casefold() == expected.casefold()
        else:
            matches = math.isclose(float(actual), expected, rel_tol=0, abs_tol=precision)
        if not matches:
            raise ValueError(f'Saved {key}={actual!r} differs from planned {expected!r}')
        checked[key] = actual
    for position, (actual, requested) in enumerate(zip(orientations,planes),1):
        values = actual['values']
        if values.get('FieldType') != 'FixedPlane':
            raise ValueError('Unexpected orientation type in native fixed project')
        prefix = f'{position}.' if len(planes)>1 else ''
        check(prefix+'FieldTilt', values['FieldTilt'], requested['tilt'], 0.00050001)
        check(prefix+'FieldAzim', values['FieldAzim'], requested['azimuth'], 0.00050001)
    for idx, (sub, row) in enumerate(zip(subs, rows), 1):
        if 'independent_mppt' in row and bool(int(sub.one('Flags')[1].lstrip('$'), 16) & 0x400) != row['independent_mppt']:
            raise ValueError('Saved MPPT mode differs from the declared wiring')
        required = {'PVModule': row.get('pan_name',pan), 'GInverter': row.get('ond_name',ond), 'NModSerie': row['n_mod_serie'],
                    'NStringCh': row['n_string_ch'], 'NInverter': row['n_inverter'], 'NInvMPPT': row['n_inv_mppt']}
        if 'power_sharing_inverter_id' in row:
            sharing = bool(int(sub.one('Flags')[1].lstrip('$'), 16) & 0x100)
            if sharing != (row['power_sharing_inverter_id'] >= 0):
                raise ValueError('Saved power sharing flag differs from the declared inverter group')
            if 'pnom_ac_in_mppt' in row:
                check(f'{idx}.PNomAC_InMPPT', sub.one('PNomAC_InMPPT')[1], float(f"{row['pnom_ac_in_mppt']:.2f}"))
            required['NoOrientation'] = row['orientation_id']
            required['SubArrayId'] = row['subarray_id']
            required['PowerSharingInverterId'] = row['power_sharing_inverter_id']
        for key, expected in required.items():
            check(f'{idx}.{key}', sub.one(key)[1], expected)
        for key, native in [('PMismMPP', 'PMismMPP'), ('ModuleQualityLoss', 'PQualityModU'),
                            ('ModuleQualityLoss', 'PQualityModI'), ('LIDLoss', 'LIDLoss')]:
            if key in losses:
                check(f'{idx}.{native}', sub.one(native)[1], losses[key], 0.0050001)
    if 'UFactor' in losses:
        targets = [b for b in blocks if 'UFactor' in b.fields]
        if len(targets) != 1:
            raise ValueError('Ambiguous thermal factor in saved design')
        check('UFactor', targets[0].one('UFactor')[1], losses['UFactor'], 0.00050001)
    if albedo is not None:
        from pvsyst_auto.workflows._spatial_evidence import read_project_albedo
        checked['monthly_albedo'] = read_project_albedo(store, project, albedo)
    evidence['saved_readback'] = {'verified': True, 'fields': checked, 'effect_verified': False}

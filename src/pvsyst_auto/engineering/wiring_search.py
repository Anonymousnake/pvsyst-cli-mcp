"""Bounded, deterministic reconstruction and new-design search for uniform MPPT groups."""
from __future__ import annotations

from collections import Counter
import math

from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.sizing import (
    _infer_beta_voc_pct, _inspect_ond_mppt_limits, _resolve_loose_component,
    _require_crystalline_estimate, DEFAULT_ALPHA_ISC_PCT_PER_C, DEFAULT_BETA_VMP_PCT_PER_C,
)
from pvsyst_auto.pvobject import pan_validation_fields
from pvsyst_auto.validation import finite_number


COUNTS = ('modules_per_string', 'module_count', 'inverter_count', 'string_count', 'available_slots', 'combiner_boxes')
RATINGS = ('mppt_max_operating_current_a', 'mppt_max_short_circuit_current_a')
_SEARCH_OPTIONS = {
    'voltage_standard', 'min_ambient_c', 'min_operating_c', 'max_operating_c',
    'min_dc_ac_ratio', 'max_dc_ac_ratio', 'capacity_tolerance_pct',
    'beta_voc_pct_per_c', 'beta_vmp_pct_per_c', 'alpha_isc_pct_per_c',
}


def _field(inv, key, *, optional=False):
    f = inv['fields'].get(key) or {}
    if f.get('status') == 'declared':
        return f['value']
    if optional and f.get('status') in ('missing', 'not_declared'):
        return None
    raise ValueError(f'Expected a unique, positive equipment value for {key}')


def _num(value, field, lower, upper):
    return finite_number(value, field, minimum=lower, maximum=upper)


def _equipment(store, pan_name, ond_name, standard, wiring, options, assumptions):
    _, _, pan_text = _resolve_loose_component(store.components, 'PAN', pan_name)
    _, _, ond_text = _resolve_loose_component(store.components, 'OND', ond_name)
    pan = electrical_inventory('PAN', pan_text)
    ond = electrical_inventory('OND', ond_text)
    pf = pan_validation_fields(pan_text)
    _require_crystalline_estimate(pf)
    if _field(pan, 'GRef') != 1000 or _field(pan, 'TRef') != 25:
        raise ValueError('Automatic sizing requires STC reference values at 1000 W/m² and 25 °C')
    voc, vmp, imp, isc = (_field(pan, k) for k in ('Voc', 'Vmp', 'Imp', 'ISC'))
    if vmp >= voc or imp > isc:
        raise ValueError('Inconsistent PAN reference voltage or current')
    vmn, vmx, absolute, ac, ports = (_field(ond, k) for k in ('VMppMin','VMPPMax','VAbsMax','PNomConv','NbMPPT'))
    if vmn > vmx or vmx > absolute or ports > 256:
        raise ValueError('Inconsistent inverter voltage window or port count')
    vcap = min(absolute, _field(pan, 'VMax' + standard))
    idc = _field(ond, 'IDCMax')
    inv_max = _field(ond, 'IMaxDC', optional=True)
    if inv_max:
        idc = min(inv_max, idc)
    connectors = _field(ond, 'NbInputs', optional=True)
    errors, isc_limit = _inspect_ond_mppt_limits(ond_text)
    if errors:
        raise ValueError(' '.join(errors))
    reference = wiring.get('rating_reference')
    if all(k in wiring for k in RATINGS) and isinstance(reference, str) and reference.strip():
        op, sc = (_num(wiring[k], k, 0.001, 1e6) for k in RATINGS)
    elif (ports == 1 and wiring.get('purpose') == 'as_built' and idc > 0
          and not any(k in wiring for k in RATINGS) and reference is None):
        op = idc
        sc = isc_limit or idc  # Do not invent additional short-circuit headroom.
        assumptions.append('Single-MPPT inverter (NbMPPT=1, as_built): using OND total IDCMax as sole-MPPT '
                           'operating current ceiling; per-MPPT short-circuit limit not independently declared '
                           '— verify against inverter datasheet.')
    else:
        raise ValueError('Declare the per-MPPT operating and short-circuit ratings and their rating_reference. Total IDCMax is not a port rating')
    if sc < op or (isc_limit and sc > isc_limit):
        raise ValueError('Per-MPPT short-circuit rating conflicts with the operating limit or OND IscMax')
    cold, low, high = (_num(options.get(k, default), k, lo, hi) for k, default, lo, hi in (
        ('min_ambient_c', -10, -60, 40), ('min_operating_c', 0, -60, 50), ('max_operating_c', 65, 10, 100)))
    if not cold <= low <= high or any(int(x) != x for x in (cold, low, high)):
        raise ValueError('Use ordered whole-degree design temperatures')
    beta = _infer_beta_voc_pct(pf, voc, options.get('beta_voc_pct_per_c'), assumptions)
    def coefficient(key, default, lo, hi):
        if options.get(key) is None:
            assumptions.append(f'{key}={default} crystalline silicon estimate')
            return default
        return _num(options[key], key, lo, hi)
    bv = coefficient('beta_vmp_pct_per_c', DEFAULT_BETA_VMP_PCT_PER_C, -1, -0.05)
    ai = coefficient('alpha_isc_pct_per_c', DEFAULT_ALPHA_ISC_PCT_PER_C, 0, 0.3)
    cold_voc = voc * max(1, 1 + beta/100*(cold-25))
    hot_vmp = vmp * min(1, 1 + bv/100*(high-25))
    cold_vmp = vmp * max(1, 1 + bv/100*(low-25))
    hot_imp, hot_isc = (v * max(1, 1 + ai/100*(high-25)) for v in (imp, isc))
    return dict(module_kw=_field(pan, 'PNom') / 1000, ac_kw=ac, ports=ports, connectors=connectors,
        hot_vmp=hot_vmp, cold_vmp=cold_vmp, cold_voc=cold_voc, v_min=vmn, v_max=vmx, v_abs=vcap,
        i_mppt=op, isc_mppt=sc, idc=idc, hot_imp=hot_imp, hot_isc=hot_isc)


def _candidates(w, e, target, minimum, maximum, tolerance, audit):
    ports, kw = e['ports'], e['module_kw']
    lower = max(1, math.ceil(e['v_min'] / e['hot_vmp']))
    upper = min(100, math.floor(e['v_max'] / e['cold_vmp']), math.floor(e['v_abs'] / e['cold_voc']))
    current_limit_par_max = min(int(e['i_mppt']/e['hot_imp']), int(e['isc_mppt']/e['hot_isc']),
                                int(e['idc']/(ports*e['hot_imp'])))
    par_max = min(100, current_limit_par_max)
    if not w.get('combiner_boxes') and e['connectors']:
        direct_cap = e['connectors']//ports
        if lower <= upper and direct_cap < par_max:
            audit['_direct_cap'] = direct_cap
        par_max = min(par_max, direct_cap)
    audit.update(series_range=[lower, upper], max_parallel_per_mppt=par_max, physical_inverter_range=[1, 10000])
    if lower > upper or par_max < 1:
        raise ValueError('No valid string length or current/connector budget for the declared equipment')
    counts = Counter()
    audit['rejections_by_group'] = counts
    nearest = math.inf
    for series in range(lower, upper+1):
        if w.get('modules_per_string', series) != series:
            counts['locked_series'] += 1
            continue
        for par in range(1, par_max+1):
            strings_unit = par*ports
            modules_unit = series*strings_unit
            dc_unit = modules_unit * kw
            ratio = dc_unit/e['ac_kw']
            if not minimum - 1e-10 <= ratio <= maximum + 1e-10:
                counts['dc_ac_ratio'] += 1
                continue
            locked = [(w[k], step) for k, step in [('module_count', modules_unit), ('string_count', strings_unit), ('inverter_count', 1)] if k in w]
            if any(total % step for total, step in locked) or len({total//step for total,step in locked}) > 1:
                counts['locked_counts'] += 1
                continue
            min_inv, max_inv = 1, min(10000, 100000//strings_unit, 100000//ports)
            if 'available_slots' in w:
                max_inv = min(max_inv, w['available_slots']//modules_unit)
            if locked:
                n = locked[0][0]//locked[0][1]
                min_inv, max_inv = max(n,min_inv), min(n,max_inv)
            boxes = w.get('combiner_boxes')
            if boxes:
                # A combiner feeds a single port. Require an equal number of outputs per MPPT.
                min_inv = max(min_inv, math.ceil(boxes/strings_unit))
                max_inv = min(max_inv, boxes//ports)
                if e['connectors']:
                    min_inv = max(min_inv, math.ceil(boxes/e['connectors']))
            if max_inv < min_inv:
                counts['slots_or_connections'] += 1
                continue
            ideal = min(max_inv, max(min_inv, target/dc_unit))
            nearest = min(nearest, abs(round(ideal)*dc_unit - target))
            lo = max(min_inv, math.ceil(target*(1-tolerance/100)/dc_unit - 1e-9))
            hi = min(max_inv, math.floor(target*(1+tolerance/100)/dc_unit + 1e-9))
            if hi < lo:
                counts['capacity_tolerance'] += 1
                continue
            if boxes:
                choices = [n for n in audit['_divisors'] if lo <= n <= hi and boxes % (n*ports) == 0]
                if not choices:
                    counts['combiner_assignment'] += 1
                    continue
                count = len(choices)
            else:
                # For fixed series/parallel the error increases away from the nearest integer.
                # Only the closest three on each side can contribute to the global top three.
                choices = sorted({max(lo,min(hi,math.floor(ideal)+i)) for i in range(-2,4)})
                count = hi-lo+1
            audit['candidate_count'] += count
            for n in choices:
                modules = n*modules_unit
                power = modules * kw
                margin = min((series*e['hot_vmp']-e['v_min'])/e['v_min'], (e['v_max']-series*e['cold_vmp'])/e['v_max'],
                             (e['v_abs']-series*e['cold_voc'])/e['v_abs'])
                key = (round(abs(power-target),9), n, round(abs(ratio-1.1),9), -round(margin,9), series, par)
                yield key, dict(series_modules=series, parallel_strings_per_mppt=par, mppt_per_inverter=ports,
                    inverter_count=n, string_count=n*strings_unit, module_count=modules, installed_dc_kw=round(power,6),
                    installed_ac_kw=round(n*e['ac_kw'],6), dc_ac_ratio=round(ratio,6), capacity_error_pct=round((power-target)/target*100,6) + 0.0,
                    unused_slots=w['available_slots']-modules if 'available_slots' in w else None,
                    combiner_boxes=boxes, min_voltage_headroom_pct=round(100*margin,6),
                    mppt_operating_headroom_a=round(e['i_mppt']-par*e['hot_imp'],6),
                    mppt_isc_headroom_a=round(e['isc_mppt']-par*e['hot_isc'],6))
    if math.isfinite(nearest):
        audit['nearest_capacity_gap_kw_before_combiner_assignment'] = round(nearest, 9)


def solve_wiring(store, *, pan_name, ond_name, target_dc_kw, wiring, **options):
    import heapq
    answer = {'status':'blocked', 'issues':[], 'assumptions':[], 'recommended':None, 'alternatives':[],
              'questions':[], 'estimated': True, 'requires_review':True, 'native_runs':0}
    audit = answer['search'] = {'candidate_count': 0, 'complete':False, 'scope':'uniform, all hardware ports active, up to 100 modules/string and 100 strings/port',
        'ranking':['absolute DC error','inverter count','distance from DC/AC 1.1','maximise minimum relative voltage margin','series','parallel']}
    try:
        if not isinstance(wiring,dict) or set(wiring)-set((*COUNTS,*RATINGS,'purpose','rating_reference')):
            raise ValueError('Invalid wiring constraints')
        for k in COUNTS:
            if k in wiring and (type(wiring[k]) is not int or not (0 if k == 'combiner_boxes' else 1) <= wiring[k] <= 10000000):
                raise ValueError(f'{k} must be a positive integer within the supported range')
        purpose = wiring.get('purpose','new_design')
        standard = options.get('voltage_standard','IEC')
        if purpose not in ('as_built','new_design') or standard not in ('IEC','UL'):
            raise ValueError('Declare a supported design purpose and voltage standard')
        if 'purpose' in options:
            raise ValueError('Declare purpose only in wiring, not as a separate sizing option')
        if purpose == 'as_built':
            if not all(isinstance(name, str) and name.strip() for name in (pan_name, ond_name)):
                raise ValueError('As-built reconstruction requires the installed PAN and OND file names')
            unsupported = set(options) - _SEARCH_OPTIONS
            for key in ('allow_asymmetric_mppt', 'slot_policy'):
                if options.get(key) is None or options.get(key) is False:
                    unsupported.discard(key)
            if unsupported:
                raise ValueError('Cannot ignore as-built constraints: ' + ', '.join(sorted(unsupported)))
            if not any(key in wiring for key in ('module_count', 'modules_per_string', 'string_count', 'inverter_count')):
                raise ValueError('A target alone cannot establish installed wiring. Supply as-built counts or string length')
            audit['locked_equipment'] = {'pan_name': pan_name, 'ond_name': ond_name}
            audit['locked_counts'] = {key: wiring[key] for key in COUNTS if key in wiring}
        e = answer['equipment'] = _equipment(store, pan_name, ond_name, standard, wiring, options, answer['assumptions'])
        if target_dc_kw is None and wiring.get('module_count'):
            target_dc_kw = wiring['module_count'] * e['module_kw']
        if target_dc_kw is None and purpose == 'as_built' and 'modules_per_string' in wiring and 'string_count' in wiring:
            target_dc_kw = wiring['modules_per_string'] * wiring['string_count'] * e['module_kw']
        target = _num(target_dc_kw, 'target_dc_kw', 0.000001, 1e10)
        low = _num(options.get('min_dc_ac_ratio', 0.85), 'min_dc_ac_ratio', 0.01, 2.5)
        high = _num(options.get('max_dc_ac_ratio', 1.25), 'max_dc_ac_ratio', low, 2.5)
        tol = _num(options.get('capacity_tolerance_pct', 8), 'capacity_tolerance_pct', 0, 20)
        if purpose == 'as_built':
            tol = 0
        boxes = wiring.get('combiner_boxes', 0)
        audit['_divisors'] = [n for n in range(1,min(boxes,10000)+1) if boxes % n == 0]
        choices = heapq.nsmallest(3, _candidates(wiring, e, target, low, high, tol, audit), key=lambda x:x[0])
        audit['complete'] = True
        if not choices:
            raise ValueError('No connection meets all declared constraints. Inspect the string window, rejected groups and available slots')
        answer['alternatives'] = [data for key,data in choices]
        if purpose == 'as_built' and (audit['candidate_count'] != 1 or 'inverter_count' not in wiring
                                      or not ('modules_per_string' in wiring or 'string_count' in wiring)):
            answer['questions'].append('Confirm inverter count and modules per string or active string count from the as-built single-line diagram')
            answer['status'] = 'needs_review'
        else:
            answer['recommended'] = answer['alternatives'].pop(0)
            answer['status'] = 'ready'
    except (ValueError, KeyError, OSError) as exc:
        answer['issues'].append({'field':'wiring','message':str(exc)})
    finally:
        audit.pop('_divisors',None)
        cap = audit.pop('_direct_cap', None)
        # Every feasible group meets its locked counts, so an over-cap request
        # (including one implied by module/series counts) also has no candidate.
        if cap is not None and not audit['candidate_count']:
            hint = (f"OND NbInputs={e['connectors']} caps direct strings per MPPT at {cap}. "
                    "Set wiring.combiner_boxes to the actual number of external combiner boxes if present.")
            audit['connector_cap_hint'] = hint
            answer['issues'].append({'field':'wiring.combiner_boxes', 'message':hint})
    return answer


def check_declared_envelope(pan, ond, cap):
    """Validate explicit manufacturer bounds for an already connected circuit without resizing."""
    from pvsyst_auto.engineering.sizing import _capacity_technology
    _capacity_technology(_field(pan, 'Technol'))
    if _field(pan, 'GRef') != 1000 or _field(pan, 'TRef') != 25:
        raise ValueError('Explicit circuits require standard reference conditions')
    if not cap['hot_vmp_v'] <= cap['cold_vmp_v'] <= cap['cold_voc_v']:
        raise ValueError('Require hot Vmp <= cold Vmp <= cold Voc')
    if cap['design_min_temperature_c'] <= 25 <= cap['design_max_operating_temperature_c'] and cap['cold_voc_v'] < _field(pan,'Voc'):
        raise ValueError('Cold open-circuit bound must cover Voc at the reference temperature')
    if cap['design_min_operating_temperature_c'] <= 25 <= cap['design_max_operating_temperature_c'] and not cap['hot_vmp_v'] <= _field(pan,'Vmp') <= cap['cold_vmp_v']:
        raise ValueError('MPPT design envelope must cover the reference maximum power point')
    for k in ('module','mppt'):
        if cap[k+'_max_operating_current_a'] > cap[k+'_max_short_circuit_current_a']:
            raise ValueError(f'{k} short-circuit limit must cover the operating current')
    if cap['module_max_operating_current_a'] < _field(pan,'Imp') or cap['module_max_short_circuit_current_a'] < _field(pan,'ISC'):
        raise ValueError('Module current envelope must cover the reference currents')
    if _field(ond, 'VMppMin') > _field(ond, 'VMPPMax') or _field(ond, 'VMPPMax') > _field(ond, 'VAbsMax'):
        raise ValueError('Inconsistent inverter voltage window')

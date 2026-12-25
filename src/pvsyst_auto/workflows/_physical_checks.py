"""Apply declared physical constraints to the actual single-run outputs."""
from __future__ import annotations

from pvsyst_auto.engineering.inverter_output import audit_inverter_output
from pvsyst_auto.workflows._roof_section import _fixed_tilt, check_roof_section


def _hold(record, check):
    record.update(recommendation_withheld=True, quotation_withheld=True, construction_withheld=True)
    if record.get('status') == 'completed':
        record['status'] = 'needs_review'
    for issue in check['issues']:
        if issue not in record.setdefault('warnings', []):
            record['warnings'].append(issue)


def preflight_physical(spec, result, *, house=False):
    if not isinstance(spec, dict):
        return True
    section = spec.get('roof_section')
    losses = spec.get('losses') or {}
    wind = isinstance(losses, dict) and losses.get('wind_factor') is not None
    if not wind and section is None and spec.get('inverter_limit') is None:
        return True
    if (spec.get('zones') is not None or spec.get('variant_policy') == 'independent'
            or spec.get('scope') == 'stand_alone'):
        result['issues'].append({'field': 'scope', 'message': 'Physical checks require one grid-connected variant.'})
    if wind and (spec.get('scope', 'fixed_unshaded_grid') == 'fixed_unshaded_grid' and not spec.get('subarrays')):
        result['issues'].append({'field': 'losses.wind_factor', 'message': 'Require explicit wiring for wind-dependent synthesis.'})
    if section is not None:
        layout = spec.get('auto_layout') or {} if house else spec
        tilt = layout.get('tilt_deg' if house else 'tilt') if isinstance(layout, dict) else None
        if (house and layout.get('planes')) or spec.get('fixed_planes') or spec.get('scope') in ('ground_tracker', 'ground_dome'):
            tilt = None
        check = result['roof_section_check'] = check_roof_section(section, tilt_deg=tilt)
        if check['status'] != 'compliant':
            result['issues'].append({'field': 'roof_section', 'message': '; '.join(check['issues'])})
    if result['issues']:
        result.update(status='blocked', stage='physical_checks', recommendation_withheld=True,
                      quotation_withheld=True, construction_withheld=True)
        return False
    return True


def _audit(csv_path, limit, year):
    check = audit_inverter_output(csv_path, limit=limit, year=year)
    check.update(year=year, csv_sha256=check['provenance'].get('source_sha256'))
    return check


def record_inverter_check(record, csv_path, year, *, limit=None, loading=False):
    if limit is None:
        limit = record.get('inverter_limit')
    if limit is None:
        if loading and 'inverter_output_check' in record:
            raise ValueError('Inverter output check is missing its documented limit')
        return
    check = _audit(csv_path, limit, year)
    if loading:
        if check != record.get('inverter_output_check') or (check['status'] != 'within_limit' and
                (record.get('status') != 'needs_review' or record.get('recommendation_withheld') is not True)):
            raise ValueError('Inverter output check differs from the bound hourly results or review decision')
        return
    record.update(inverter_limit=limit, inverter_output_check=check)
    if check['status'] != 'within_limit':
        _hold(record, check)


def observe_design(spec, result, store, simulation, *, house=False):
    limit = spec.get('inverter_limit')
    section = spec.get('roof_section')
    losses = spec.get('losses') or {}
    if limit is None and section is None and losses.get('wind_factor') is None:
        return
    csv_path = (simulation.get('artifacts') or {}).get('csv')
    year = simulation.get('simulated_year') or (simulation.get('metrics') or {}).get('year') or spec['year']
    record_inverter_check(result, csv_path, year, limit=limit)
    project = spec['new_project']
    variant = simulation.get('working_variant') or simulation.get('variant') or spec.get('variant', 'VC0')
    if section is not None:
        native = store.inspect_parameters(project, variant)
        tilt = _fixed_tilt(native)
        requested = (spec.get('auto_layout') or {}).get('tilt_deg') if house else spec.get('tilt')
        check = check_roof_section(section, tilt_deg=tilt)
        if check['status'] == 'compliant' and tilt != requested:
            check.update(status='blocked', construction_withheld=True)
            check['issues'].append('Saved orientation differs from the requested roof tilt.')
        check['readback_verified'] = check['status'] == 'compliant'
        result.update(roof_section=section, roof_section_check=check)
        if not check['readback_verified']:
            _hold(result, check)
    if losses.get('wind_factor') is not None:
        from pvsyst_auto.workflows._wind_thermal import verify_wind_thermal

        weather = (result.get('artifacts', {}).get('prepare') or {}).get('manifest')
        check = verify_wind_thermal(csv_path, weather_path=weather, year=year,
                                    u_factor=losses.get('UFactor'), wind_factor=losses['wind_factor'],
                                    variant_path=store._path(project, variant))
        result['wind_thermal_check'] = check
        if check['status'] != 'verified':
            _hold(result, check)

"""Apply declared physical constraints to the actual single-run outputs."""
from __future__ import annotations

from pathlib import Path

from pvsyst_auto.engineering.inverter_output import audit_inverter_output, native_inverter_limit
from pvsyst_auto.workflows._design_grid_limit import terminal_request, verify_saved_limit
from pvsyst_auto.workflows._owner_settlement import audit_settlement, validate_settlement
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
    terms = spec.get('owner_settlement')
    if spec.get('inverter_limit') is not None:
        try:
            terminal_request(spec['inverter_limit'])
            if result.get('grid_export_limit') or spec.get('scope', 'fixed_unshaded_grid') not in (
                    'fixed_unshaded_grid', 'ground_sheds'):
                raise ValueError('Require a fixed PV-only design without a simultaneous grid export limit.')
        except ValueError as exc:
            result['issues'].append({'field': 'inverter_limit', 'message': str(exc)})
    if terms is not None:
        try:
            validate_settlement(terms)
        except ValueError as exc:
            result['issues'].append({'field': 'owner_settlement', 'message': str(exc)})
    if not wind and section is None and spec.get('inverter_limit') is None and terms is None:
        return True
    if (spec.get('zones') is not None or spec.get('variant_policy') == 'independent'
            or spec.get('scope') == 'stand_alone'):
        result['issues'].append({'field': 'scope', 'message': 'Physical checks require one grid-connected variant.'})
    if wind and spec.get('scope', 'fixed_unshaded_grid') == 'fixed_unshaded_grid' and not spec.get('subarrays'):
        message = 'Supply spec.subarrays with the installed string and MPPT counts per inverter.'
        if not house:
            message += (' Or reuse spec.network instead of automatic sizing. Keep the original inverter_id, '
                        'string ID, modules_per_string and MPPT for every circuit; replace the example ratings with signed limits.')
            result['network_example'] = {
                'zones': [{'id': 'A', 'strings': [{'id': 'S001', 'modules_per_string': 20, 'inverter_id': 'INV-01', 'mppt': 1}]}],
                'inverters': [{'id': 'INV-01', 'required': True}], 'mppt_max_operating_current_a': 36,
                'mppt_max_short_circuit_current_a': 46, 'rating_reference': 'Inverter datasheet, per MPPT'}
        result['issues'].append({'field': 'losses.wind_factor', 'message': message})
        result['wind_thermal_check'] = {'status': 'unverified', 'native_coefficients': 'not_written',
                                        'wind_source': 'not_checked', 'temperature_law': 'not_checked'}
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


def _stored_limit(store, project, variant):
    if not project or not variant or not isinstance(getattr(store, 'workspace', None), Path):
        return None
    native = store.inspect_parameters(project, variant, include_topology=True)
    return native_inverter_limit(native, store.components)


def _settlement(record, csv_path, year, loading):
    terms = record.get('owner_settlement')
    if terms is None:
        if loading and 'owner_settlement_check' in record:
            raise ValueError('Missing owner settlement terms')
        return
    expected = (record.get('metrics') or {}).get('sha256') or (record.get('result_files') or {}).get('csv')
    check = audit_settlement(csv_path, year, terms, expected)
    if loading:
        if (check != record.get('owner_settlement_check') or record.get('status') != 'needs_review'
                or not all(record.get(key) is True for key in ('recommendation_withheld', 'construction_withheld', 'quotation_withheld'))):
            raise ValueError('Owner settlement comparison or review decision differs from the recorded run')
        return
    record['owner_settlement_check'] = check
    _hold(record, check)


def record_inverter_check(record, csv_path, year, *, limit=None, loading=False, store=None, project=None, variant=None):
    _settlement(record, csv_path, year, loading)
    if limit is None:
        limit = record.get('inverter_limit')
    if loading and 'inverter_terminal' in record:
        receipt = terminal_request(limit)
        verify_saved_limit(store, project, variant, receipt)
        if not receipt or receipt != record['inverter_terminal']:
            raise ValueError('Saved inverter terminal evidence differs from the documented control')
    derived = None
    if not loading or record.get('native_inverter_envelope') is not None:
        derived = _stored_limit(store, project, variant)
        if loading and derived != record['native_inverter_envelope']:
            raise ValueError('Stored inverter envelope differs from the bound equipment and circuit')
        if derived is not None and not loading:
            record['native_inverter_envelope'] = derived
    if limit is None and derived is None and record.get('owner_settlement') is None:
        if loading and 'inverter_output_check' in record:
            raise ValueError('Inverter output check is missing its documented limit')
        return
    check = _audit(csv_path, limit if limit is not None else derived, year)
    if derived and check['max_active_kw'] is not None and check['max_active_kw'] > derived['max_active_kw']:
        check = _audit(csv_path, derived, year)
        check['issues'].append('The declared maximum exceeds the source-backed inverter bank. Reconcile both limits.')
        if check['status'] == 'within_limit':
            check['status'] = 'unverified'
    expected = (record.get('metrics') or {}).get('sha256') or (record.get('result_files') or {}).get('csv')
    if expected and check['csv_sha256'] != expected:
        check['status'] = 'unverified'
        check['issues'].append('Inverter output does not match the recorded result hash.')
    if loading:
        if check != record.get('inverter_output_check') or (check['status'] != 'within_limit' and
                (record.get('status') != 'needs_review' or record.get('recommendation_withheld') is not True)):
            raise ValueError('Inverter output check differs from the bound hourly results or review decision')
        return
    if limit is not None:
        record['inverter_limit'] = limit
    record['inverter_output_check'] = check
    if check['status'] != 'within_limit':
        _hold(record, check)


def observe_design(spec, result, store, simulation, *, house=False):
    limit = spec.get('inverter_limit')
    section = spec.get('roof_section')
    losses = spec.get('losses') or {}
    csv_path = (simulation.get('artifacts') or {}).get('csv')
    if spec.get('owner_settlement') is not None:
        result['owner_settlement'] = spec['owner_settlement']
    if not csv_path and limit is None and section is None and losses.get('wind_factor') is None and 'owner_settlement' not in result:
        return
    year = simulation.get('simulated_year') or (simulation.get('metrics') or {}).get('year') or spec['year']
    project = spec['new_project']
    variant = simulation.get('working_variant') or simulation.get('variant') or spec.get('variant') or 'VC0'
    record_inverter_check(result, csv_path, year, limit=limit, store=store, project=project, variant=variant)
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

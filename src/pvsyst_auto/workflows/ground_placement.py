"""Resolve a single ground parcel into native-replayable geometry and locked string wiring."""
from __future__ import annotations

from copy import deepcopy
import math

from pvsyst_auto.engineering.component_limits import _resolve_loose_component
from pvsyst_auto.engineering.routed_network import resolve_routed_network
from pvsyst_auto.project.template import _resolve_pan_module_dimensions
from pvsyst_auto.workflows._placement_geometry import (
    coverage, drape, geometry_params, ground_layout, plan, site_inputs, trim_to_strings,
)
from pvsyst_auto.workflows._placement_inputs import GroundPlacement
from pvsyst_auto.workflows._placement_wiring import (
    bind_network, build_inventory, capacities, confirm_network, electrical_basis, electrical_options,
)


__all__ = ['GroundPlacement', 'resolve_placement']
_SCOPE = {'fixed': 'ground_sheds', 'tracker': 'ground_tracker'}


def _check_request(spec, request, options):
    if any(spec.get(key) is not None for key in ('ground_layout', 'subarrays', 'network', 'wiring', 'fixed_planes',
                                                 'capacity', 'electrical_design', 'zones', 'standalone')):
        raise ValueError('Ground placement requires single ownership of geometry, electrical capacity and network inputs')
    if (spec.get('purpose') == 'as_built' or spec.get('variant_policy', 'single') != 'single'
            or spec.get('scope') in ('stand_alone', 'ground_dome') or spec.get('shade_aware_mppt')):
        raise ValueError('Ground placement requires one grid-connected new design and one locked wiring network')
    if request.dc_routing and ((spec.get('losses') or {}).keys() & {'dc_wiring', 'dc_wiring_loss_pct'}
                               or (spec.get('loss_model') or {}).get('string_routes') or spec.get('routed_network')):
        raise ValueError('Placement DC routes overlap another DC cabling input')
    for key, value in (spec.get('auto_sizing') or {}).items():
        if value not in (None, False) and options.get(key) != value:
            raise ValueError(f'auto_sizing.{key} conflicts with placement electrical limits')
    target = spec.get('target_dc_kw')
    if target is not None and (type(target) not in (int, float) or not 0 < target <= 1e8):
        raise ValueError('target_dc_kw must be a finite positive project target')
    return target


def _selected_components(store, spec):
    paths = []
    for key, kind in (('module', 'PAN'), ('inverter', 'OND')):
        selector = spec.get(key) or {}
        name = selector.get('file_name')
        if not isinstance(name, str) or not name.strip() or selector.get('manufacturer') or selector.get('model'):
            raise ValueError(f'ground placement requires {key}.file_name for one readable {kind}')
        path, _, _ = _resolve_loose_component(store.components, kind, name)
        paths.append(path.name)
    pan, ond = paths
    dimensions = _resolve_pan_module_dimensions(store, pan)
    if not dimensions or not all(0.1 <= dimensions[key] <= 10 for key in ('width_m', 'length_m')):
        raise ValueError('Ground placement requires valid measured module width and height in the selected PAN')
    return pan, ond, dimensions


def _requested_orientation(spec, candidate):
    scope = spec.get('scope')
    if scope in _SCOPE.values() and scope != _SCOPE[candidate.kind]:
        raise ValueError(f'Candidate does not match explicit scope={scope}')
    if spec.get('tilt') is not None and spec['tilt'] != candidate.tilt_deg:
        raise ValueError('Candidate contradicts the explicit design tilt')
    azimuth = candidate.azimuth_deg if candidate.kind == 'fixed' else candidate.axis_azimuth_deg
    if spec.get('azimuth') is not None and spec['azimuth'] != azimuth:
        raise ValueError('Candidate contradicts the explicit design azimuth')
    return azimuth


def _candidate_geometry(spec, request, candidate, series, dimensions, equipment, target, site):
    polygon, surveyed_exclusions, terrain, mesh = site
    azimuth = _requested_orientation(spec, candidate)
    params, pitch, chord, cell_w = geometry_params(request, candidate, dimensions)
    seed_tables = plan(candidate, params, polygon, surveyed_exclusions, pitch, series)
    attempts = []
    for allocation in capacities(request, candidate, equipment, seed_tables, series, target)[:6]:
        count, units, load, dc_kw, ratio = allocation
        try:
            masks = trim_to_strings(seed_tables, candidate, params, cell_w, series, count)
            exclusions = [*surveyed_exclusions, *masks]
            if len(exclusions) > 128:
                raise ValueError('Native replay would require more than 128 exclusion polygons')
            tables = (plan(candidate, params, polygon, exclusions, pitch, series) if masks else seed_tables)
            if (sum(table['module_count'] for table in tables) != count * series
                    or any(table['module_count'] % series for table in tables)):
                raise ValueError('Native replay did not reproduce the exact whole-string table allocation')
            tables = drape(candidate, tables, request, polygon, exclusions, terrain, mesh)
        except ValueError as exc:
            attempts.append(dict(string_count=count, inverter_count=units, message=str(exc)))
            continue
        metrics = dict(candidate_id=candidate.id, kind=candidate.kind, modules_per_string=series,
                       pitch_m=pitch, tilt_deg=candidate.tilt_deg, azimuth_deg=azimuth, chord_width_m=chord,
                       row_gcr=chord / pitch, parcel_collector_ratio=coverage(polygon, tables),
                       table_count=len(tables), string_count=count, module_count=count * series,
                       inverter_count=units, strings_per_mppt=load, dc_kw=dc_kw, dc_ac_ratio=ratio,
                       target_gap_kw=None if target is None else dc_kw - target, trim_mask_count=len(masks),
                       geometry_attempts=attempts, status='geometry_ready')
        return metrics, allocation, tables, exclusions
    raise ValueError('No candidate capacity replays with exact native geometry: ' + str(attempts))


def _rank(metrics, target):
    return (abs(metrics['target_gap_kw']) if target is not None else -metrics['dc_kw'], metrics['inverter_count'],
            metrics['trim_mask_count'], abs(metrics['dc_ac_ratio'] - 1.1), metrics['candidate_id'].casefold(),
            metrics['modules_per_string'])


def _compile_candidate(store, spec, request, candidate, options, equipment, dimensions, pan, ond, site, entry):
    polygon, surveyed_exclusions, terrain, _ = site
    metrics, allocation, tables, exclusions = entry
    inventory = build_inventory(tables, candidate, dimensions, metrics['modules_per_string'], request)
    network, route = bind_network(inventory, request, polygon, surveyed_exclusions, equipment, allocation)
    scope = _SCOPE[candidate.kind]
    search = confirm_network(store, network, options, pan, ond, scope, metrics['dc_kw'])
    confirmed = search['recommended']
    if not math.isclose(confirmed['installed_dc_kw'], metrics['dc_kw'], abs_tol=0.0005 + 1e-9):
        raise ValueError('Resolved physical network changed the installed DC capacity')
    rows = confirmed['subarrays']
    native_ports = {(item['id'], port['mppt']): port['native_subarray_id']
                    for item in confirmed['mapping']['inverters'] for port in item['ports']}
    for port in inventory['ports']:
        port['native_subarray_id'] = native_ports[port['inverter_id'], port['mppt']]
    projected = None
    if route is not None:
        routing = resolve_routed_network(route, rows=rows, networks=[dict(search=search, pan=pan, ond=ond)])
        if not routing['completeness']['dc']['complete']:
            raise ValueError('Generated routed_network did not cover the selected physical DC network')
        projected = dict(dc_wiring=routing['dc_wiring'], known_dc_loss_w=routing['losses']['known_total_w'],
                         projection=routing['projection']['dc'])
    layout = ground_layout(request, candidate, polygon, exclusions, metrics['pitch_m'], metrics['chord_width_m'],
                           tables, terrain)
    result = deepcopy(spec)
    result.pop('placement')
    result.update(scope=scope, purpose='new_design', sizing_mode='strict', target_dc_kw=confirmed['installed_dc_kw'],
                  azimuth=metrics['azimuth_deg'], module={'file_name': pan}, inverter={'file_name': ond},
                  ground_layout=layout, network=network, auto_sizing=options)
    if candidate.kind == 'fixed':
        result['tilt'] = candidate.tilt_deg
    else:
        result.pop('tilt', None)
    return result, dict(inventory=inventory, routed_network=route, routed_dc_validation=projected,
                        native_subarrays=rows, physical_mapping=confirmed['mapping'], network_search=search['search'])


def resolve_placement(store, spec: dict) -> tuple[dict, dict]:
    """Return a ready native design input and placement evidence, or a structured blocked report."""
    if spec.get('placement') is None:
        return deepcopy(spec), {'status': 'not_requested'}
    request = GroundPlacement.model_validate(spec['placement'])
    options = electrical_options(request.electrical, request.target_tolerance_pct)
    target = _check_request(spec, request, options)
    site = site_inputs(request)
    report = dict(status='blocked', reference=request.reference, requested_dc_kw=target, candidates=[],
                  issues=[], selected=None, boundary_enu_m=site[0], declared_exclusion_count=len(site[1]))
    try:
        pan, ond, dimensions = _selected_components(store, spec)
        equipment, assumptions = electrical_basis(store, pan, ond, request.electrical, options)
    except (ValueError, OSError) as exc:
        report['issues'].append(dict(field='placement.electrical', message=str(exc)))
        return deepcopy(spec), report
    report.update(equipment=dict(pan=pan, ond=ond, module_width_m=dimensions['width_m'],
                                 module_length_m=dimensions['length_m'], module_kw=equipment['module_kw'],
                                 inverter_ac_kw=equipment['ac_kw'], mppts_per_inverter=equipment['ports']),
                  assumptions=assumptions, terrain=None if site[3] is None else site[3].summary(),
                  rank_basis='target_gap' if target is not None else 'installed_dc_capacity')
    feasible = []
    for candidate in request.candidates:
        for series in request.electrical.modules_per_string:
            try:
                entry = _candidate_geometry(spec, request, candidate, series, dimensions, equipment, target, site)
            except ValueError as exc:
                report['candidates'].append(dict(candidate_id=candidate.id, modules_per_string=series,
                                                 kind=candidate.kind, status='rejected', message=str(exc)))
                continue
            feasible.append((candidate, entry))
    feasible.sort(key=lambda pair: _rank(pair[1][0], target))
    for rank, (candidate, entry) in enumerate(feasible, 1):
        metrics = entry[0]
        metrics['rank'] = rank
        report['candidates'].append(metrics)
        if report['selected'] is not None:
            continue
        try:
            result, evidence = _compile_candidate(store, spec, request, candidate, options, equipment,
                                                  dimensions, pan, ond, site, entry)
        except ValueError as exc:
            metrics.update(status='rejected', message=str(exc))
            continue
        metrics['status'] = 'selected'
        report.update(status='ready', selected=metrics, **evidence)
    if report['selected'] is None:
        report['issues'].append(dict(field='placement', message='No candidate passed geometric and physical network checks'))
        return deepcopy(spec), report
    return result, report

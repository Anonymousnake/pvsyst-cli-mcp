"""Replay ground geometry through the same layout and terrain code used by VC0 synthesis."""
from __future__ import annotations

import math

from pvsyst_auto.scene.exclusions import point_in_polygon, polygon_area, validate_exclusion_zones
from pvsyst_auto.scene.reader import _rotate, plan_ground_polygon_layout, validate_site_polygon
from pvsyst_auto.scene.terrain import build_terrain_mesh, drape_shed_tables_on_terrain
from pvsyst_auto.scene.tracker_layout import drape_tracker_tables_on_terrain, plan_tracker_polygon_layout
from pvsyst_auto.workflows.report_layout import _table_corners_3d


def site_inputs(request):
    boundary = request.site_polygon
    if boundary is None:
        rectangle = request.rectangle
        x, y = rectangle.origin_m
        w, h = rectangle.width_m, rectangle.length_m
        boundary = [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
    polygon = [list(point) for point in validate_site_polygon(boundary)]
    exclusion = [*request.exclusion_zones, *request.roads]
    validate_exclusion_zones(exclusion)
    if any(max(axis) - min(axis) > 10_000 for axis in zip(*polygon)):
        raise ValueError('Placement site extent exceeds 10 km per axis')
    terrain, mesh = None, None
    if request.terrain:
        terrain = request.terrain.model_dump()
        if len({tuple(p[:2]) for p in terrain['points']}) != len(terrain['points']):
            raise ValueError('Terrain points must have unique XY locations')
        terrain.update(coordinate_system='local_m', drape_tables=True)
        mesh = build_terrain_mesh(terrain)
        hull = _convex_hull([point[:2] for point in mesh.vertices])
        if len(hull) < 3 or any(not point_in_polygon(x, y, hull) for x, y in polygon):
            raise ValueError('The terrain survey must cover every site vertex')
    return polygon, exclusion, terrain, mesh


def _convex_hull(points):
    points = sorted(set(map(tuple, points)))

    def half(ordered):
        out = []
        for point in ordered:
            while len(out) > 1:
                x, y = out[-1]
                px, py = out[-2]
                if (x - px) * (point[1] - py) - (y - py) * (point[0] - px) > 0:
                    break
                out.pop()
            out.append(point)
        return out

    return half(points)[:-1] + half(reversed(points))[:-1]


def geometry_params(request, candidate, dimensions):
    w, h = dimensions['width_m'], dimensions['length_m']
    cell_w, cell_h = (h, w) if candidate.module_orientation == 'landscape' else (w, h)
    chord = candidate.module_rows * cell_h + (candidate.module_rows - 1) * request.spacing_y_m
    pitch = candidate.pitch_m if candidate.pitch_m is not None else chord / candidate.gcr
    collector_projection = chord if candidate.kind == 'tracker' else chord * math.cos(math.radians(candidate.tilt_deg))
    if pitch <= collector_projection or pitch - collector_projection + 1e-9 < request.min_aisle_m:
        raise ValueError('Pitch cannot provide the declared clear inter-row aisle at reference position')
    if candidate.kind == 'tracker':
        rotation = max(abs(candidate.min_phi_deg), abs(candidate.max_phi_deg))
        if candidate.ground_clearance_m <= chord * math.sin(math.radians(rotation)) / 2:
            raise ValueError('Tracker axis clearance cannot cover the rotating chord on level ground')
    return dict(module_width_m=w, module_length_m=h, module_rows=candidate.module_rows,
                module_orientation=candidate.module_orientation, spacing_x_m=request.spacing_x_m,
                spacing_y_m=request.spacing_y_m, setback_m=request.setback_m,
                ground_clearance_m=candidate.ground_clearance_m, max_table_columns=candidate.max_table_columns), pitch, chord, cell_w


def plan(candidate, params, polygon, exclusion, pitch, series):
    extent = 2 * max(math.dist(a, b) for a in polygon for b in polygon)
    if extent / pitch > 10_000:
        raise ValueError('Candidate row count bound exceeds 10,000')
    col_step = min(params['module_width_m'], params['module_length_m']) + params['spacing_x_m']
    if extent / pitch * extent / col_step > 2_000_000:
        raise ValueError('Candidate exceeds the two-million-slot scan bound')
    if candidate.kind == 'tracker':
        result = plan_tracker_polygon_layout(polygon, axis_azimuth_deg=candidate.axis_azimuth_deg,
                                             pitch_ew_m=pitch, n_mod_serie=series, exclusion_zones=exclusion, **params)
    else:
        result = plan_ground_polygon_layout(polygon, tilt_deg=candidate.tilt_deg, azimuth_deg=candidate.azimuth_deg,
                                            pitch_m=pitch, exclusion_zones=exclusion, **params)
    if len(result['tables']) > 1000 or result['total_modules'] > 100_000:
        raise ValueError('Candidate exceeds 1,000 native tables or 100,000 module inventory records')
    return result['tables']


def trim_to_strings(tables, candidate, params, cell_w, series, string_count):
    """Use finite geometric exclusions so the native backend can regenerate the exact count."""
    quantum = series // math.gcd(series, candidate.module_rows)
    columns_left = string_count * series // candidate.module_rows
    masks = []
    tracker = candidate.kind == 'tracker'
    az = math.radians(candidate.axis_azimuth_deg if tracker else candidate.azimuth_deg)
    spacing = params['spacing_x_m']
    padding = min(spacing / 4, 0.005)
    for table in tables:
        n = table['module_columns']
        keep = min(columns_left, n - n % quantum)
        columns_left -= keep
        if keep == n:
            continue
        x, y = _rotate(*table['origin_m'][:2], az)
        if tracker:
            u0 = x - table['long_shed_m'] / 2
            u1 = x + table['long_shed_m'] / 2
            v1 = y + table['larg_shed_m'] / 2
            v0 = y - table['larg_shed_m'] / 2 + keep * (cell_w + spacing) - padding
        else:
            u1 = x + table['long_shed_m'] / 2
            u0 = x - table['long_shed_m'] / 2 + keep * (cell_w + spacing) - padding
            v1 = y
            v0 = y - table['larg_shed_m'] * math.cos(math.radians(candidate.tilt_deg))
        masks.append([list(_rotate(u, v, -az)) for u, v in
                      ((u0, v0 - padding), (u1 + padding, v0 - padding),
                       (u1 + padding, v1 + padding), (u0, v1 + padding))])
    if columns_left:
        raise ValueError('Whole-string table capacity is smaller than the electrical allocation')
    return masks


def drape(candidate, tables, request, polygon, exclusion, terrain, mesh):
    if mesh is None:
        return tables
    common = dict(ground_clearance_m=candidate.ground_clearance_m, follow_slope=terrain['follow_slope'])
    if candidate.kind == 'fixed':
        tables = drape_shed_tables_on_terrain(tables, mesh, max_base_slope_deg=terrain['max_base_slope_deg'],
                                             site_polygon=polygon, setback_m=request.setback_m,
                                             exclusion_zones=exclusion, **common)
    else:
        tables = drape_tracker_tables_on_terrain(tables, mesh, max_axis_tilt_deg=terrain['max_axis_tilt_deg'],
                                                **common)
    for table in tables:
        sweep = (table['long_shed_m'] / 2 * math.sin(math.radians(max(abs(candidate.min_phi_deg), abs(candidate.max_phi_deg))))
                 if candidate.kind == 'tracker' else 0)
        if (table.get('slope_exceeded') or table.get('ground_collision') or
                any(z - mesh.sample(x, y)[0] <= sweep + 1e-6 for x, y, z in _table_corners_3d(table))):
            raise ValueError(f'Terrain or panel sweep clearance fails on table {table["name"]}')
    return tables


def ground_layout(request, candidate, polygon, exclusion, pitch, chord, tables, terrain):
    result = dict(model_mode='3d', site_polygon=polygon, exclusion_zones=exclusion, pitch_m=pitch,
                  module_rows=candidate.module_rows, module_columns=max(table['module_columns'] for table in tables),
                  shed_count=len({table['row_index'] for table in tables}), module_orientation=candidate.module_orientation,
                  setback_m=request.setback_m, ground_clearance_m=candidate.ground_clearance_m,
                  spacing_x_m=request.spacing_x_m, spacing_y_m=request.spacing_y_m,
                  max_table_columns=candidate.max_table_columns, electrical_shading='linear')
    if terrain:
        result['terrain'] = terrain
    if candidate.kind == 'tracker':
        result.update(axis_azimuth_deg=candidate.axis_azimuth_deg, min_phi_deg=candidate.min_phi_deg,
                      max_phi_deg=candidate.max_phi_deg, backtracking=candidate.backtracking, collector_width_m=chord)
    return result


def coverage(polygon, tables):
    return sum(table['long_shed_m'] * table['larg_shed_m'] for table in tables) / polygon_area(polygon)

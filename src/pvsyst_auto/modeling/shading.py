"""Direct-beam ray casts in the PVsyst west/south/up coordinate frame."""

import calendar
from collections import Counter
from datetime import datetime, timezone
import math

from pvsyst_auto.domain import WeatherSeries
from pvsyst_auto.domain.values import finite_number, require


Point = tuple[float, float, float]
Triangle = tuple[Point, Point, Point]
Quad = tuple[Point, Point, Point, Point]
_SAMPLES = ((0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8))


def dot_product(left, right):
    return math.fsum(first * second for first, second in zip(left, right, strict=True))


def _point(point):
    require(type(point) is tuple and len(point) == 3, "provide immutable XYZ triples")
    vector = tuple(finite_number(component) for component in point)
    require(max(map(abs, vector)) <= 1e9, "use local metre coordinates")
    return vector


def _normal(first, second, third):
    along = tuple(end - start for start, end in zip(first, second))
    across = tuple(end - start for start, end in zip(first, third))
    cross = (along[1] * across[2] - along[2] * across[1],
             along[2] * across[0] - along[0] * across[2],
             along[0] * across[1] - along[1] * across[0])
    length = math.hypot(*cross)
    require(length > 1e-6, "degenerate scene face: supply distinct non-collinear vertices")
    return tuple(value / length for value in cross)


def _scene(tables, obstacles):
    require(type(tables) is tuple and tables, "supply at least one receiving table")
    require(type(obstacles) is tuple, "provide immutable obstacle triangles")
    normals = []
    seen = set()
    for quad in tables:
        require(type(quad) is tuple and len(quad) == 4, "table must be a quad")
        points = tuple(_point(point) for point in quad)
        key = frozenset(points)
        require(key not in seen, "duplicate receiving table")
        seen.add(key)
        normal = _normal(points[0], points[1], points[3])
        for index in range(4):
            turn = _normal(points[index - 2], points[index - 1], points[index])
            require(math.dist(turn, normal) < 1e-7, "provide a planar convex table in perimeter order")
        normals.append(tuple(-value for value in normal) if normal[2] < 0 else normal)
    for triangle in obstacles:
        require(type(triangle) is tuple and len(triangle) == 3, "obstacle must be a triangle")
        _normal(*map(_point, triangle))
    return normals


def _samples(quad, normal):
    for across, up in _SAMPLES:
        weights = ((1 - across) * (1 - up), across * (1 - up), across * up, (1 - across) * up)
        yield tuple(dot_product(axis, weights) + offset * 0.002 for axis, offset in zip(zip(*quad), normal))


def directional_shading(tables: tuple[Quad, ...], sun_directions: tuple[Point, ...], *,
                        obstacles: tuple[Triangle, ...]) -> tuple[float, ...]:
    """Fraction of five samples per table obstructed for each above-horizon beam direction."""
    normals = _scene(tables, obstacles)
    require(type(sun_directions) is tuple and sun_directions, "supply daylight sun directions")
    rays = []
    for direction in sun_directions:
        vector = _point(direction)
        length = math.hypot(*vector)
        require(length > 1e-12 and vector[2] / length > 1e-4, "degenerate or below-horizon ray")
        rays.append(tuple(component / length for component in vector))
    triangles = [(*triangle, -1) for triangle in obstacles]
    samples = []
    for identity, (quad, normal) in enumerate(zip(tables, normals)):
        triangles.append((quad[0], quad[1], quad[2], identity))
        triangles.append((quad[0], quad[2], quad[3], identity))
        samples.extend((point, identity) for point in _samples(quad, normal))
    from pvsyst_auto.native.kernel import raycast_bvh_shading_rs

    fractions = raycast_bvh_shading_rs(triangles, samples, rays)
    require(type(fractions) in (list, tuple) and len(fractions) == len(rays), "missing raycast results")
    require(all(0 <= finite_number(value) <= 1 for value in fractions), "invalid beam shading fraction")
    return tuple(fractions)


def _sun(hour, latitude):
    """Kernel midpoint convention, including equation of time, in the native scene frame."""
    day = hour // 24 + 1
    phase = math.tau * (day - 81) / 365
    declination = math.radians(23.45) * math.sin(math.tau * (284 + day) / 365)
    correction = 9.87 * math.sin(2 * phase) - 7.53 * math.cos(phase) - 1.5 * math.sin(phase)
    angle = math.radians((hour % 24 - 11.5) * 15 + 0.25 * correction)
    radial = math.cos(declination) * math.cos(angle)
    west = math.cos(declination) * math.sin(angle)
    south = math.sin(latitude) * radial - math.cos(latitude) * math.sin(declination)
    height = math.sin(latitude) * math.sin(declination) + math.cos(latitude) * radial
    return west, south, height


def _require_beam(weather, latitude_deg, normals):
    latitude = math.radians(latitude_deg)
    counts = Counter(normals)
    incident = 0.0
    for hour, (global_flux, diffuse) in enumerate(zip(weather.ghi_w_m2, weather.dhi_w_m2)):
        if global_flux <= 1 or global_flux == diffuse:
            continue
        direction = _sun(hour, latitude)
        if direction[2] <= 0.0175:
            continue
        direct = min(1200.0, (global_flux - diffuse) / direction[2])
        if direct <= 1:
            continue
        for normal, count in counts.items():
            incidence = dot_product(direction, normal)
            if incidence > 1e-4:
                incident += direct * incidence * count
                if incident > 1:
                    return
    raise ValueError("missing_coverage: no usable incident beam for annual shading")


def _check_weather(weather):
    require(type(weather) is WeatherSeries, "supply WeatherSeries")
    require(weather.cadence_seconds == 3600 and len(weather.timestamps_utc) == 8760,
            "missing_coverage: supply a complete 8760-hour year")
    try:
        start = datetime.fromtimestamp(weather.timestamps_utc[0], timezone.utc)
    except (OSError, OverflowError, ValueError) as error:
        raise ValueError("invalid UTC weather start") from error
    require(start == datetime(start.year, 1, 1, tzinfo=timezone.utc) and not calendar.isleap(start.year),
            "align a non-leap weather year to January 1 00:00 UTC")
    require(weather.dhi_w_m2 is not None, "missing_coverage: supply normalized DHI")
    require(all(diffuse <= global_flux for diffuse, global_flux in zip(weather.dhi_w_m2, weather.ghi_w_m2)),
            "inconsistent irradiance: DHI exceeds GHI")


def _annual_fraction(result, count):
    require(type(result) in (list, tuple) and len(result) == 3, "missing annual shading results")
    losses, profiles, overall = result
    for records in (losses, profiles):
        require(type(records) in (list, tuple) and len(records) == count, "missing annual shading results")
    require(all(0 <= finite_number(value) <= 100 for value in (*losses, overall)), "invalid annual shading")
    if count == 1:
        require(math.isclose(losses[0], overall), "inconsistent single-table shading")
    for profile in profiles:
        require(type(profile) in (list, tuple) and len(profile) == 24, "missing seasonal shading bins")
        require(all(0 <= finite_number(value) <= 1 for value in profile), "invalid seasonal shading profile")
    return overall / 100.0


def annual_shading(tables: tuple[Quad, ...], weather: WeatherSeries, *, latitude_deg: float,
                   obstacles: tuple[Triangle, ...]) -> float:
    """Return W1's incident-beam-weighted scene loss as a fraction, not a percentage."""
    require(-89 <= finite_number(latitude_deg) <= 89, "latitude_deg outside [-89, 89]")
    normals = _scene(tables, obstacles)
    _check_weather(weather)
    _require_beam(weather, latitude_deg, normals)
    from pvsyst_auto.native.kernel import raycast_scene_annual_shading_rs

    receivers = tuple((*quad, identity) for identity, quad in enumerate(tables))
    result = raycast_scene_annual_shading_rs(
        latitude_deg, weather.ghi_w_m2, weather.dhi_w_m2, receivers, obstacles, len(_SAMPLES), True,
    )
    return _annual_fraction(result, len(tables))

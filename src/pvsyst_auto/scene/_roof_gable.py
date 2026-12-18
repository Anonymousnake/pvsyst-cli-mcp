"""Validate two roof faces in their shared world-coordinate frame."""
from copy import deepcopy
from math import cos, hypot, radians, sin, tan

from .roof_geometry import extract_mesh_roof_surface, net_polygon_area_2d, triangulate_polygon_2d

_EPS = 1e-7


def _angle(a, b):
    return abs((a - b + 180) % 360 - 180)


def is_gable_plane_pair(planes: list[dict], cfg: dict) -> bool:
    return (len(planes) == 2 and cfg.get("mode", "roof_flat_tilted") == "roof_flush"
            and (cfg.get("gable_ridge_axis") is not None or
                 (_angle(planes[0]["az"], planes[1]["az"]) >= 179.5
                  and any(p["tilt"] > 0.5 for p in planes))))


def _coords(point, origin, unit):
    x, y = point[0] - origin[0], point[1] - origin[1]
    return x * unit[0] + y * unit[1], y * unit[0] - x * unit[1]


def _along(origin, unit, distance):
    return tuple(origin[k] + distance * unit[k] for k in (0, 1))


def _edges(poly):
    return zip(poly, poly[1:] + poly[:1])


def _ridge(first, second):
    pieces = []
    for a, b in _edges(first):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = hypot(dx, dy)
        if length < _EPS:
            continue
        unit = dx / length, dy / length
        for c, d in _edges(second):
            s, cy = _coords(c, a, unit)
            t, dy2 = _coords(d, a, unit)
            if max(abs(cy), abs(dy2)) > _EPS:
                continue
            lo, hi = max(0, min(s, t)), min(length, max(s, t))
            if hi - lo > _EPS:
                pieces.append((_along(a, unit, lo), _along(a, unit, hi)))
    if not pieces:
        raise ValueError("Gable faces need a shared ridge boundary")
    a, b = sorted(max(pieces, key=lambda pair: hypot(pair[1][0]-pair[0][0], pair[1][1]-pair[0][1])))
    length = hypot(b[0]-a[0], b[1]-a[1])
    unit = ((b[0]-a[0])/length, (b[1]-a[1])/length)
    intervals = []
    for c, d in pieces:
        s, cy = _coords(c, a, unit)
        t, dy = _coords(d, a, unit)
        if max(abs(cy), abs(dy)) > _EPS:
            raise ValueError("Non-collinear shared gable boundaries")
        intervals.append(sorted((s, t)))
    intervals.sort()
    lo, hi = intervals[0]
    for start, stop in intervals[1:]:
        if start > hi + _EPS:
            raise ValueError("Disconnected shared gable ridge")
        hi = max(hi, stop)
    if hi - lo < 0.5 - 1e-10:
        raise ValueError("Shared gable ridge must be at least 0.5 m long")
    axis = "x" if abs(unit[1]) <= 0.001 else "y" if abs(unit[0]) <= 0.001 else "angled"
    return _along(a, unit, lo), _along(a, unit, hi), axis, hi - lo


def _surface(p, start, end):
    name = "RoofSurface_" + p["name"]
    if p.get("mesh"):
        sheet = deepcopy(p["mesh"])
        sheet["name"] = name
    else:
        poly = p["poly"]
        az = radians(p["az"])
        # PVsyst azimuth is CW from South (-90=East, +90=West); upslope points opposite the ENU horizontal normal.
        ux, uy = sin(az), cos(az)
        offset = min(x * ux + y * uy for x, y in poly)
        slope = tan(radians(p["tilt"]))
        sheet = {"name": name, "vertices": [
            [x, y, p["roof"]["eave_height_m"] + (x*ux + y*uy - offset)*slope]
            for x, y in poly], "triangles": [list(t) for t in triangulate_polygon_2d(poly)]}
    from ._surface_topology import face_normal

    if any(face_normal(sheet["vertices"], face)[2] <= 0 for face in sheet["triangles"]):
        raise ValueError("Gable roof mesh contains a non-upward face")
    ctx = extract_mesh_roof_surface([sheet], roof_mesh_name=name)
    if abs(ctx["tilt_deg"]-p["tilt"]) > 0.5 or _angle(ctx["rotation_deg"], -p["az"]) > 0.5:
        raise ValueError("Gable surface orientation differs from declared slope")
    x0, y0, z0 = ctx["origin_3d"]
    nx, ny, nz = ctx["normal"]

    def z(x, y):
        return z0 - (nx*(x-x0) + ny*(y-y0))/nz

    heights = [v[2] for v in sheet["vertices"]]
    if any(abs(z(x, y)-v) > 1e-5 for x, y, v in sheet["vertices"]):
        raise ValueError("Non-planar gable roof mesh")
    zs = z(*start), z(*end)
    if max(heights) > min(zs) + 1e-5 or min(zs) <= min(heights) + _EPS:
        raise ValueError("Gable faces must rise toward the shared ridge, not form a valley")
    return sheet, zs


def prepare_gable_pair(planes: list[dict], cfg: dict) -> list[dict]:
    from ._roof_planes import slab_from_sheet

    if len(planes) != 2 or cfg.get("mode") != "roof_flush":
        raise ValueError("Gable requires two roof_flush planes")
    if any(not 0.5 < p["tilt"] <= 60 for p in planes):
        raise ValueError("Gable tilts must be above 0.5 and at most 60 degrees")
    if _angle(planes[0]["az"], planes[1]["az"]) < 179.5:
        raise ValueError("Gable roof azimuths must be opposite")
    first, second = (p["poly"] for p in planes)
    if net_polygon_area_2d(first, []) - net_polygon_area_2d(first, [second]) >= 1e-6:
        raise ValueError("Gable roof footprints overlap")
    start, end, axis, length = _ridge(first, second)
    if cfg.get("gable_ridge_axis") not in (None, axis):
        raise ValueError("gable_ridge_axis does not match the shared ridge")
    surfaces = [_surface(p, start, end) for p in planes]
    heights = [zs for _, zs in surfaces]
    if any(abs(a-b) > 0.05 + 1e-10 for a, b in zip(*heights)):
        raise ValueError("Gable ridge heights differ by more than 0.05 m")
    ridge = dict(axis=axis, start_xy=list(start), end_xy=list(end),
                 ridge_z_m=round(sum(map(sum, heights))/4, 4), length_m=round(length, 4))
    for p, (sheet, _) in zip(planes, surfaces):
        p.update(gable=True, gable_ridge=deepcopy(ridge), gable_surface_mesh=sheet,
                 gable_slab_mesh=slab_from_sheet(sheet, "RoofSlab_" + p["name"]))
    return planes

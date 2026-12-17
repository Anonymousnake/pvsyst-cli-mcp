"""Oriented plane boundaries common to authored scenes and native mesh comparison."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from itertools import product

COORD_TOL = 2e-5
NORMAL_TOL = 1e-7

_MESSAGES = {
    "branching_boundary": "Surface boundaries must form disjoint oriented loops",
    "repeated_oriented_edge": "Coincident or repeated oriented surface boundaries",
    "open_boundary": "Surface boundary is not a closed polygon",
    "degenerate_face": "Native polygon is degenerate",
    "non_planar_face": "Native polygon is not planar at the comparison precision",
    "collapsed_boundary": "Surface boundary collapsed at the comparison precision",
    "ambiguous_coincident_planes": "Coincident source planes cannot be identified uniquely",
}


class SceneValidationError(ValueError):
    """A single failed surface check, in the caller's coordinate/index space."""

    def __init__(self, *, object_name: str, source_path: str, reason: str,
                 face_indices: tuple[int, ...], bad_edges: list[dict]):
        self.object_name = object_name
        self.source_path = source_path
        self.reason = reason
        self.face_indices = face_indices
        self.bad_edges = bad_edges
        label = " ".join(filter(None, (source_path, object_name)))
        super().__init__(f"{label}: {reason}: {_MESSAGES[reason]}" if label else _MESSAGES[reason])

    def to_dict(self) -> dict:
        return {"object_name": self.object_name, "source_path": self.source_path, "reason": self.reason,
                "face_indices": list(self.face_indices), "bad_edges": self.bad_edges}


def _sub(a, b):
    return [a[i] - b[i] for i in range(3)]


def _dot(a, b):
    value = sum(a[i] * b[i] for i in range(3))
    if not math.isfinite(value):
        raise ValueError("Derived geometry is not finite")
    return value


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def face_normal(points, face):
    normal, origin = [0.0, 0.0, 0.0], points[face[0]]
    for start, end in zip(face, face[1:] + face[:1]):
        cross = _cross(_sub(points[start], origin), _sub(points[end], origin))
        for axis in range(3):
            normal[axis] += cross[axis]
    length = math.hypot(*normal)
    if not math.isfinite(length) or length == 0:
        raise ValueError(_MESSAGES["degenerate_face"])
    return [v / length for v in normal]


class _Source:
    """Keep face corners, not just one representative per welded vertex."""

    def __init__(self, points, faces, original_indices, object_name, source_path):
        self.points, self.faces = points, faces
        self.indices = original_indices
        self.name, self.path = object_name, source_path

    def error(self, reason, corners=(), *, face_indices=()):
        affected, edges = set(face_indices), {}
        for fi, k in corners:
            face = self.faces[fi]
            affected.add(fi)
            a, b = face[k], face[(k + 1) % len(face)]
            if self.indices is None:
                pair = (a, b)
            elif isinstance(self.indices[0], (list, tuple)):
                row = self.indices[fi]
                pair = (row[k], row[(k + 1) % len(row)])
            else:
                pair = (self.indices[a], self.indices[b])
            if pair not in edges:
                edges[pair] = {"vertices": list(pair), "coords": [list(self.points[a]), list(self.points[b])],
                               "face_indices": []}
            owners = edges[pair]["face_indices"]
            if not owners or owners[-1] != fi:
                owners.append(fi)
        return SceneValidationError(object_name=self.name, source_path=self.path, reason=reason,
                                    face_indices=tuple(sorted(affected)), bad_edges=list(edges.values()))

    def face_error(self, reason, fi):
        return self.error(reason, ((fi, k) for k in range(len(self.faces[fi]))), face_indices=(fi,))


def _plane_for(points, face, planes, buckets, source, fi):
    try:
        normal = face_normal(points, face)
        distance = _dot(normal, points[face[0]])
        planar = all(abs(_dot(normal, points[v]) - distance) <= COORD_TOL for v in face)
        cell = tuple(math.floor(v / NORMAL_TOL) for v in normal) + (math.floor(distance / COORD_TOL),)
    except (ValueError, OverflowError) as exc:
        raise source.face_error("degenerate_face", fi) from exc
    if not planar:
        raise source.face_error("non_planar_face", fi)
    nearby = (i for shift in product((-1, 0, 1), repeat=4)
              for i in buckets.get(tuple(cell[ax] + shift[ax] for ax in range(4)), ()))
    matches = [i for i in nearby for other, offset in [planes[i]]
               if max(abs(normal[ax] - other[ax]) for ax in range(3)) <= NORMAL_TOL
               and all(abs(_dot(other, points[v]) - offset) <= COORD_TOL for v in face)]
    if len(matches) > 1:
        raise source.face_error("ambiguous_coincident_planes", fi)
    if matches:
        return matches[0]
    plane = len(planes)
    planes.append((normal, distance))
    buckets.setdefault(cell, []).append(plane)
    return plane


def _boundary_loops(points, boundary, source):
    """A boundary maps each surviving directed edge to its original face corner."""
    outgoing = Counter(a for a, _ in boundary)
    incoming = Counter(b for _, b in boundary)
    branches = {v for v, n in outgoing.items() if n > 1} | {v for v, n in incoming.items() if n > 1}
    if branches:
        raise source.error("branching_boundary", (owner for (a, b), owner in boundary.items()
                                                  if a in branches or b in branches))
    following = dict(boundary.keys())
    loops = []
    while following:
        start = vertex = next(iter(following))
        loop = []
        while vertex in following:
            loop.append(vertex)
            vertex = following.pop(vertex)
        if vertex != start or len(loop) < 3:
            path = loop + [vertex]
            raise source.error("open_boundary", (boundary[e] for e in zip(path, path[1:])))
        original = loop
        while len(loop) > 3:
            simplified = []
            for idx, v in enumerate(loop):
                a = _sub(points[v], points[loop[idx - 1]])
                b = _sub(points[loop[(idx + 1) % len(loop)]], points[v])
                if not (_dot(a, b) >= 0 and math.hypot(*_cross(a, b)) <= COORD_TOL * (math.hypot(*a) + math.hypot(*b))):
                    simplified.append(v)
            if len(simplified) == len(loop):
                break
            if len(simplified) < 3:
                edges = zip(original, original[1:] + original[:1])
                raise source.error("collapsed_boundary", (boundary[e] for e in edges))
            loop = simplified
        pivot = loop.index(min(loop))
        loops.append(tuple(loop[pivot:] + loop[:pivot]))
    return tuple(sorted(loops))


def surface_loops(points, faces, planes, plane_buckets, *, original_indices=None,
                  object_name="", source_path="") -> dict:
    """Compare oriented coplanar patches, not watertight solids.

    A caller that remaps indices can supply either an index per point or the
    original face rows. The latter keeps distinct coincident corners traceable.
    Shared plane buckets belong only to the two sides of a mesh comparison.
    """
    faces = list(faces)
    source = _Source(points, faces, original_indices, object_name, source_path)
    representatives = {}
    canonical = []
    for i, point in enumerate(points):
        if not (isinstance(point, (tuple, list)) and len(point) == 3
                and all(type(x) in (int, float) and math.isfinite(x) for x in point)):
            raise source.error("degenerate_face", face_indices=(fi for fi, f in enumerate(faces) if i in f))
        canonical.append(representatives.setdefault(tuple(point), i))
    directed = defaultdict(list)
    repeats = []
    for fi, row in enumerate(faces):
        if not isinstance(row, (tuple, list)) or any(type(v) is not int or not 0 <= v < len(points) for v in row):
            raise source.error("degenerate_face", face_indices=(fi,))
        face = [canonical[i] for i in row]
        if len(face) < 3 or len(set(face)) != len(face):
            raise source.face_error("degenerate_face", fi)
        plane = _plane_for(points, face, planes, plane_buckets, source, fi)
        normal, _ = planes[plane]
        for k, edge in enumerate(zip(face, face[1:] + face[:1])):
            owners = directed[edge]
            # A flipped triangle has a distinct *signed* plane. Its same-way
            # seam must still fail, but an angled adjacent patch is unrelated.
            for previous, other_fi, other_k in owners:
                other, offset = planes[previous]
                if (plane == previous or
                        (max(abs(normal[ax] + other[ax]) for ax in range(3)) <= NORMAL_TOL
                         and all(abs(_dot(other, points[v]) - offset) <= COORD_TOL for v in face))):
                    repeats.extend(((other_fi, other_k), (fi, k)))
                    break
            owners.append((plane, fi, k))
    if repeats:
        raise source.error("repeated_oriented_edge", sorted(set(repeats)))

    # Only cancel reverse edges on the same oriented plane. Check multiplicity
    # above before any reverse pair can mask a third face sharing the edge.
    boundaries = defaultdict(dict)
    for (a, b), owners in directed.items():
        reverse = directed.get((b, a), ())
        for plane, fi, k in owners:
            boundary = boundaries[plane]
            if not any(other == plane for other, _, _ in reverse):
                boundary[a, b] = (fi, k)
    return {plane: _boundary_loops(points, boundary, source) for plane, boundary in boundaries.items()}


def validate_scene_surfaces(house: dict | None, obstacles: list[dict] | None = None) -> dict:
    """Check each supplied mesh independently, preserving the caller's object order."""
    validated = []

    def check(mesh, path):
        name = str(mesh.get("name", "")) if isinstance(mesh, dict) else ""
        vertices = mesh.get("vertices") if isinstance(mesh, dict) else None
        faces = mesh.get("triangles", mesh.get("faces")) if isinstance(mesh, dict) else None
        if not isinstance(vertices, (list, tuple)) or not isinstance(faces, (list, tuple)) or not faces:
            raise SceneValidationError(object_name=name, source_path=path, reason="degenerate_face",
                                       face_indices=(), bad_edges=[])
        surface_loops(vertices, faces, [], {}, object_name=name, source_path=path)
        validated.append(name)

    if house is not None and house.get("kind") == "mesh":
        for i, mesh in enumerate(house.get("meshes", ())):
            check(mesh, f"house.meshes[{i}]")
    for i, obstacle in enumerate(obstacles or ()):
        if obstacle.get("kind") == "mesh" or ("vertices" in obstacle and
                                              ("triangles" in obstacle or "faces" in obstacle)):
            check(obstacle, f"obstacles[{i}]")
    return {"validated_mesh_count": len(validated), "validated_objects": validated}

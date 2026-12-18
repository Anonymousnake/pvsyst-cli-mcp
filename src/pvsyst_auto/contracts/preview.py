"""Unified high-fidelity 3D preview payload contracts shared by layout, HTML preview, and handover."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


PREVIEW_SCENE_SCHEMA_VERSION = "v0.78"


@dataclass(frozen=True)
class PreviewMeshObstacle:
    """Lossless 3D obstacle representation preserving mesh triangles or explicit geometric primitives."""

    name: str
    kind: str  # "mesh" | "building" | "wall" | "tree" | "box"
    vertices: tuple[tuple[float, float, float], ...] = ()
    triangles: tuple[tuple[int, int, int], ...] = ()
    origin_m: tuple[float, float, float] | None = None
    dimensions_m: tuple[float, float, float] | None = None
    rotation_deg: float = 0.0
    bbox: tuple[float, float, float, float, float, float] | None = None
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind}
        if self.vertices and self.triangles:
            out["vertices"] = [list(v) for v in self.vertices]
            out["triangles"] = [list(t) for t in self.triangles]
        if self.origin_m is not None:
            out["origin_m"] = list(self.origin_m)
        if self.dimensions_m is not None:
            out["dimensions_m"] = list(self.dimensions_m)
        if self.rotation_deg:
            out["rotation_deg"] = self.rotation_deg
        if self.bbox is not None:
            out["bbox"] = list(self.bbox)
        if self.meta:
            out["meta"] = dict(self.meta)
        return out


@dataclass(frozen=True)
class PreviewCoordinateAudit:
    """Coordinate-frame provenance and true-north compass orientation for 2D/3D previews."""

    input_frame: str
    scene_frame: str
    north_azimuth_deg: float = 0.0
    applied_azimuth_deg: float | None = None
    rotation_center_xy: tuple[float, float] | None = None
    true_north_vector_xy: tuple[float, float] = (0.0, 1.0)
    source: str = "inferred"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.rotation_center_xy is not None:
            data["rotation_center_xy"] = list(self.rotation_center_xy)
        data["true_north_vector_xy"] = list(self.true_north_vector_xy)
        return data


@dataclass(frozen=True)
class PreviewStringAssignment:
    """Verified or planned per-table string membership surfaced in interactive previews."""

    table_name: str
    subarray_id: int
    string_ids: tuple[int, ...] = ()
    module_count: int = 0
    verified: bool = False
    has_contact: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_name": self.table_name,
            "subarray_id": self.subarray_id,
            "string_ids": list(self.string_ids),
            "module_count": self.module_count,
            "verified": self.verified,
            "has_contact": self.has_contact,
        }


@dataclass(frozen=True)
class PreviewScenePayload:
    """Normalized high-fidelity 3D scene payload consumed by interactive WebGL/Canvas and Plotly renderers."""

    site_polygon: tuple[tuple[float, float], ...] = ()
    exclusion_zones: tuple[tuple[tuple[float, float], ...], ...] = ()
    tables: tuple[dict[str, Any], ...] = ()
    obstacles: tuple[PreviewMeshObstacle, ...] = ()
    roof_meshes: tuple[PreviewMeshObstacle, ...] = ()
    coordinate_audit: PreviewCoordinateAudit | None = None
    string_assignments: tuple[PreviewStringAssignment, ...] = ()
    collisions: tuple[dict[str, Any], ...] = ()
    house_run_manifest: str | None = None
    schema_version: str = PREVIEW_SCENE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "site_polygon": [list(pt) for pt in self.site_polygon],
            "exclusion_zones": [[list(pt) for pt in poly] for poly in self.exclusion_zones],
            "tables": list(self.tables),
            "obstacles": [obs.to_dict() for obs in self.obstacles],
            "roof_meshes": [mesh.to_dict() for mesh in self.roof_meshes],
            "coordinate_audit": self.coordinate_audit.to_dict() if self.coordinate_audit is not None else None,
            "string_assignments": [sa.to_dict() for sa in self.string_assignments],
            "collisions": list(self.collisions),
            "house_run_manifest": self.house_run_manifest,
        }

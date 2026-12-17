"""Typed multi-component asset inventory contract for house workflows and handover."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

HOUSE_ASSET_MANIFEST_VERSION = 2


def normalize_asset_key(kind: str, filename: str, library: str = "workspace") -> tuple[str, str, str]:
    """Return a canonical case-normalized identity tuple (kind, filename_lower, library)."""
    norm_kind = str(kind or "").strip().upper()
    norm_name = str(filename or "").strip().casefold()
    norm_lib = str(library or "workspace").strip().lower()
    return (norm_kind, norm_name, norm_lib)


@dataclass(frozen=True)
class HouseComponentAsset:
    """One resolved PAN/OND (or auxiliary) component referenced by a house variant."""

    kind: str
    filename: str
    library: str = "workspace"
    sha256: str | None = None
    source_path: str | None = None
    subarray_indices: tuple[int, ...] = ()
    database_dependency: bool = False

    def key(self) -> tuple[str, str, str]:
        return normalize_asset_key(self.kind, self.filename, self.library)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["subarray_indices"] = list(self.subarray_indices)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> HouseComponentAsset:
        return cls(
            kind=str(raw.get("kind") or "").strip().upper(),
            filename=str(raw.get("filename") or "").strip(),
            library=str(raw.get("library") or "workspace").strip().lower(),
            sha256=str(raw["sha256"]) if raw.get("sha256") else None,
            source_path=str(raw["source_path"]) if raw.get("source_path") else None,
            subarray_indices=tuple(int(i) for i in (raw.get("subarray_indices") or ())),
            database_dependency=bool(raw.get("database_dependency", False)),
        )


@dataclass(frozen=True)
class HouseAssetInventory:
    """Ordered, deduplicated component inventory persisted in house manifests and checkpoints.

    Separates fingerprinted workspace/loose assets from genuine database dependencies.
    Preserves backward compatibility with legacy singular ``pan`` / ``ond`` entries
    without fabricating retrospective hashes for legacy heterogeneous runs.
    """

    manifest_version: int = HOUSE_ASSET_MANIFEST_VERSION
    assets: tuple[HouseComponentAsset, ...] = ()
    database_dependencies: tuple[HouseComponentAsset, ...] = ()
    legacy_single_asset_compat: bool = False
    retrospective_evidence_incomplete: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def by_kind(self, kind: str) -> tuple[HouseComponentAsset, ...]:
        target = str(kind or "").strip().upper()
        return tuple(a for a in self.assets if a.kind == target)

    def to_manifest_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "manifest_version": self.manifest_version,
            "assets": [a.to_dict() for a in self.assets],
            "database_dependencies": [a.to_dict() for a in self.database_dependencies],
        }
        if self.legacy_single_asset_compat:
            out["legacy_single_asset_compat"] = True
        if self.retrospective_evidence_incomplete:
            out["retrospective_evidence_incomplete"] = True
        if self.warnings:
            out["warnings"] = list(self.warnings)
        return out

    @classmethod
    def from_manifest_dict(cls, raw: dict[str, Any] | None) -> HouseAssetInventory:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            manifest_version=int(raw.get("manifest_version") or HOUSE_ASSET_MANIFEST_VERSION),
            assets=tuple(
                HouseComponentAsset.from_dict(item)
                for item in (raw.get("assets") or ())
                if isinstance(item, dict) and item.get("filename")
            ),
            database_dependencies=tuple(
                HouseComponentAsset.from_dict(item)
                for item in (raw.get("database_dependencies") or ())
                if isinstance(item, dict) and item.get("filename")
            ),
            legacy_single_asset_compat=bool(raw.get("legacy_single_asset_compat", False)),
            retrospective_evidence_incomplete=bool(raw.get("retrospective_evidence_incomplete", False)),
            warnings=tuple(str(w) for w in (raw.get("warnings") or ())),
        )

"""Frozen contracts for multi-zone / sharded engineering delivery indexing and reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ShardEntry:
    """One executed shard (zone/sub-project) entry inside a sharded engineering delivery archive."""

    project: str
    variant: str | None
    zone_name: str | None = None
    orientation_count: int | None = None
    module_count: int | None = None
    installed_dc_kw: float | None = None
    annual_e_grid_kwh: float | None = None
    design_digest: str | None = None
    csv_member: str | None = None
    summary_member: str | None = None
    preview_member: str | None = None
    dxf_member: str | None = None
    sld_member: str | None = None
    status: str = "completed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "variant": self.variant,
            "zone_name": self.zone_name,
            "orientation_count": self.orientation_count,
            "module_count": self.module_count,
            "installed_dc_kw": self.installed_dc_kw,
            "annual_e_grid_kwh": self.annual_e_grid_kwh,
            "design_digest": self.design_digest,
            "csv_member": self.csv_member,
            "summary_member": self.summary_member,
            "preview_member": self.preview_member,
            "dxf_member": self.dxf_member,
            "sld_member": self.sld_member,
            "status": self.status,
        }


@dataclass(frozen=True)
class ShardDeliveryIndex:
    """Top-level multi-shard index & capacity reconciliation record (`shards/index.json`)."""

    project: str
    shard_count: int
    total_modules: int | None
    total_installed_dc_kw: float | None
    total_annual_e_grid_kwh: float | None
    reconciled: bool
    reconciliation_notes: tuple[str, ...] = ()
    shards: tuple[ShardEntry, ...] = ()
    schema: str = "pvsyst.shard_delivery_index.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "project": self.project,
            "shard_count": self.shard_count,
            "total_modules": self.total_modules,
            "total_installed_dc_kw": self.total_installed_dc_kw,
            "total_annual_e_grid_kwh": self.total_annual_e_grid_kwh,
            "reconciled": self.reconciled,
            "reconciliation_notes": list(self.reconciliation_notes),
            "shards": [s.to_dict() for s in self.shards],
        }

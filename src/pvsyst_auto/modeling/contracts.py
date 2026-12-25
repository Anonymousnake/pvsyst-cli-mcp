"""Internal PV design contracts and deterministic SHA-256 design fingerprinting."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any

SOLVER_VERSION = "0.101.0"
COMPILER_VERSION = "pvsyst_8.1.7_v1"


def sha256_file_bytes(path: Path | str | None) -> str | None:
    """Return hex SHA-256 of raw file bytes, or None if unavailable."""
    if path is None:
        return None
    try:
        p = Path(path)
        if not p.is_file():
            return None
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


@dataclass(frozen=True)
class OrientationReconciliation:
    """Per-orientation slot, installation, wiring, and area balance."""

    orientation_id: int
    label: str
    tilt_deg: float
    azimuth_deg: float
    table_count: int
    available_slots: int
    installed_modules: int
    wired_modules: int
    unwired_slots: int
    unwired_reason: str | None
    recommended_string_length: int | None
    recommended_strings: int
    collector_area_m2: float
    electrical_area_m2: float
    max_dc_kw: float
    wired_dc_kw: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PhysicalInverter:
    """One physical inverter (or homogeneous group of identical inverters) counted once for AC power."""

    inverter_id: str
    ond_name: str
    unit_count: int
    unit_pnom_ac_kw: float
    total_pnom_ac_kw: float
    mppt_per_unit: int
    available_mppt_total: int
    used_mppt_total: int | None
    used_mppt_per_unit: int | None
    shared_across_subarrays: bool
    power_sharing_group_id: int
    subarray_indices: tuple[int, ...]
    orientations: tuple[int, ...]
    wired_modules: int
    wired_dc_kw: float
    dc_ac_ratio: float

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["subarray_indices"] = list(self.subarray_indices)
        d["orientations"] = list(self.orientations)
        return d


@dataclass(frozen=True)
class DesignIntent:
    """Normalized engineering intent captured before electrical/3D resolution."""

    source: str  # "pvc" | "regular"
    scope: str
    sizing_mode: str
    slot_policy: str  # "auto" | "locked" | "allow_empty_slots"
    pan_name: str
    ond_name: str
    target_dc_kw: float | None
    pvc_name: str | None = None
    pvc_subset: str | None = None
    pvc_orientation_tolerance_deg: float | None = None
    pvc_coordinate_system: str | None = None
    locked_dimensions: dict[str, int] = field(default_factory=dict)
    explicit_subarrays: tuple[dict[str, Any], ...] | None = None
    limits: dict[str, Any] = field(default_factory=dict)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "scope": self.scope,
            "sizing_mode": self.sizing_mode,
            "slot_policy": self.slot_policy,
            "pan_name": self.pan_name,
            "ond_name": self.ond_name,
            "target_dc_kw": round(float(self.target_dc_kw), 4) if self.target_dc_kw is not None else None,
            "pvc_name": self.pvc_name,
            "pvc_subset": self.pvc_subset,
            "pvc_orientation_tolerance_deg": (
                round(float(self.pvc_orientation_tolerance_deg), 4)
                if self.pvc_orientation_tolerance_deg is not None
                else None
            ),
            "pvc_coordinate_system": self.pvc_coordinate_system,
            "locked_dimensions": dict(sorted(self.locked_dimensions.items())),
            "explicit_subarrays": list(self.explicit_subarrays) if self.explicit_subarrays is not None else None,
            "limits": dict(sorted(self.limits.items())),
        }


@dataclass(frozen=True)
class SolvedDesign:
    """Single source of truth for resolved PV geometry, wiring, and physical inverter assignments."""

    design_digest: str
    intent: DesignIntent
    field_type: str
    module_area_m2: float
    module_pnom_w: float
    inverter_pnom_ac_kw: float
    mppt_per_inverter: int
    orientations: tuple[OrientationReconciliation, ...]
    physical_inverters: tuple[PhysicalInverter, ...]
    subarrays: tuple[dict[str, Any], ...]
    capacity_plan: dict[str, Any]
    resolved_layout: dict[str, Any]
    string_window: dict[str, int]
    assumptions: tuple[str, ...]
    preview_scene: dict[str, Any] = field(default_factory=dict)
    file_hashes: dict[str, str] = field(default_factory=dict)

    @property
    def total_available_slots(self) -> int:
        return sum(o.available_slots for o in self.orientations)

    @property
    def total_installed_modules(self) -> int:
        return sum(o.installed_modules for o in self.orientations)

    @property
    def total_wired_modules(self) -> int:
        return sum(o.wired_modules for o in self.orientations)

    @property
    def total_unwired_slots(self) -> int:
        return sum(o.unwired_slots for o in self.orientations)

    @property
    def total_physical_inverters(self) -> int:
        return sum(inv.unit_count for inv in self.physical_inverters)

    @property
    def total_ac_kw(self) -> float:
        return round(sum(inv.total_pnom_ac_kw for inv in self.physical_inverters), 4)

    def summary_dict(self) -> dict[str, Any]:
        """Compact, plain-language summary attached to MCP tool responses."""
        return {
            "design_digest": self.design_digest,
            "source": self.intent.source,
            "scope": self.intent.scope,
            "slot_policy": self.intent.slot_policy,
            "available_slots": self.total_available_slots,
            "installed_modules": self.total_installed_modules,
            "wired_modules": self.total_wired_modules,
            "unwired_slots": self.total_unwired_slots,
            "wired_dc_kw": round(self.total_wired_modules * self.module_pnom_w / 1000.0, 3),
            "physical_inverter_count": self.total_physical_inverters,
            "installed_ac_kw": self.total_ac_kw,
            "dc_ac_ratio": round(
                (self.total_wired_modules * self.module_pnom_w / 1000.0) / max(0.001, self.total_ac_kw),
                4,
            ),
            "resolved_layout": dict(self.resolved_layout),
            "orientations": [o.to_dict() for o in self.orientations],
            "physical_inverters": [inv.to_dict() for inv in self.physical_inverters],
        }


@dataclass(frozen=True)
class BackendPlan:
    """Backend projection status (exact / approximate / unsupported) for PVsyst 8.1.7, preview, and BOM."""

    design_digest: str
    backend: str
    compiler_version: str
    fidelity: str  # "exact" | "approximate" | "unsupported"
    subarrays: tuple[dict[str, Any], ...]
    ground_layout_overrides: dict[str, Any]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "design_digest": self.design_digest,
            "backend": self.backend,
            "compiler_version": self.compiler_version,
            "fidelity": self.fidelity,
            "subarray_count": len(self.subarrays),
            "ground_layout_overrides": dict(self.ground_layout_overrides),
            "notes": list(self.notes),
        }


def compute_design_digest(
    *,
    intent: DesignIntent,
    file_hashes: dict[str, str],
    orientations: list[OrientationReconciliation],
    subarrays: list[dict[str, Any]],
    resolved_layout: dict[str, Any],
    solver_version: str = SOLVER_VERSION,
    compiler_version: str = COMPILER_VERSION,
) -> str:
    """Compute a deterministic SHA-256 digest over intent, raw input files, and solved design."""
    envelope = {
        "schema": 1,
        "solver_version": solver_version,
        "compiler_version": compiler_version,
        "intent": intent.to_canonical_dict(),
        "file_hashes": dict(sorted((k, v) for k, v in file_hashes.items() if v)),
        "resolved_layout": dict(sorted(resolved_layout.items())),
        "orientations": [o.to_dict() for o in sorted(orientations, key=lambda x: x.orientation_id)],
        "subarrays": subarrays,
    }
    raw = json.dumps(envelope, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()

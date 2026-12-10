"""Unified internal PV modeling contracts, electrical solver, and PVsyst backend reconciliation."""
from __future__ import annotations

from pvsyst_auto.modeling.contracts import (
    BackendPlan,
    DesignIntent,
    OrientationReconciliation,
    PhysicalInverter,
    SolvedDesign,
    compute_design_digest,
    sha256_file_bytes,
)
from pvsyst_auto.modeling.diagnostics import (
    BACKEND_UNSUPPORTED,
    CLI_UNVERIFIED_WARNING,
    PHYSICAL_INFEASIBLE,
    ModelingDiagnostic,
)
from pvsyst_auto.modeling.resolve import (
    resolve_ground_design,
    verify_expected_design_digest,
)

__all__ = [
    "BACKEND_UNSUPPORTED",
    "BackendPlan",
    "CLI_UNVERIFIED_WARNING",
    "DesignIntent",
    "ModelingDiagnostic",
    "OrientationReconciliation",
    "PHYSICAL_INFEASIBLE",
    "PhysicalInverter",
    "SolvedDesign",
    "compute_design_digest",
    "resolve_ground_design",
    "sha256_file_bytes",
    "verify_expected_design_digest",
]

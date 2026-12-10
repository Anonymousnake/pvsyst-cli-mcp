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
from pvsyst_auto.modeling.projectors import (
    ProjectionReport,
    evaluate_projections,
)
from pvsyst_auto.modeling.resolve import (
    resolve_ground_design,
    verify_expected_design_digest,
)
from pvsyst_auto.modeling.scene import (
    SceneObstacle,
    SceneSurface,
    SceneTable,
    UnifiedScene,
    build_scene_from_ground,
    build_scene_from_house,
    scene_summary,
)
from pvsyst_auto.modeling.wiring import (
    build_advisory_wiring,
    compute_table_shadow_matrix,
    is_four_connected,
    solve_shade_aware_string_layout,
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
    "ProjectionReport",
    "SceneObstacle",
    "SceneSurface",
    "SceneTable",
    "SolvedDesign",
    "UnifiedScene",
    "build_advisory_wiring",
    "build_scene_from_ground",
    "build_scene_from_house",
    "compute_table_shadow_matrix",
    "compute_design_digest",
    "evaluate_projections",
    "is_four_connected",
    "resolve_ground_design",
    "scene_summary",
    "sha256_file_bytes",
    "solve_shade_aware_string_layout",
    "verify_expected_design_digest",
]

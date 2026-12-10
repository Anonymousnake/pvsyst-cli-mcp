"""Unified internal PV modeling contracts, electrical solver, and PVsyst backend reconciliation."""
from __future__ import annotations

from pvsyst_auto.modeling.aggregate import (
    aggregate_shard_csvs,
)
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
from pvsyst_auto.modeling.intent import (
    NormalizedAssumption,
    evaluate_ranged_intent,
    validate_intent_assumptions,
)
from pvsyst_auto.modeling.partition import (
    analyze_and_partition,
    run_sharded_design,
)
from pvsyst_auto.modeling.patch import (
    apply_ops_to_ground_spec,
    apply_ops_to_house_request,
    build_engineering_diff,
    compute_house_design_digest,
    diff_obstacles,
    validate_edit_payload,
)
from pvsyst_auto.modeling.projectors import (
    ProjectionReport,
    evaluate_projections,
)
from pvsyst_auto.modeling.rank import (
    complete_ranking,
    prepare_ranking,
    verified_grid_energy_kwh,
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
    "NormalizedAssumption",
    "OrientationReconciliation",
    "PHYSICAL_INFEASIBLE",
    "PhysicalInverter",
    "ProjectionReport",
    "SceneObstacle",
    "SceneSurface",
    "SceneTable",
    "SolvedDesign",
    "UnifiedScene",
    "aggregate_shard_csvs",
    "analyze_and_partition",
    "apply_ops_to_ground_spec",
    "apply_ops_to_house_request",
    "build_advisory_wiring",
    "build_engineering_diff",
    "build_scene_from_ground",
    "build_scene_from_house",
    "complete_ranking",
    "compute_house_design_digest",
    "compute_table_shadow_matrix",
    "compute_design_digest",
    "diff_obstacles",
    "evaluate_projections",
    "evaluate_ranged_intent",
    "is_four_connected",
    "prepare_ranking",
    "resolve_ground_design",
    "run_sharded_design",
    "scene_summary",
    "sha256_file_bytes",
    "solve_shade_aware_string_layout",
    "validate_edit_payload",
    "validate_intent_assumptions",
    "verified_grid_energy_kwh",
    "verify_expected_design_digest",
]

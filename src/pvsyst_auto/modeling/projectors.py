"""Backend projection fidelity reports for PVsyst VC0, Module Layout, WebGL preview, and DXF/BOM."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pvsyst_auto.modeling.scene import UnifiedScene


@dataclass(frozen=True)
class ProjectionReport:
    """Explicit fidelity report describing what one output target preserves or approximates."""

    backend: str  # "pvsyst_vc0" | "pvsyst_module_layout" | "webgl_preview" | "dxf_bom"
    fidelity: str  # "exact" | "approximate" | "unsupported"
    preserved: tuple[str, ...]
    approximated: tuple[str, ...] = ()
    unsupported_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "backend": self.backend,
            "fidelity": self.fidelity,
            "preserved": list(self.preserved),
        }
        if self.approximated:
            out["approximated"] = list(self.approximated)
        if self.unsupported_reasons:
            out["unsupported_reasons"] = list(self.unsupported_reasons)
        return out


def evaluate_projections(
    scene: UnifiedScene,
    *,
    shading_mode: str = "linear",
    wiring_mode: str = "existing",
    has_string_layout: bool = False,
) -> list[dict[str, Any]]:
    """Evaluate projection fidelity across PVsyst VC0, Module Layout, WebGL preview, and DXF/BOM."""
    has_trees = any(o.kind == "tree" for o in scene.obstacles)
    has_trackers = any(t.mount_kind != "fixed" for t in scene.tables)
    has_errors = bool(scene.validation_errors)

    # 1. PVsyst 3D shading / VC0 variant
    if has_errors:
        vc0 = ProjectionReport(
            backend="pvsyst_vc0",
            fidelity="unsupported",
            preserved=(),
            unsupported_reasons=scene.validation_errors,
        )
    elif scene.source_kind == "house_mesh":
        approx = ("tree_proxy_mesh_exported_as_parametric_oeTree",) if has_trees else ()
        vc0 = ProjectionReport(
            backend="pvsyst_vc0",
            fidelity="exact" if not approx else "approximate",
            preserved=("roof_mesh_triangles", "pv_table_origins_and_orientations", "obstacle_3d_geometry"),
            approximated=approx,
        )
    elif scene.source_kind == "ground_pvc":
        vc0 = ProjectionReport(
            backend="pvsyst_vc0",
            fidelity="exact" if scene.mesh_preserved else "approximate",
            preserved=("orientation_angles_and_module_totals", "subarray_electrical_assignment"),
            approximated=(() if scene.mesh_preserved else ("orientation_level_summary_geometry_without_full_mesh_in_scene_model",)),
        )
    else:
        vc0 = ProjectionReport(
            backend="pvsyst_vc0",
            fidelity="approximate",
            preserved=("orientation_angles", "electrical_subarrays", "module_counts"),
            approximated=("regular_ground_array_represented_as_uniform_shed_or_tracker_rows",),
        )

    # 2. PVsyst native pvModuleLayout ($20100900)
    ml_reasons: list[str] = []
    if has_errors:
        ml_reasons.extend(scene.validation_errors)
    if scene.source_kind != "house_mesh":
        ml_reasons.append(
            "Native pvModuleLayout electrical string assignment is currently supported only on the verified rooftop house path."
        )
    if has_trackers:
        ml_reasons.append("Single-axis tracker tables are not supported for native pvModuleLayout cell binding.")
    if shading_mode != "module_layout":
        ml_reasons.append("shading_mode is not 'module_layout'; PVsyst will not run per-cell electrical shading.")
    if not has_string_layout and wiring_mode == "shade_aware_native":
        ml_reasons.append("Shade-aware native wiring has not yet produced a verified per-cell string_layout.")

    if ml_reasons:
        ml = ProjectionReport(
            backend="pvsyst_module_layout",
            fidelity="unsupported",
            preserved=(),
            unsupported_reasons=tuple(ml_reasons),
        )
    else:
        ml = ProjectionReport(
            backend="pvsyst_module_layout",
            fidelity="exact",
            preserved=(
                "per_cell_row_col_string_binding",
                "subarray_global_string_ranges",
                "detailed_electrical_shading_ShdElec",
            ),
        )

    # 3. Interactive WebGL 3D preview
    if has_errors:
        webgl = ProjectionReport(
            backend="webgl_preview",
            fidelity="unsupported",
            preserved=(),
            unsupported_reasons=scene.validation_errors,
        )
    elif scene.mesh_preserved:
        webgl = ProjectionReport(
            backend="webgl_preview",
            fidelity="exact" if not has_trees else "approximate",
            preserved=("raw_mesh_vertices_and_triangles", "table_positions", "obstacle_geometry"),
            approximated=("tree_crown_rendered_as_faceted_proxy",) if has_trees else (),
        )
    else:
        webgl = ProjectionReport(
            backend="webgl_preview",
            fidelity="approximate",
            preserved=("orientation_angles", "module_totals"),
            approximated=("orientation_level_summary_without_physical_table_positions_or_pitch",),
        )

    # 4. CAD DXF / BOM export
    if has_errors:
        dxf = ProjectionReport(
            backend="dxf_bom",
            fidelity="unsupported",
            preserved=(),
            unsupported_reasons=scene.validation_errors,
        )
    elif not scene.mesh_preserved:
        dxf = ProjectionReport(
            backend="dxf_bom",
            fidelity="approximate",
            preserved=("orientation_module_totals", "subarray_bom_inventory"),
            approximated=("summary_scene_omits_physical_table_footprints_and_row_pitch",),
        )
    else:
        dxf = ProjectionReport(
            backend="dxf_bom",
            fidelity="approximate" if scene.source_kind == "house_mesh" else "exact",
            preserved=("table_module_counts", "subarray_bom_inventory", "plan_footprints"),
            approximated=("3d_roof_and_obstacles_projected_to_2d_plan_view",) if scene.source_kind == "house_mesh" else (),
        )

    return [vc0.to_dict(), ml.to_dict(), webgl.to_dict(), dxf.to_dict()]

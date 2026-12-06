"""PVsyst scene operations."""
from pvsyst_auto.scene._geom_clash import (
    audit_site_layout_clashes,
    clip_polygon_2d,
    offset_polygon_2d,
)
from pvsyst_auto.scene._hydrology import analyze_dem_hydrology
from pvsyst_auto.scene._scene_geom_rust import (
    batch_rect_overlaps_polygons,
    batch_table_corners_3d,
    check_polygons_self_intersecting,
    convex_hull_2d_fast,
    extract_pvc_top_quads_batch,
    triangulate_polygon_2d_fast,
)

__all__ = [
    "analyze_dem_hydrology",
    "audit_site_layout_clashes",
    "batch_rect_overlaps_polygons",
    "batch_table_corners_3d",
    "check_polygons_self_intersecting",
    "clip_polygon_2d",
    "convex_hull_2d_fast",
    "extract_pvc_top_quads_batch",
    "offset_polygon_2d",
    "triangulate_polygon_2d_fast",
]

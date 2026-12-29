//! Native Rust (`PyO3`/`abi3`) accelerator kernels for `pvsyst_auto`.

mod bess;
mod bvh_shadow;
mod csv_parser;
mod electrical_ops;
mod geom_clash;
mod layout3d;
mod parser;
mod physics_lm;
mod roof_pack;
mod scene_geom;
mod scene_prep;
mod terrain;
mod weather_opt;

use pyo3::prelude::*;

#[pymodule]
fn _core_rs(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("KERNEL_ABI", 1)?;
    module.add_function(wrap_pyfunction!(csv_parser::parse_sfi_csv_columnar, module)?)?;
    module.add_function(wrap_pyfunction!(bess::dispatch_tou_peak_shaving_rs, module)?)?;
    module.add_function(wrap_pyfunction!(bess::dispatch_dc_coupled_rs, module)?)?;
    module.add_function(wrap_pyfunction!(bess::sweep_bess_batch_rs, module)?)?;
    module.add_function(wrap_pyfunction!(terrain::triangulate_2d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(terrain::cluster_pvc_orientations_rs, module)?)?;
    module.add_function(wrap_pyfunction!(layout3d::plan_ground_polygon_layout_rs, module)?)?;
    module.add_function(wrap_pyfunction!(layout3d::route_manhattan_3d_batch_rs, module)?)?;
    module.add_function(wrap_pyfunction!(parser::parse_pvobjects_rs, module)?)?;
    module.add_function(wrap_pyfunction!(parser::parse_dxf_document_rs, module)?)?;
    module.add_function(wrap_pyfunction!(physics_lm::simulate_single_diode_pmp_rs, module)?)?;
    module.add_function(wrap_pyfunction!(physics_lm::calibrate_low_light_200_rs, module)?)?;
    module.add_function(wrap_pyfunction!(physics_lm::calibrate_mu_gamma_rs, module)?)?;
    module.add_function(wrap_pyfunction!(physics_lm::fit_single_diode_iec61853_lm_rs, module)?)?;
    module.add_function(wrap_pyfunction!(bvh_shadow::raycast_bvh_shading_rs, module)?)?;
    module.add_function(wrap_pyfunction!(bvh_shadow::raycast_scene_annual_shading_rs, module)?)?;
    module.add_function(wrap_pyfunction!(roof_pack::pack_roof_grid_rs, module)?)?;
    module.add_function(wrap_pyfunction!(roof_pack::usable_rects_for_parcel_rs, module)?)?;
    module.add_function(wrap_pyfunction!(weather_opt::extract_dem_horizon_360_rs, module)?)?;
    module.add_function(wrap_pyfunction!(weather_opt::erbs_decompose_weather_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_prep::stitch_open_loops_rs, module)?)?;
    module.add_function(wrap_pyfunction!(geom_clash::offset_polygon_2d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(geom_clash::clip_polygon_2d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::triangulate_polygon_2d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::batch_rect_overlaps_polygons_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::check_polygons_self_intersecting_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::batch_table_corners_3d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::convex_hull_2d_rs, module)?)?;
    module.add_function(wrap_pyfunction!(scene_geom::extract_pvc_top_quads_rs, module)?)?;
    module.add_function(wrap_pyfunction!(electrical_ops::solve_pan_stc_mpp_rs, module)?)?;
    module.add_function(wrap_pyfunction!(electrical_ops::evaluate_single_diode_matrix_rs, module)?)?;
    module.add_class::<terrain::TerrainGridIndex>()?;
    Ok(())
}

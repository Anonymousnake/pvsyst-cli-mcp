//! Native Rust (`PyO3`/`abi3`) accelerator kernels for `pvsyst_auto`.

mod bess;
mod bifacial_mismatch;
mod bvh_shadow;
mod csv_parser;
mod economics;
mod geom_clash;
mod layout3d;
mod multi_bess;
mod mv_grading;
mod parser;
mod physics_lm;
mod powerflow_civil;
mod roof_pack;
mod scene_prep;
mod shading_table;
mod sizing_excel;
mod spot_dp;
mod terrain;
mod tmy_stow;
mod weather_opt;
mod weather_qa;

use pyo3::prelude::*;

#[pymodule]
fn _core_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(csv_parser::parse_sfi_csv_columnar, m)?)?;
    m.add_function(wrap_pyfunction!(bess::dispatch_tou_peak_shaving_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bess::dispatch_candidate_fast_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bess::dispatch_dc_coupled_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bess::sweep_bess_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(spot_dp::dispatch_spot_dp_rs, m)?)?;
    m.add_function(wrap_pyfunction!(spot_dp::sweep_spot_bess_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(economics::settle_columnar_single_rs, m)?)?;
    m.add_function(wrap_pyfunction!(economics::run_monte_carlo_economics_rs, m)?)?;
    m.add_function(wrap_pyfunction!(terrain::triangulate_2d_rs, m)?)?;
    m.add_function(wrap_pyfunction!(terrain::cluster_pvc_orientations_rs, m)?)?;
    m.add_function(wrap_pyfunction!(layout3d::plan_ground_polygon_layout_rs, m)?)?;
    m.add_function(wrap_pyfunction!(layout3d::plan_tracker_polygon_layout_rs, m)?)?;
    m.add_function(wrap_pyfunction!(layout3d::drape_tracker_tables_rs, m)?)?;
    m.add_function(wrap_pyfunction!(layout3d::analyze_tracker_terrain_rs, m)?)?;
    m.add_function(wrap_pyfunction!(layout3d::route_manhattan_3d_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(parser::parse_pvobjects_rs, m)?)?;
    m.add_function(wrap_pyfunction!(parser::parse_dxf_document_rs, m)?)?;
    m.add_function(wrap_pyfunction!(parser::scan_components_dir_rs, m)?)?;
    m.add_function(wrap_pyfunction!(physics_lm::simulate_single_diode_pmp_rs, m)?)?;
    m.add_function(wrap_pyfunction!(physics_lm::calibrate_low_light_200_rs, m)?)?;
    m.add_function(wrap_pyfunction!(physics_lm::calibrate_mu_gamma_rs, m)?)?;
    m.add_function(wrap_pyfunction!(physics_lm::fit_single_diode_iec61853_lm_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bvh_shadow::raycast_bvh_shading_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bvh_shadow::prescreen_pv_candidates_bvh_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bvh_shadow::raycast_scene_annual_shading_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bvh_shadow::cluster_shade_aware_mppt_rs, m)?)?;
    m.add_function(wrap_pyfunction!(multi_bess::dispatch_multi_constraint_bess_rs, m)?)?;
    m.add_function(wrap_pyfunction!(multi_bess::sweep_multi_constraint_bess_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(roof_pack::pack_roof_grid_rs, m)?)?;
    m.add_function(wrap_pyfunction!(roof_pack::optimize_roof_packing_rs, m)?)?;
    m.add_function(wrap_pyfunction!(roof_pack::usable_rects_for_parcel_rs, m)?)?;
    m.add_function(wrap_pyfunction!(roof_pack::serialize_dxf_entities_rs, m)?)?;
    m.add_function(wrap_pyfunction!(roof_pack::serialize_shd_tables_rs, m)?)?;
    m.add_function(wrap_pyfunction!(weather_opt::extract_dem_horizon_360_rs, m)?)?;
    m.add_function(wrap_pyfunction!(weather_opt::erbs_decompose_weather_rs, m)?)?;
    m.add_function(wrap_pyfunction!(weather_opt::select_maximin_anchors_rs, m)?)?;
    m.add_function(wrap_pyfunction!(weather_opt::fit_rbf_and_rank_rs, m)?)?;
    m.add_function(wrap_pyfunction!(sizing_excel::find_best_ond_config_rs, m)?)?;
    m.add_function(wrap_pyfunction!(sizing_excel::search_catalog_inverter_sizing_rs, m)?)?;
    m.add_function(wrap_pyfunction!(sizing_excel::build_xlsx_sheet_xml_rs, m)?)?;
    m.add_function(wrap_pyfunction!(mv_grading::plan_mv_collection_network_rs, m)?)?;
    m.add_function(wrap_pyfunction!(mv_grading::optimize_terrain_grading_and_piles_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bifacial_mismatch::compute_bifacial_view_factor_3d_rs, m)?)?;
    m.add_function(wrap_pyfunction!(bifacial_mismatch::simulate_string_electrical_mismatch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(weather_qa::inspect_weather_csv_rows_rs, m)?)?;
    m.add_function(wrap_pyfunction!(scene_prep::stitch_open_loops_rs, m)?)?;
    m.add_function(wrap_pyfunction!(scene_prep::pack_webgl_instances_rs, m)?)?;
    m.add_function(wrap_pyfunction!(powerflow_civil::optimize_cable_tco_8760_rs, m)?)?;
    m.add_function(wrap_pyfunction!(powerflow_civil::plan_site_roads_and_fence_rs, m)?)?;
    m.add_function(wrap_pyfunction!(shading_table::compute_shading_factor_table_rs, m)?)?;
    m.add_function(wrap_pyfunction!(shading_table::evaluate_8760_from_shading_table_rs, m)?)?;
    m.add_function(wrap_pyfunction!(tmy_stow::synthesize_tmy_multiyear_rs, m)?)?;
    m.add_function(wrap_pyfunction!(tmy_stow::simulate_wind_stow_and_snow_rs, m)?)?;
    m.add_function(wrap_pyfunction!(geom_clash::offset_polygon_2d_rs, m)?)?;
    m.add_function(wrap_pyfunction!(geom_clash::clip_polygon_2d_rs, m)?)?;
    m.add_function(wrap_pyfunction!(geom_clash::audit_site_layout_clashes_rs, m)?)?;
    m.add_class::<terrain::TerrainGridIndex>()?;
    Ok(())
}

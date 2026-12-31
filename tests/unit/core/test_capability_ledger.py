"""Independent W0 inventory: no legacy checkout, compiled module or Git required."""

import ast
import hashlib
import json
from pathlib import Path
import re
import unittest


DOCS = Path(__file__).resolve().parents[3] / "docs/v2"
EVIDENCE_SECTIONS = ("capabilities", "v1_tools", "rust_exports", "rust_classes")
CORE = """
surface evidence components weather load fixed_ground ci_roof scene electrical physical_effects
workspace native jobs authorized_revision comparison settlement diagnostics handover tracker ground_dome
""".split()
MAINTENANCE = ["bess", "basic_bom"]
CORRECTIONS = ["D3", "D5", "mapped_wind"]
REMOVED = """
house legacy_selector_iteration repower run_feasibility_study compatibility_shims excel_report
preview_html sld_export display_reports monte_carlo spot_prices revenue_stacking advanced_storage
mv_collection_network cable_tco_8760 civil_geotech dem_hydrology terrain_grading_and_piles
site_roads_and_fence wind_stow_and_snow tmy_multiyear predesign_pareto
standalone scada_diag tx_thermal mv_loadflow_and_sc surrogates rust_policy
""".split()

KERNEL = """
batch_rect_overlaps_polygons_rs batch_table_corners_3d_rs calibrate_low_light_200_rs
calibrate_mu_gamma_rs check_polygons_self_intersecting_rs clip_polygon_2d_rs
cluster_pvc_orientations_rs convex_hull_2d_rs erbs_decompose_weather_rs
evaluate_single_diode_matrix_rs extract_dem_horizon_360_rs extract_pvc_top_quads_rs
fit_single_diode_iec61853_lm_rs offset_polygon_2d_rs pack_roof_grid_rs parse_dxf_document_rs
parse_pvobjects_rs parse_sfi_csv_columnar plan_ground_polygon_layout_rs raycast_bvh_shading_rs
raycast_scene_annual_shading_rs simulate_single_diode_pmp_rs solve_pan_stc_mpp_rs
stitch_open_loops_rs triangulate_2d_rs triangulate_polygon_2d_rs usable_rects_for_parcel_rs
""".split()
STORAGE = ["dispatch_dc_coupled_rs", "dispatch_tou_peak_shaving_rs", "sweep_bess_batch_rs"]
BOM = ["route_manhattan_3d_batch_rs"]
RETIRED = """
analyze_dem_hydrology_rs analyze_tracker_terrain_rs audit_site_layout_clashes_rs
audit_wind_foundation_geotech_rs build_xlsx_sheet_xml_rs cluster_shade_aware_mppt_rs
compute_bifacial_view_factor_3d_rs compute_shading_factor_table_rs diagnose_scada_iec61724_rs
dispatch_candidate_fast_rs dispatch_multi_constraint_bess_rs dispatch_spot_dp_rs
drape_tracker_tables_rs evaluate_8760_from_shading_table_rs find_best_ond_config_rs
fit_rbf_and_rank_rs inspect_weather_csv_rows_rs optimize_cable_tco_8760_rs
optimize_predesign_pareto_rs optimize_roof_packing_rs optimize_terrain_grading_and_piles_rs
pack_webgl_instances_rs plan_mv_collection_network_rs plan_site_roads_and_fence_rs
plan_tracker_polygon_layout_rs prescreen_pv_candidates_bvh_rs run_monte_carlo_economics_rs
scan_components_dir_rs search_catalog_inverter_sizing_rs select_maximin_anchors_rs
serialize_dxf_entities_rs serialize_shd_tables_rs settle_columnar_single_rs
simulate_mv_loadflow_and_sc_rs simulate_string_electrical_mismatch_rs
simulate_transformer_thermal_ageing_rs simulate_wind_stow_and_snow_rs
sweep_multi_constraint_bess_batch_rs sweep_spot_bess_batch_rs synthesize_tmy_multiyear_rs
""".split()

TOOL_TARGETS = {
    "pv_status": "capabilities license_info",
    "pv_catalog": "list_projects list_components resolve_location",
    "pv_inspect": "get_variant_parameters",
    "pv_component": "build_sourced_component update_component",
    "pv_design": ("acquire_weather prepare_weather prepare_load_profile simulate_design suggest_sizing "
                  "build_sfi create_grid_storage_system update_variant_parameters"),
    "pv_compare": "run_batch_sweep compare_design_options optimize_variant optimize_bess_sizing",
    "pv_run": "run_simulation",
    "pv_results": "read_results diagnose_results",
    "pv_price": "evaluate_economics",
    "pv_export": "export_engineering_delivery project_handoff export_logs",
    "split_by_intent": "run_engineering_task",
    "removed": "run_house_task generate_report run_feasibility_study license_activate license_deactivate license_sync",
}


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate ledger or policy key")
    return result


class CapabilityLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ledger = json.loads((DOCS / "capability-ledger.json").read_text(encoding="utf-8"),
                                object_pairs_hook=unique_object)
        cls.policy = json.loads((DOCS / "guardrails-policy.json").read_text(encoding="utf-8"),
                                object_pairs_hook=unique_object)

    def test_reference_and_status_vocabulary(self):
        self.assertEqual(self.ledger["schema_version"], 1)
        self.assertEqual(self.ledger["reference"], {
            "tag": "v0.109.0", "commit": "b5f85863b9e6b8333a49f64c3e06bb5a9c32f20f",
        })
        self.assertEqual(self.ledger["buckets"], {"A": "core", "B": "maintenance extension", "C": "removed"})
        self.assertEqual(set(self.ledger["status_rules"]), {
            "pending_v2", "verified", "intentionally_removed", "approved_correction",
        })
        for section in EVIDENCE_SECTIONS:
            for item in self.ledger[section]:
                with self.subTest(section=section, item=item):
                    self.assertNotEqual(item["status"], "pending_v2")
                    self.assertIn(item["bucket"], self.ledger["buckets"])
                    self.assertIn(item["status"], self.ledger["status_rules"])
                    self.assertEqual(item["status"] == "intentionally_removed", item["bucket"] == "C")
                    self.assertEqual(item["status"] == "approved_correction", item.get("id") in CORRECTIONS)
                    if section == "capabilities" or item["status"] == "verified":
                        self.assertTrue(item.get("gate"))
                        self.assertTrue(item.get("evidence"))

    def test_capability_evidence_names_existing_test_methods(self):
        methods = {}
        rows = (row for section in EVIDENCE_SECTIONS for row in self.ledger[section])
        for row in rows:
            references = row.get("evidence", ())
            for reference in (references,) if isinstance(references, str) else references:
                path, suite, test = reference.split("::")
                self.assertRegex(path, r"^tests/(?:unit|integration|live)/(?:\w+/)*test_\w+\.py$")
                if path not in methods:
                    tree = ast.parse((DOCS.parents[1] / path).read_text(encoding="utf-8"))
                    methods[path] = {(node.name, method.name) for node in tree.body if isinstance(node, ast.ClassDef)
                                     for method in node.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                                     and method.name.startswith("test_")}
                self.assertIn((suite, test), methods[path], reference)

    def test_exact_engineering_owner_cuts(self):
        rows = self.ledger["capabilities"]
        self.assertEqual(len(rows), 53)
        for bucket, names in (("A", CORE + CORRECTIONS), ("B", MAINTENANCE), ("C", REMOVED)):
            self.assertCountEqual([row["id"] for row in rows if row["bucket"] == bucket], names)
        for row in rows:
            self.assertTrue(row["description"].strip(), row["id"])
        descriptions = {row["id"]: row["description"] for row in rows}
        self.assertIn("verified zero", descriptions["D3"])
        self.assertIn("unverified_items", descriptions["D5"])
        self.assertIn("viWindVel", descriptions["mapped_wind"])
        self.assertIn("Manhattan", descriptions["basic_bom"])
        self.assertIn("AC/DC", descriptions["bess"])

    def test_all_rust_dispositions_and_class(self):
        rows = self.ledger["rust_exports"]
        self.assertEqual(len(rows), 71)
        self.assertEqual(len({row["name"] for row in rows}), 71)
        self.assertEqual((len(KERNEL), len(STORAGE), len(BOM), len(RETIRED)), (27, 3, 1, 40))
        for bucket, names in (("A", KERNEL), ("B", STORAGE + BOM), ("C", RETIRED)):
            self.assertCountEqual([row["name"] for row in rows if row["bucket"] == bucket], names)
        self.assertEqual([(row["name"], row["bucket"]) for row in self.ledger["rust_classes"]],
                         [("TerrainGridIndex", "A")])

    def test_tool_targets_and_public_contract(self):
        expected = {"pvsyst_" + name: target for target, names in TOOL_TARGETS.items() for name in names.split()}
        rows = self.ledger["v1_tools"]
        self.assertEqual(len(rows), 34)
        self.assertEqual(len(expected), 34)
        self.assertEqual({row["name"]: row["target"] for row in rows}, expected)
        extension = {"pvsyst_create_grid_storage_system", "pvsyst_optimize_bess_sizing"}
        self.assertEqual({row["name"] for row in rows if row["bucket"] == "B"}, extension)
        for row in rows:
            self.assertEqual(row["target"] == "removed", row["bucket"] == "C")
        tools = self.policy["mcp"]["tools"]
        self.assertEqual(len(tools), 11)
        self.assertEqual(self.policy["mcp"]["max_tools"], 11)
        self.assertEqual(set(tools), (set(TOOL_TARGETS) - {"removed", "split_by_intent"}) |
                         {"pv_verify"})
        contract = (DOCS / "v2-contracts.md").read_text(encoding="utf-8")
        commands = re.findall(r"^\| `(pv_\w+)` \| `([^`]+)`", contract, re.MULTILINE)
        self.assertCountEqual(commands, [(name, name[3:].replace("_", "-")) for name in tools])

    def test_smoke_cases_preserve_engineering_not_removed_shells(self):
        self.assertEqual(self.ledger["v1_smoke_cases"], {
            "simulate_design.fixed": "fixed_ground",
            "simulate_design.ground_tracker": "tracker",
            "simulate_design.ground_dome": "ground_dome",
            "run_house_task": "ci_roof",
            "run_engineering_task.repower": "authorized_revision",
            "compare_design_options": "comparison",
            "run_house_task.auto_layout": "ci_roof",
            "compare_design_options.roof": "comparison",
            "optimize_bess_sizing.two_cycle": "bess",
            "zero_template_btr_240s.grid_storage": "bess",
        })

    def test_complete_source_ownership_index(self):
        index = self.ledger["v1_modules_by_capability"]
        expected = set(CORE + MAINTENANCE + REMOVED) - {"tmy_multiyear"}
        self.assertEqual(set(index), expected)
        paths = [path for group in index.values() for path in group]
        self.assertEqual(len(paths), 458)
        self.assertEqual(len(set(paths)), len(paths))
        for path in paths:
            self.assertRegex(path, r"^(?:\w+/)*\w+\.py$")
        stable = json.dumps({key: sorted(group) for key, group in index.items()}, sort_keys=True)
        self.assertEqual(hashlib.sha256(stable.encode()).hexdigest(),
                         "8fe248b3ba123156f05877477c434c6091abea84d40fdd29eabbca10b1b08c64")

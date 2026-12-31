# Migrate from v0.109.0 to v0.220.0

The CLI and MCP server use [one registry of 11 operations](v2-contracts.md). Remove legacy wrappers and client-managed workflow state. Supply ordinary design values, local names or workspace paths. No input requires a content hash. A simulation starts directly unless you request `preview_only=true`.

## The 24 default tools

The right column describes how to accomplish the engineering task today. No V1 name is registered as an alias.

| V1 tool | Target | Change |
|---|---|---|
| `pvsyst_capabilities` | `pv_status` | Send an empty object. |
| `pvsyst_license_info` | `pv_status` | Check the available local runtime information. |
| `pvsyst_list_projects` | `pv_catalog` | Select projects or variants, optionally filtered by project. |
| `pvsyst_get_variant_parameters` | `pv_inspect` | Pass workspace files in the paths array. |
| `pvsyst_list_components` | `pv_catalog` | Search modules or inverters by model and source. |
| `pvsyst_build_sourced_component` | `pv_component` | Create a PAN or OND using a nameplate object. |
| `pvsyst_resolve_location` | `pv_catalog` | Select sites and supply the chosen site to the design. |
| `pvsyst_acquire_weather` | `pv_design` | Find local weather with `pv_catalog` and supply it in the design. |
| `pvsyst_create_grid_storage_system` | `pv_design` | Start with the PV design. Basic storage remains a maintenance extension. |
| `pvsyst_optimize_bess_sizing` | `pv_compare` | Compare saved runs from the optional extension. |
| `pvsyst_build_sfi` | `pv_design` | The service prepares the required native output channels. |
| `pvsyst_run_simulation` | `pv_run` | Select project, variant and year, or a saved run or artifact. |
| `pvsyst_run_batch_sweep` | `pv_compare` | Supply two or more named candidates. |
| `pvsyst_simulate_design` | `pv_design` | Supply a design object in one call. |
| `pvsyst_run_house_task` | Removed | Conventional commercial roofs use the ci_roof family. |
| `pvsyst_read_results` | `pv_results` | Choose summary, monthly or hourly and page as needed. |
| `pvsyst_diagnose_results` | `pv_results` | Select the diagnostics view. |
| `pvsyst_suggest_sizing` | `pv_design` | Specify target kWp or module count, then check physical feasibility. |
| `pvsyst_project_handoff` | `pv_export` | Choose native files or ZIP. |
| `pvsyst_run_engineering_task` | Split by intent | Use `pv_design`, `pv_compare` or `pv_run` directly. |
| `pvsyst_evaluate_economics` | `pv_price` | Supply rates or a workspace JSON file and reuse existing intervals. |
| `pvsyst_generate_report` | Removed | Export Markdown for an engineering summary. |
| `pvsyst_export_engineering_delivery` | `pv_export` | Choose the format and optionally a new destination. |
| `pvsyst_run_feasibility_study` | Removed | Use a design preview to check inputs. |

## If you enabled the 10 optional tools

| V1 tool | Target | Change |
|---|---|---|
| `pvsyst_license_activate` | Removed | Manage the license in PVsyst. |
| `pvsyst_license_deactivate` | Removed | Manage the license in PVsyst. |
| `pvsyst_license_sync` | Removed | Manage the license in PVsyst. |
| `pvsyst_export_logs` | `pv_export` | Use a study package for handover and the diagnostics view for findings. |
| `pvsyst_update_variant_parameters` | `pv_design` | Use base_run and the changed design fields. Preserve the parent. |
| `pvsyst_update_component` | `pv_component` | Inspect the source and create a new file from nameplate values. |
| `pvsyst_prepare_weather` | `pv_design` | Provide weather with the site and its clock. |
| `pvsyst_prepare_load_profile` | `pv_design` | Provide load with the matching weather and time offset. |
| `pvsyst_optimize_variant` | `pv_compare` | Set the objective and compare named alternatives. |
| `pvsyst_compare_design_options` | `pv_compare` | Combine a common base with specific candidate changes. |

## Move a workflow

1. Keep source files in a dedicated workspace. Search local equipment and weather or read the files. Ask for missing physical parameters only. State the assumptions that let the study proceed.
2. Follow the [roof example](../../README.md#compare-roof-tilts-in-one-request) for a one-call comparison. Each named candidate provides a design or a run ID. Pass the same JSON to the MCP tool or to `pvsyst compare --json -`.
3. In the response, report `provenance` as separate `facts` from files, `assumptions` used in modeling and `defaults` applied by the system. List `unverified_items` separately. A missing roof section or export limit remains visible as a risk. An explicit export limit of zero means zero export.
4. Use one short `study_id` or `run_id` for results, pricing or export. For example, send `{"run_id":"east","pricing":{"export_rate":0.42}}` to reprice energy. Study files live under `.pvsyst/studies/<study_id>/`.
5. Check the exported file with `pv_verify` using `{"artifact":"delivery.zip","mode":"integrity"}`. Select `recompute` for engineering checks. Neither operation needs a new simulation.

Python callers use `surface.invoke(operations, name, arguments)`. Check `status` and process the full `errors` array. Correct each reported field together before retrying. A successful single design exits the CLI with 0.

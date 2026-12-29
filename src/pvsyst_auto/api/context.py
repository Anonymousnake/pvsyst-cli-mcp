"""Shared MCP registration, strict arguments, guidance layer and workspace-scoped clients."""
from __future__ import annotations

from collections.abc import Collection
from functools import partial, wraps
from importlib import import_module
import inspect
import json
import os
from pathlib import Path
import re
import stat
from threading import Lock
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from pvsyst_auto._response_compact import native_receipt, order_response_keys
from pvsyst_auto.api._schema_compact import register_schema_resources
from pvsyst_auto.api.runtime import ProjectServer, Runtime, ServerConfig, current_runtime
from pvsyst_auto.native.cli import PVsystCLI, PVsystError, REPORT_PAGES, VAR_GROUPS
from pvsyst_auto.project.paths import VARIANT_ID_RE, workspace_file

_cli: PVsystCLI | None = None
_cli_key: tuple[str | None, str | None] | None = None
_cli_owner: PVsystCLI | None = None
_cli_init_lock = Lock()

TOOL_GROUPS = {
    "Setup & License": ("pvsyst_capabilities", "pvsyst_license_info"),
    "Admin & Diagnostics": (
        "pvsyst_license_activate", "pvsyst_license_deactivate",
        "pvsyst_license_sync", "pvsyst_export_logs",
    ),
    "Projects & Variants": (
        "pvsyst_list_projects", "pvsyst_get_variant_parameters",
    ),
    "Components": (
        "pvsyst_list_components", "pvsyst_build_sourced_component",
    ),
    "Sites & Weather": (
        "pvsyst_resolve_location", "pvsyst_acquire_weather",
    ),
    "Loads & Storage": (
        "pvsyst_create_grid_storage_system", "pvsyst_optimize_bess_sizing",
    ),
    "Simulation": (
        "pvsyst_build_sfi", "pvsyst_run_simulation", "pvsyst_run_batch_sweep",
        "pvsyst_simulate_design", "pvsyst_run_house_task",
    ),
    "Results": ("pvsyst_read_results", "pvsyst_diagnose_results"),
    "Engineering": (
        "pvsyst_suggest_sizing", "pvsyst_project_handoff",
        "pvsyst_run_engineering_task", "pvsyst_evaluate_economics",
        "pvsyst_generate_report", "pvsyst_export_engineering_delivery",
        "pvsyst_run_feasibility_study",
    ),
    "Expert & Low-Level": (
        "pvsyst_update_variant_parameters",
        "pvsyst_update_component",
        "pvsyst_prepare_weather",
        "pvsyst_prepare_load_profile",
        "pvsyst_optimize_variant",
        "pvsyst_compare_design_options",
    ),
}

TOOL_CATEGORY = {name: category for category, names in TOOL_GROUPS.items() for name in names}
if len(TOOL_CATEGORY) != sum(map(len, TOOL_GROUPS.values())):
    raise RuntimeError("Duplicate tool category assignment")

STRICT_ARGUMENT_TOOLS = tuple(TOOL_CATEGORY)

GROUP_MODULES = {
    "setup": "Setup & License",
    "projects": "Projects & Variants",
    "components": "Components",
    "weather": "Sites & Weather",
    "storage": "Loads & Storage",
    "simulation": "Simulation",
    "results": "Results",
    "engineering": "Engineering",
    "admin": "Admin & Diagnostics",
    "expert": "Expert & Low-Level",
}
DEFAULT_TOOL_GROUPS = (
    "setup", "projects", "components", "weather",
    "storage", "simulation", "results", "engineering",
)
CORE_TOOL_NAMES = frozenset({
    "pvsyst_capabilities", "pvsyst_license_info",
    "pvsyst_list_projects",
    "pvsyst_list_components", "pvsyst_build_sourced_component",
    "pvsyst_resolve_location", "pvsyst_acquire_weather",
    "pvsyst_simulate_design", "pvsyst_run_house_task",
    "pvsyst_diagnose_results",
    "pvsyst_evaluate_economics", "pvsyst_run_feasibility_study",
})
GROUP_IMPORT_MODULES = {
    "setup": ("projects",), "admin": ("projects",), "projects": ("projects",), "components": ("projects",),
    "weather": ("weather",), "storage": ("storage",), "results": ("results",),
    "simulation": ("simulation",), "engineering": ("engineering",),
    "core": ("projects", "weather", "simulation", "results", "engineering"),
    "expert": ("projects", "weather", "storage", "simulation", "engineering"),
}

_OPT_IN_TOOLS = frozenset(TOOL_GROUPS["Admin & Diagnostics"] + TOOL_GROUPS["Expert & Low-Level"])


def resolve_tool_groups(requested: str | None) -> tuple[str, ...]:
    if requested is None:
        return DEFAULT_TOOL_GROUPS
    groups = [group.strip() for group in requested.split(",")]
    if groups == ["all"]:
        return tuple(GROUP_MODULES)
    if groups == ["core"]:
        return ("core",)
    if any(group not in GROUP_MODULES for group in groups) or len(set(groups)) != len(groups):
        raise ValueError("PVSYST_TOOL_GROUPS requires 'all', 'core', or distinct nonempty keys from: " + ", ".join(GROUP_MODULES))
    return tuple(group for group in GROUP_MODULES if group in groups)


def tool_names_for_groups(groups: tuple[str, ...]) -> frozenset[str]:
    names: set[str] = set()
    for group in groups:
        if group == "core":
            names.update(CORE_TOOL_NAMES)
        else:
            names.update(TOOL_GROUPS[GROUP_MODULES[group]])
    return frozenset(names)


def import_modules_for_groups(groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(mod for group in groups for mod in GROUP_IMPORT_MODULES[group]))


def build_server_instructions(active_tools: Collection[str] | None = None) -> str:
    """Build MCP server instructions referencing only the registered tool surface."""
    active_set = frozenset(active_tools) if active_tools is not None else None

    def _has(*names: str) -> bool:
        if active_set is None:
            return all(name not in _OPT_IN_TOOLS for name in names)
        return all(name in active_set for name in names)

    def _any(*names: str) -> list[str]:
        return [name for name in names if _has(name)]

    sections: list[str] = []
    if _has("pvsyst_capabilities", "pvsyst_license_info"):
        sections.append("Check environment first: call `pvsyst_capabilities` and `pvsyst_license_info` before running simulations.")
    elif _has("pvsyst_capabilities"):
        sections.append("Check environment first: call `pvsyst_capabilities` to inspect CLI commands and options.")
    elif _has("pvsyst_license_info"):
        sections.append("Check environment first: call `pvsyst_license_info` to check license status and quota.")

    comp_parts: list[str] = []
    if _has("pvsyst_list_components"):
        comp_parts.append(
            "Search & filter components with `pvsyst_list_components` (supports electrical filters: "
            "`min_power_w`, `max_power_w`, `bifacial`, `min_system_voltage_v`, `min_mppt`, `manufacturer`)"
        )
    if _has("pvsyst_build_sourced_component"):
        comp_parts.append(
            "synthesize custom commercial `.PAN`/`.OND` (single- or 3-voltage) / Li-ion `.BTR` from cited datasheets "
            "via `pvsyst_build_sourced_component` (omit `template_name` for zero-template synthesis)"
        )
    if _has("pvsyst_update_component"):
        comp_parts.append(
            "pass `refit_single_diode=true` on `pvsyst_update_component` to refit `.PAN` single-diode parameters when editing STC values"
        )
    if comp_parts:
        sections.append("Components: " + "; ".join(comp_parts) + ".")
    if _has("pvsyst_build_sourced_component"):
        sections.append(
            "Proactive datasheet & spec lookup: When a user brief only names a brand/model or omits electrical/mechanical/tariff "
            "details—or whenever a tool returns `defaulted_fields`, `missing_fields`, or `recommended_web_queries`—proactively "
            "search the web for the official manufacturer datasheet (PDF/spec sheet) and local tariff/grid rules instead of relying "
            "on silent defaults or asking the user to manually transcribe specs, then pass cited excerpts into `pvsyst_build_sourced_component`."
        )

    if _has("pvsyst_resolve_location", "pvsyst_acquire_weather", "pvsyst_simulate_design"):
        sections.append(
            "Weather: call `pvsyst_resolve_location` -> `pvsyst_acquire_weather(provider=\"open_meteo_era5\" | "
            "\"pvgis_tmy\" | \"nasa_power\", prepare=true)` to fetch and convert `.SIT`/`.MET` in one step, or pass "
            "`weather.mode=\"open_meteo\" | \"pvgis_tmy\" | \"nasa_power\"` directly in `pvsyst_simulate_design`."
        )
    elif weather_tools := _any("pvsyst_resolve_location", "pvsyst_acquire_weather", "pvsyst_prepare_weather"):
        sections.append("Weather: use " + ", ".join(f"`{t}`" for t in weather_tools) + ".")

    design_bullets: list[str] = []
    if _has("pvsyst_simulate_design"):
        design_bullets.extend([
            "   - Use `pvsyst_simulate_design` with `scope=\"fixed_unshaded_grid\" | \"ground_sheds\" | \"ground_tracker\" | \"ground_dome\" | \"stand_alone\"`.",
            "   - For utility ground PV, pass optional `ground_layout` (`model_mode=\"unlimited\" | \"3d\"`, `site_polygon`, `obstacles`, `base_slope_deg`, or 3D DEM `terrain` from XYZ JSON/CSV/GeoTIFF), `bifacial`, and MV/HV `transformers`.",
            "   - For off-grid Stand-Alone (`scope=\"stand_alone\"`), pass `standalone` (`.BTR` battery bank, MPPT/direct `.RLT` controller, optional `.GEN` backup generator or inline `genset_spec`, load profile, and diesel-fuel economics).",
        ])
    if _has("pvsyst_update_variant_parameters"):
        design_bullets.append("   - For existing variants, update losses, spectral correction, random unavailability, and native `TEcoEvaluation` PDF financials via `pvsyst_update_variant_parameters`.")
    if _has("pvsyst_suggest_sizing"):
        design_bullets.append("   - Pass `electrical_design`/`capacity` or call `pvsyst_suggest_sizing` / `sizing_mode=\"auto_from_components\"`.")
    if design_bullets:
        sections.append("Fixed-plane, utility ground PV, or Stand-Alone off-grid PV+BESS+Genset:\n" + "\n".join(design_bullets))

    if _has("pvsyst_run_house_task"):
        sections.append("3D rooftop house + obstacles + electrical shading (`module_layout`):\n   - Call `pvsyst_run_house_task` (omit `source_project`/`source_variant` for zero-template synthesis).")

    ci_bullets: list[str] = []
    if _has("pvsyst_optimize_bess_sizing"):
        ci_bullets.append("   - Run two-stage hybrid BESS sizing (`bess_kwh x pcs_kw x strategy` + optional Stage 2 PVsystCLI verification) via `pvsyst_optimize_bess_sizing`.")
    if _has("pvsyst_run_batch_sweep") and _has("pvsyst_diagnose_results") and _has("pvsyst_optimize_variant"):
        ci_bullets.append("   - Sweep parameters in one CLI call with `pvsyst_run_batch_sweep` (`dry_run=true` first), audit with `pvsyst_diagnose_results`, and auto-remediate via `pvsyst_optimize_variant`.")
    else:
        if _has("pvsyst_run_batch_sweep"):
            ci_bullets.append("   - Sweep parameters in one CLI call with `pvsyst_run_batch_sweep` (`dry_run=true` first).")
        if _has("pvsyst_diagnose_results"):
            ci_bullets.append("   - Audit simulation CSVs with `pvsyst_diagnose_results`.")
        if _has("pvsyst_optimize_variant"):
            ci_bullets.append("   - Auto-remediate anomalies on cloned variants via `pvsyst_optimize_variant`.")
    if _has("pvsyst_evaluate_economics"):
        ci_bullets.append("   - Evaluate fixed, TOU, and two-part demand-charge tariffs, battery replacement, sensitivity tornadoes, LCOE, NPV, IRR, and payback via `pvsyst_evaluate_economics`.")
    if _has("pvsyst_run_feasibility_study"):
        ci_bullets.append("   - Run a complete one-shot feasibility study (synthesis -> simulation/reuse -> diagnostics -> TOU/BESS sizing -> economics -> Plotly report) via `pvsyst_run_feasibility_study` (`dry_run=true` first, then `dry_run=false, confirm=true`).")
    if _has("pvsyst_compare_design_options"):
        ci_bullets.append("   - Compare greenfield PV architectures (`ground_sheds`, `ground_tracker`, `ground_dome`) on the same site polygon/DXF/area under shared weather, grid AC limit, and budget via `pvsyst_compare_design_options` (`dry_run=true` first, then `dry_run=false, confirm=true`).")
    report_delivery: list[str] = []
    if _has("pvsyst_generate_report"):
        report_delivery.append("Generate interactive Plotly HTML engineering reports (zh/en, with demand shaving, tornado, and BESS heatmap charts) via `pvsyst_generate_report`")
    if _has("pvsyst_export_engineering_delivery"):
        report_delivery.append("package completed revisions via `pvsyst_export_engineering_delivery`")
    if report_delivery:
        ci_bullets.append("   - " + ", and ".join(report_delivery).capitalize() + ".")
    if ci_bullets:
        sections.append("C&I PV+BESS optimization, economics, feasibility studies & interactive reporting:\n" + "\n".join(ci_bullets))

    if results_tools := _any("pvsyst_read_results"):
        if not ci_bullets or not _has("pvsyst_simulate_design"):
            extra = " (or run `pvsyst_diagnose_results` above)" if _has("pvsyst_diagnose_results") else ""
            sections.append("Simulation result inspection: read outputs with " + ", ".join(f"`{t}`" for t in results_tools) + extra + ".")

    if admin_tools := _any("pvsyst_license_activate", "pvsyst_license_deactivate", "pvsyst_license_sync", "pvsyst_export_logs"):
        sections.append("Admin & Diagnostics: manage licensing or export logs via " + ", ".join(f"`{t}`" for t in admin_tools) + " (license mutations require `confirm=true`).")

    lines = ["PVsyst CLI MCP drives a local Windows PVsyst 8.x installation and workspace.", "", "Quick workflow selection:"]
    for idx, section in enumerate(sections, start=1):
        lines.append(f"{idx}. {section}")

    lines.append(f"{len(sections) + 1}. Safety & verification conventions:")
    dry_note = " (including `pvsyst_generate_report`)" if _has("pvsyst_generate_report") else ""
    lines.append(f"   - For mutating tools whose schema declares a `dry_run` parameter{dry_note}, always preview with `dry_run=true` before executing `dry_run=false`.")
    if direct_writers := _any("pvsyst_build_sfi", "pvsyst_run_simulation"):
        lines.append("   - Direct writers without a `dry_run` parameter (" + ", ".join(f"`{t}`" for t in direct_writers) + ") write immediately; never overwrite existing projects/outputs and always pick fresh output filenames.")
    if _any("pvsyst_run_simulation", "pvsyst_run_engineering_task"):
        lines.append("   - Keep one receipt per run. Correct only rejected requests with native_started=false and safe_to_correct=true. Poll pending jobs by job_id only. Never repeat a failed or uncertain run.")
        lines.append("   - Check handover_scope.readiness once. Stop on conflicting records. Reserve two minutes and one action for the final receipt; record INCOMPLETE if time or session capacity runs out.")
    lines.append("   - Consult on-demand resources `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` (full nested sub-model JSON Schemas), `pvsyst://guide/workflows`, `pvsyst://guide/variables`, `pvsyst://workspace/projects`, `pvsyst://workspace/components`, and `pvsyst://workspace/results` for live workspace state, deep parameter schemas, SFI variables, and multi-step recipes.")
    return "\n".join(lines) + "\n"


SERVER_INSTRUCTIONS = build_server_instructions()

WORKFLOW_GUIDE_MD = """# PVsyst CLI MCP — Agent Workflow Playbook

## 1. Zero-Template Fixed or Utility Ground PV (`pvsyst_simulate_design`)
1. `pvsyst_capabilities` + `pvsyst_license_info`
2. `pvsyst_list_components(component_type="PAN")` and `pvsyst_list_components(component_type="OND")`
3. Optional location lookup: `pvsyst_resolve_location(query="<city>")` -> take `location_id`
4. Optional sizing check: `pvsyst_suggest_sizing(pan_name=..., ond_name=..., target_dc_kw=...)`
5. Preview the original request with `pvsyst_simulate_design(spec=..., dry_run=True)` (`scope`: `fixed_unshaded_grid`, `ground_sheds`, `ground_tracker`, `ground_dome`, or `stand_alone`). Use `purpose='as_built'` with installed `spec.subarrays`, or `purpose='new_design'` for a proposed system (default). After `pvsyst_acquire_weather(..., prepare=True, dry_run=False)`, use the prepared Results manifest in `spec.weather.weather_manifest_name`, not a provider file. For handover, set `spec.delivery_zip` to a fresh bare name such as `ground-01.zip` on this request.
6. Copy the returned `design_digest` into `spec.expected_design_digest` and execute the approved spec with `pvsyst_simulate_design(spec=..., dry_run=False)`. Review `status`, `metrics`, `bifacial_metrics` and `diagnostics`. For the inline ZIP, inspect `delivery.status`, `delivery.package_complete` and `delivery.artifact`. Check `delivery.handover_scope` for missing evidence; native completeness is not owner acceptance.

Fixed-plane 0° faces the equator (south in the Northern Hemisphere, north in the Southern Hemisphere), west positive. Inspect `stage`, `issues` and `error` even on successful MCP transport. Check `design_temperatures_c` against `project_temperatures_c` and review `design_evidence` and `weather_comparison` before interpreting production. The default `all_common` SFI includes grid AC (`E_Grid`), inverter AC (`EOutInv`) and array DC (`EArray`). Use `pvsyst_read_results(meter_comparison=...)` for a signed, complete-interval comparison with an explicit timestamp convention, step, units and source-specific quality rules. See `pvsyst://schemas/MeterComparisonRequest`.

For a documented hard inverter AC ceiling pass `inverter_limit` (total max_active_kw and source), not grid export or apparent power. Pass `owner_settlement` for a separate signed hourly comparison from EOutInv: source, loss_basis (forward_linear, forward_squared or signed_squared), loss_fraction, continuous service_kw and, for squared losses, reference_kw. Repeat the applicable clauses on each revision. Inspect both checks and holds. Never clip native output or call E_Grid verified owner settlement.

## 2. Zero-Template 3D Rooftop / House and C&I Roof PV (`pvsyst_run_house_task`)
1. Weather prep: `pvsyst_resolve_location` -> `pvsyst_acquire_weather(..., prepare=True, dry_run=False)` (or opt-in `expert` `pvsyst_prepare_weather` for local CSVs)
2. Author `house` and `layout` or `auto_layout`, plus any obstacles and string layout. Record the source-backed survey of geometry and obstacles in `spec.roof_evidence`; native execution does not prove the survey. For handover, set `spec.delivery_zip` to a fresh bare name such as `roof-01.zip` on the original request.
3. Preview: `pvsyst_run_house_task(spec=..., dry_run=True)`; review geometry, exclusions and evidence gaps.
4. Execute the approved spec: `pvsyst_run_house_task(spec=..., dry_run=False, confirm=True)`. Inspect `delivery.status`, `delivery.package_complete` and `delivery.artifact` for the inline ZIP. Check `delivery.handover_scope` separately for missing evidence; the ZIP is not a survey or engineering approval.

## 3. Existing Project + AC Storage / Load / Cabling / MV-HV Transformers
1. `pvsyst_project_handoff(project=..., variant=...)` to inspect equipment, counts, weather, load, and storage
2. Load (skip for `peak_shaving`): enable `PVSYST_TOOL_GROUPS=all` (or `expert`) to prepare an hourly load manifest via `pvsyst_prepare_load_profile` (required for `self_consumption` and `weak_grid`)
3. Storage: `pvsyst_create_grid_storage_system` (`self_consumption` / `weak_grid` require `load_manifest_name`; `peak_shaving` requires a source variant without `pvLoad` and must omit `load_manifest_name`; `power_shift` accepts either; `weak_grid` also supports deterministic `mode="generated"` outage schedules)
4. Revisions & Transformers: `pvsyst_run_engineering_task` applies isolated revisions (angles/losses, PAN/OND swaps, sizing, cabling, MV/HV transformers, AC storage)
5. Simulate & read: `pvsyst_build_sfi(variables="grid_storage" | "transformers" | "stand_alone")` -> `pvsyst_run_simulation` -> `pvsyst_read_results`

6. For a completed `pvsyst_run_engineering_task` revision, preview `pvsyst_export_engineering_delivery(manifest_name=..., output_name=..., dry_run=True)`, then export with `dry_run=False`. Default ZIP: `replay.json` for `python -m pvsyst_auto.replay`. For a single bound grid revision without attachments, preview and export with `native_handover=True` to open in PVsyst instead (no `replay.json`). Use `spec.delivery_zip` for new designs.

## 4. Stand-Alone Off-Grid PV + BESS + Backup Genset (`pvsyst_simulate_design`)
1. `pvsyst_simulate_design(spec={scope="stand_alone", new_project, tilt, azimuth, module, weather, standalone={battery_file, n_mod_serie, n_string_ch, n_batt_serie, n_batt_parall, controller_type="mppt"|"direct", genset_spec|genset_file, backup_operating_power_kw, load|daily_load_kwh, economics}}, dry_run=True)`
2. Execute with `dry_run=False` -> inspect `energy_balance` (`e_user_kwh`, `e_solar_kwh`, `e_backup_kwh`, `e_missing_kwh`, `backup_fuel_liters`, `soc_mean`, `lol_pct`), `diagnostics`, and optional diesel-fuel `economics`.

## 5. Task Status Meanings
- `ready` / `ready_for_weather`: dry-run passed; nothing written.
- `prepared`: project/weather files written; simulation not run yet.
- `completed` (`native_consumption_verified=true`): PVsystCLI ran and passed output/unit/calendar checks.
- `needs_review`: completed with caveats (e.g., `auto_from_components` sizing assumptions, weather shifts, or physical diagnostic anomalies).
- Replay or revision: correct all `issues` together only when `native_started=false` and `safe_to_correct=true`. Poll pending jobs by `job_id` only. Never repeat a failed or uncertain run.

## Handover & Recommendation Honesty
- Greenfield ground or roof: request the inline ZIP with `spec.delivery_zip` on the original run; a successful simulation alone is not a package receipt.
- Existing project: use the revision exporter only with a completed revision manifest. `pvsyst_generate_report` alone is a financial/report artifact, not a native handover.
- Use `tariff` for a single tariff, `calendar.phases` for tariffs that change over the project life, or `meter_settlement` with `tariff` for aligned interval billing and invoice reconciliation.
- Check `recommendation.scope` and `verification_gate.allow_investment_conclusion`. Never present screening-only or red-gated results as a procurement recommendation.
"""


def _variables_guide_md() -> str:
    lines = [
        "# PVsyst SFI Variable Groups & Report Pages", "",
        "Pass any group name below to `pvsyst_build_sfi(filename=..., variables=<group>)`,",
        "or pass a comma-separated list of explicit `vi*` variable identifiers.", "",
        "## Built-in Variable Groups (`VAR_GROUPS`)", "",
        *(f"- **`{group}`** ({len(variables)} vars): `{', '.join(variables)}`" for group, variables in VAR_GROUPS.items()),
        "", "## Supported PDF Report Pages (`report_pages`)", "", f"`{', '.join(sorted(REPORT_PAGES))}`",
    ]
    return "\n".join(lines) + "\n"


_PROMPT_REQUIRED_TOOLS = {
    "design_fixed_or_utility_pv": frozenset({
        "pvsyst_capabilities", "pvsyst_license_info", "pvsyst_resolve_location",
        "pvsyst_list_components", "pvsyst_suggest_sizing", "pvsyst_simulate_design",
    }),
    "design_rooftop_3d_pv": frozenset({
        "pvsyst_capabilities", "pvsyst_license_info", "pvsyst_resolve_location",
        "pvsyst_acquire_weather", "pvsyst_list_components", "pvsyst_run_house_task",
    }),
    "design_pv_with_storage": frozenset({
        "pvsyst_project_handoff", "pvsyst_list_components",
        "pvsyst_create_grid_storage_system", "pvsyst_build_sfi", "pvsyst_run_simulation",
        "pvsyst_read_results",
    }),
    "diagnose_and_optimize_simulation": frozenset({
        "pvsyst_get_variant_parameters", "pvsyst_project_handoff", "pvsyst_read_results",
        "pvsyst_diagnose_results", "pvsyst_run_engineering_task", "pvsyst_run_batch_sweep",
    }),
    "ci_bess_feasibility_study": frozenset({
        "pvsyst_capabilities", "pvsyst_license_info", "pvsyst_resolve_location",
        "pvsyst_list_components", "pvsyst_build_sourced_component",
        "pvsyst_run_feasibility_study",
    }),
    "optimize_bess_sizing": frozenset({"pvsyst_optimize_bess_sizing", "pvsyst_generate_report"}),
}


def register_guidance(server, active_tools: Collection[str] | None = None, *, runtime: Runtime | None = None) -> None:
    """Attach enabled MCP prompts and read-only reference resources to ``server``."""
    active_set = frozenset(active_tools) if active_tools is not None else None

    def _prompt_enabled(name: str) -> bool:
        return active_set is None or _PROMPT_REQUIRED_TOOLS[name] <= active_set

    def _has_tool(name: str) -> bool:
        return active_set is None or name in active_set

    if _prompt_enabled("design_fixed_or_utility_pv"):
        @server.prompt(name="design_fixed_or_utility_pv",
                       description="Step-by-step workflow to design and simulate a fixed-plane, ground sheds, or single-axis tracker PV plant (mono or bifacial).")
        def design_fixed_or_utility_pv(location: str, target_dc_kw: str = "1000", scope: str = "ground_tracker", bifacial: str = "true") -> str:
            return (
                f"Design and simulate a {target_dc_kw} kWp PV plant at {location} (scope={scope}, bifacial={bifacial}) using the PVsyst CLI MCP tools:\n"
                "1. Call `pvsyst_capabilities` and `pvsyst_license_info` to confirm CLI readiness and quota.\n"
                "2. Call `pvsyst_resolve_location` for the target location and `pvsyst_list_components` for available PAN/OND files.\n"
                "   Note: if bifacial=true, verify the loose .PAN declares bifaciality (Flags bit 23 / $00800000).\n"
                "3. Call `pvsyst_suggest_sizing` (or pass `sizing_mode='auto_from_components'` directly in `pvsyst_simulate_design`) to derive a safe string/MPPT/inverter layout.\n"
                "4. Run `pvsyst_simulate_design(..., dry_run=True)` first to inspect planned files, sizing checks, and weather plan; once `ready`/`ready_for_weather`, execute with `dry_run=False`.\n"
                "5. Summarize annual E_Grid, PR, specific yield, bifacial rear gain (if enabled), and any diagnostic warnings."
            )

    if _prompt_enabled("design_rooftop_3d_pv"):
        @server.prompt(name="design_rooftop_3d_pv",
                       description="Step-by-step workflow to model a 3D house/rooftop PV system with obstacles and module-level shading.")
        def design_rooftop_3d_pv(location: str, roof_description: str, shading_mode: str = "module_layout") -> str:
            return (
                f"Build and simulate a 3D rooftop PV system at {location} ({roof_description}) with shading_mode={shading_mode}:\n"
                "1. Check `pvsyst_capabilities` and `pvsyst_license_info`.\n"
                "2. Prepare workspace weather files: `pvsyst_resolve_location` -> `pvsyst_acquire_weather(prepare=True, dry_run=False)`.\n"
                "3. List available PAN/OND files with `pvsyst_list_components`.\n"
                "4. Construct planar upward-facing roof meshes (`house.kind='mesh'`), PV table placements (`layout`), surrounding `obstacles`, and optional `string_layout`.\n"
                "5. Call `pvsyst_run_house_task` without `source_project`/`source_variant` (zero-template synthesis) with `dry_run=True` first, then `dry_run=False, confirm=True`.\n"
                "6. Report annual E_Grid, PR, shading losses (`GlobShd`/`ShdElec`), and any diagnostics."
            )

    if _prompt_enabled("design_pv_with_storage"):
        @server.prompt(name="design_pv_with_storage",
                       description="Step-by-step workflow to add load profiles and AC-coupled battery storage to a PV project and compare strategies.")
        def design_pv_with_storage(project: str, variant: str = "VC0", storage_strategy: str = "peak_shaving") -> str:
            strategy = storage_strategy.strip().lower()
            compare_step = "`pvsyst_read_results(compare_to=...)`"
            has_load_prep = _has_tool("pvsyst_prepare_load_profile")
            if strategy == "peak_shaving":
                return (
                    f"Add AC-coupled battery storage ({storage_strategy}) to {project}/{variant}:\n"
                    "1. Inspect the baseline via `pvsyst_project_handoff(project, variant)` to confirm the source variant "
                    "has no self-consumption `pvLoad` block (PVsyst rejects PeakShaving paired with a self-consumption load), "
                    "and list batteries via `pvsyst_list_components(component_type='BTR', library='builtin')`.\n"
                    "2. Do not attach a load profile and omit `load_manifest_name` when creating `peak_shaving` storage.\n"
                    "3. Create the storage variant via `pvsyst_create_grid_storage_system` (`storage={'strategy': 'peak_shaving', ...}`, omitting `load_manifest_name`; preview with `dry_run=True` then execute with `dry_run=False`).\n"
                    f"4. Build a storage SFI with `pvsyst_build_sfi(variables='grid_storage')`, run `pvsyst_run_simulation`, and compare against baseline using {compare_step}."
                )
            if strategy in ("self_consumption", "weak_grid"):
                extra = " and supply a matching `availability` profile" if strategy == "weak_grid" else ""
                load_step = (
                    f"2. Prepare an hourly load profile via `pvsyst_prepare_load_profile` (hourly CSV in `UserData` -> manifest in `Results`) and record its `load_manifest_name` (required for `{strategy}`{extra}).\n"
                    if has_load_prep
                    else f"2. `{strategy}` requires an existing `load_manifest_name` in `Results`{extra}; if no manifest exists yet, enable `PVSYST_TOOL_GROUPS=all` (or include `expert`) to run `pvsyst_prepare_load_profile` first (or use `peak_shaving` / `power_shift` directly on default tools).\n"
                )
                return (
                    f"Add load and AC-coupled battery storage ({storage_strategy}) to {project}/{variant}:\n"
                    "1. Inspect the baseline via `pvsyst_project_handoff(project, variant)` and available batteries via `pvsyst_list_components(component_type='BTR', library='builtin')`.\n"
                    f"{load_step}"
                    "3. Create the storage variant via `pvsyst_create_grid_storage_system` passing `load_manifest_name` (`dry_run=True` then `dry_run=False`).\n"
                    f"4. Build a storage SFI with `pvsyst_build_sfi(variables='grid_storage')`, run `pvsyst_run_simulation`, and compare against baseline using {compare_step}."
                )
            load_hint = (
                "prepare an hourly load via `pvsyst_prepare_load_profile` and pass `load_manifest_name`"
                if has_load_prep
                else "pass an existing `load_manifest_name` (enable `PVSYST_TOOL_GROUPS=all`/`expert` for `pvsyst_prepare_load_profile` if creating a new one)"
            )
            return (
                f"Add AC-coupled battery storage ({storage_strategy}) to {project}/{variant}:\n"
                "1. Inspect the baseline via `pvsyst_project_handoff(project, variant)` and available batteries via `pvsyst_list_components(component_type='BTR', library='builtin')`.\n"
                f"2. Load binding depends on strategy: for `self_consumption` or `weak_grid`, {load_hint}; for `peak_shaving`, use a source variant without `pvLoad` and omit `load_manifest_name`; for `power_shift`, a load is optional.\n"
                "3. Create the storage variant via `pvsyst_create_grid_storage_system` (`dry_run=True` then `dry_run=False`).\n"
                f"4. Build a storage SFI with `pvsyst_build_sfi(variables='grid_storage')`, run `pvsyst_run_simulation`, and compare against baseline using {compare_step}."
            )

    if _prompt_enabled("diagnose_and_optimize_simulation"):
        @server.prompt(name="diagnose_and_optimize_simulation",
                       description="Audit a completed simulation CSV + variant parameters for anomalies (clipping, overvoltage, shading, storage) and propose targeted fixes.")
        def diagnose_and_optimize_simulation(project: str, variant: str, csv_name: str) -> str:
            remedy_tools = ["`pvsyst_run_engineering_task`", "`pvsyst_run_batch_sweep`"]
            if _has_tool("pvsyst_optimize_variant"):
                remedy_tools.insert(0, "`pvsyst_optimize_variant`")
            if _has_tool("pvsyst_update_variant_parameters"):
                remedy_tools.append("`pvsyst_update_variant_parameters`")
            return (
                f"Audit simulation results `{csv_name}` for `{project}/{variant}`:\n"
                "1. Read variant state with `pvsyst_get_variant_parameters` or `pvsyst_project_handoff`.\n"
                "2. Summarize key columns with `pvsyst_read_results` and run `pvsyst_diagnose_results` to inspect PR, inverter limits (`IL_Vmax`, `IL_Vmin`, `IL_Pmax`, `IL_Imax`), shading (`GlobShd`, `ShdElec`), and grid/storage losses.\n"
                "3. Map each anomaly back to concrete `.VC0` parameters (e.g., `NModSerie`, DC/AC ratio, pitch/tilt, storage schedule).\n"
                f"4. Propose and verify an isolated revised variant ({', '.join(remedy_tools)}) and compare before/after performance."
            )

    register_schema_resources(server)

    @server.resource("pvsyst://guide/workflows", name="pvsyst_workflows_guide", title="PVsyst CLI MCP Workflow Playbook",
                     description="End-to-end recipes for fixed, utility ground/bifacial, 3D rooftop, and storage simulations.", mime_type="text/markdown")
    def workflows_guide() -> str:
        return WORKFLOW_GUIDE_MD

    @server.resource("pvsyst://guide/variables", name="pvsyst_variables_guide", title="PVsyst SFI Variable Groups & Report Pages",
                     description="Available VAR_GROUPS presets for pvsyst_build_sfi and supported PDF report_pages tokens.", mime_type="text/markdown")
    def variables_guide() -> str:
        return _variables_guide_md()

    def _active_workspace() -> Path | None:
        raw = runtime.config.workspace if runtime else os.environ.get("PVSYST_WORKSPACE", "").strip()
        return Path(raw).resolve() if (raw and Path(raw).is_dir()) else None

    def _live_files(folder: Path):
        try:
            for entry in folder.iterdir():
                try:
                    info = entry.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    yield entry, info
        except (FileNotFoundError, NotADirectoryError):
            return

    @server.resource("pvsyst://workspace/projects", name="pvsyst_workspace_projects", title="Workspace Projects & Variants",
                     description="Live read-only JSON summary of PVsyst projects and variants in the configured PVSYST_WORKSPACE.", mime_type="application/json")
    def workspace_projects_resource() -> str:
        ws = _active_workspace()
        if ws is None:
            return json.dumps({"configured": False, "projects": []}, ensure_ascii=False, indent=2)
        proj_dir = ws / "Projects"
        items = []
        if proj_dir.is_dir():
            prjs: list[Path] = []
            variants_by_stem: dict[str, list[str]] = {}
            for entry, _ in _live_files(proj_dir):
                suf = entry.suffix.lstrip(".")
                if suf.lower() == "prj":
                    prjs.append(entry)
                elif VARIANT_ID_RE.fullmatch(suf):
                    variants_by_stem.setdefault(entry.stem.casefold(), []).append(suf.upper())
            for prj in sorted(prjs)[:200]:
                items.append({"project": prj.name, "variants": sorted(variants_by_stem.get(prj.stem.casefold(), ()))})
        return json.dumps({"configured": True, "workspace": str(ws), "projects": items}, ensure_ascii=False, indent=2)

    @server.resource("pvsyst://workspace/components", name="pvsyst_workspace_components", title="Workspace Components Catalog",
                     description="Live read-only JSON catalog of loose PAN, OND, BTR, and GEN components with cached electrical metadata.", mime_type="application/json")
    def workspace_components_resource() -> str:
        ws = _active_workspace()
        if ws is None:
            return json.dumps({"configured": False, "components": {}}, ensure_ascii=False, indent=2)
        from pvsyst_auto.components.store import ComponentStore
        comp = ComponentStore(ws)
        catalog = {}
        for kind in ("PAN", "OND", "BTR", "GEN"):
            try:
                catalog[kind] = comp.list(kind, "workspace", limit=100).get("items", [])
            except Exception:
                catalog[kind] = []
        return json.dumps({"configured": True, "workspace": str(ws), "components": catalog}, ensure_ascii=False, indent=2)

    @server.resource("pvsyst://workspace/results", name="pvsyst_workspace_results", title="Workspace Simulation Results & Reports",
                     description="Recent CSV, PDF, HTML, XLSX, JSON manifests, and ZIP handover packages in Results/ and UserHourly/.", mime_type="application/json")
    def workspace_results_resource() -> str:
        ws = _active_workspace()
        if ws is None:
            return json.dumps({"configured": False, "files": []}, ensure_ascii=False, indent=2)
        entries = []
        for folder in ("Results", "UserHourly"):
            for p, info in _live_files(ws / folder):
                if p.suffix.lower() in {".csv", ".pdf", ".html", ".xlsx", ".json", ".zip"}:
                    entries.append({"folder": folder, "name": p.name, "bytes": info.st_size, "mtime": round(info.st_mtime, 3)})
        entries.sort(key=lambda item: -item["mtime"])
        return json.dumps({"configured": True, "workspace": str(ws), "files": entries[:100]}, ensure_ascii=False, indent=2)

    # Zero-new-tool MCP App interactive 3D / 8760h preview resources (SEP-1865)
    from pvsyst_auto._accel import EXPECTED_RUST_CORE_VERSION as app_version
    _MCP_APP_MIME = "text/html;profile=mcp-app"
    _MCP_APP_RES_META = {"ui": {"prefersBorder": False}}
    _EMPTY_PREVIEW_HTML = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>PVsyst 3D Preview</title></head>"
        "<body style='font-family:system-ui,sans-serif;padding:24px;color:#334155;'>"
        "<div id='mcpRefreshBanner' style='display:none;background:#0ea5e9;color:#082f49;padding:6px 12px;border-radius:6px;margin-bottom:12px;font-weight:600;'></div>"
        "<h3>PVsyst Interactive 3D &amp; 8760h Preview</h3>"
        "<p>Run <code>pvsyst_simulate_design(..., preview_html_name=...)</code> or "
        "<code>pvsyst_generate_report(..., interactive_3d_name=...)</code> to populate this MCP App view.</p>"
        "<script>if(window.parent&&window.parent!==window){window.addEventListener('message',e=>{const m=e&&e.data;if(!m||m.jsonrpc!=='2.0')return;"
        "if(m.id===1&&m.result)window.parent.postMessage({jsonrpc:'2.0',method:'ui/notifications/initialized',params:{}},'*');"
        "else if(m.method==='ping'&&m.id!==undefined)window.parent.postMessage({jsonrpc:'2.0',id:m.id,result:{}},'*');"
        "else if(m.method==='ui/notifications/tool-result'&&m.params){const sc=m.params.structuredContent||{};const u=(m.params._meta&&m.params._meta.ui&&m.params._meta.ui.resourceUri)||sc.mcp_app_resource_uri||sc.preview_html_name||sc.interactive_3d_preview_name||'';"
        "const b=document.getElementById('mcpRefreshBanner');if(b&&u){b.style.display='block';b.setAttribute('data-mcp-resource-uri',String(u));b.textContent='Preview ready: '+u+' (re-read resource to render)';}}});"
        f"window.parent.postMessage({{jsonrpc:'2.0',id:1,method:'ui/initialize',params:{{protocolVersion:'2026-01-26',appInfo:{{name:'pvsyst-preview',version:{json.dumps(app_version)}}},appCapabilities:{{}}}}}},'*');}}</script>"
        "</body></html>"
    )

    def _read_preview_html_safe(preview_name: str | None = None) -> str:
        ws = _active_workspace()
        if ws is None:
            return _EMPTY_PREVIEW_HTML
        res_raw = ws / "Results"
        if res_raw.is_symlink() or not res_raw.is_dir():
            return _EMPTY_PREVIEW_HTML
        res_dir = res_raw.resolve()
        if not res_dir.is_relative_to(ws):
            return _EMPTY_PREVIEW_HTML
        if preview_name is not None:
            from pvsyst_auto.project.paths import safe_filename, workspace_file
            try:
                target = workspace_file(ws, "Results", safe_filename(preview_name, ".html"), ".html")
                info = target.lstat()
                if stat.S_ISREG(info.st_mode) and target.resolve().is_relative_to(res_dir) and info.st_size <= 10 * 1024 * 1024:
                    txt = target.read_text(encoding="utf-8", errors="replace")
                    if 'id="view3d"' in txt and "render3D()" in txt:
                        return txt
            except (ValueError, OSError):
                pass
            return _EMPTY_PREVIEW_HTML
        # Strictly serve only workspace-confined standalone 3D/8760h preview HTMLs (never symlinks or arbitrary reports)
        htmls = []
        for p, info in _live_files(res_dir):
            if p.suffix.lower() != ".html" or info.st_size > 10 * 1024 * 1024:
                continue
            try:
                if p.resolve().is_relative_to(res_dir):
                    htmls.append((info.st_mtime, p))
            except FileNotFoundError:
                continue
        htmls.sort(key=lambda item: item[0], reverse=True)
        for _, p in htmls[:15]:
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
                if 'id="view3d"' in txt and "render3D()" in txt:
                    return txt
            except OSError:
                continue
        return _EMPTY_PREVIEW_HTML

    @server.resource("ui://pvsyst/preview/latest", name="pvsyst_preview_latest", title="PVsyst 3D & 8760h Interactive Preview",
                     description="Self-contained zero-CDN interactive 3D terrain/shadow & 8760h energy/spot-BESS preview rendered as an MCP App.",
                     mime_type=_MCP_APP_MIME, meta=_MCP_APP_RES_META)
    def preview_latest_app() -> str:
        return _read_preview_html_safe(None)

    @server.resource("ui://pvsyst/preview/{preview_name}", name="pvsyst_preview_by_name", title="PVsyst Named 3D & 8760h Preview",
                     description="Serve a specific workspace/Results/*.html standalone preview inside an MCP App frame.",
                     mime_type=_MCP_APP_MIME, meta=_MCP_APP_RES_META)
    def preview_named_app(preview_name: str) -> str:
        return _read_preview_html_safe(preview_name)

    if _prompt_enabled("ci_bess_feasibility_study"):
        @server.prompt(name="ci_bess_feasibility_study",
                       description="End-to-end C&I PV+BESS feasibility workflow with two-part demand tariff, TOU PowerShift scheduling, sizing optimization, sensitivity analysis, and bilingual Plotly HTML report.")
        def ci_bess_feasibility_study(location: str, target_dc_kw: str = "500", language: str = "zh") -> str:
            return (
                f"Run a complete C&I PV+BESS feasibility study for a {target_dc_kw} kWp plant at {location} (language={language}):\n"
                "1. Inspect workspace readiness with `pvsyst_capabilities`, `pvsyst_license_info`, and resources `pvsyst://workspace/components` and `pvsyst://workspace/projects`.\n"
                "2. Resolve location (`pvsyst_resolve_location`) and select commercial PAN/OND/BTR components via `pvsyst_list_components`; if a named model is missing or specs are incomplete, proactively search the web for the official manufacturer datasheet (PDF/spec sheet) and synthesize cited files via zero-template `pvsyst_build_sourced_component` (re-check any `defaulted_fields` / `recommended_web_queries`).\n"
                "3. Run `pvsyst_run_feasibility_study(spec=..., dry_run=True)` with `auto_tou_schedule=True` to preview the full execution graph (weather, PV/BESS simulation, diagnostics, two-part demand + TOU economics, sensitivity tornado, optional BESS sizing sweep, and interactive Plotly HTML report), then execute with `dry_run=False, confirm=True`.\n"
                "4. Present annual yield, PR, demand peak shaving savings, NPV, IRR, LCOE, payback, sensitivity drivers, and the generated HTML report path."
            )

    if _prompt_enabled("optimize_bess_sizing"):
        @server.prompt(name="optimize_bess_sizing",
                       description="Two-stage hybrid PV+BESS sizing optimization workflow (fast pure-Python grid sweep + optional Stage 2 PVsystCLI verification).")
        def optimize_bess_sizing_prompt(baseline_csv: str, installed_dc_kw: str = "500", rank_by: str = "npv") -> str:
            return (
                f"Optimize battery capacity (kWh) and PCS power (kW) for `{baseline_csv}` ({installed_dc_kw} kWp, rank_by={rank_by}):\n"
                "1. Confirm the baseline CSV and available load/TOU/demand-charge tariff parameters.\n"
                "2. Run `pvsyst_optimize_bess_sizing` Stage 1 (`verify_top_k=0`, `dry_run=True`) across candidate `bess_kwh_values` and `pcs_kw_values` (including `0` for PV-only baseline) to inspect ranked KPIs, Pareto frontier, and 2D heatmap.\n"
                "3. Optionally run Stage 2 (`verify_top_k=1..3`, `dry_run=False`, `confirm=True`) with a loose or zero-template Li-ion `.BTR` to reconcile fast-model estimates against exact `PVsystCLI` simulations.\n"
                "4. Embed the resulting `bess_optimization` dict into `pvsyst_generate_report` to render the interactive heatmap and Pareto chart."
            )


_default_server: ProjectServer | None = None
_default_lock = Lock()


def _configured_groups() -> str | None:
    return os.environ.get("PVSYST_TOOL_GROUPS", os.environ.get("PVSYST_MCP_TOOL_GROUPS"))


def resolve_lazy_attr(mod_globals: dict[str, Any], name: str, module_path: str) -> Any:
    """Load an optional workflow on demand, respecting an explicit adapter binding."""
    if name in mod_globals:
        return mod_globals[name]
    return getattr(import_module(module_path), name)


_VERBATIM_ERRORS = (ValueError, FileNotFoundError, FileExistsError, PVsystError)
_REPORTED_ERRORS = (ValueError, OSError, PVsystError)


def _tool_error(exc: Exception) -> ToolError:
    if isinstance(exc, PVsystError):
        from pvsyst_auto.native.error_diagnosis import format_diagnosis_suffix
        return ToolError(str(exc) + format_diagnosis_suffix(getattr(exc, "diagnosis", None)))
    if isinstance(exc, _VERBATIM_ERRORS):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


_REPLAY = "pvsyst_run_simulation"
_REVISION = "pvsyst_run_engineering_task"
_DESIGN = "pvsyst_simulate_design"


class SimulationPreflightError(ValueError):
    """Input rejected before native dispatch."""


def simulation_preflight(check):
    @wraps(check)
    def validate(*args, **kwargs):
        try:
            return check(*args, **kwargs)
        except _REPORTED_ERRORS as error:
            raise SimulationPreflightError(str(_tool_error(error))) from error
    return validate


class _RequestError(ToolError):
    """A JSON receipt on the existing MCP error channel."""


def _blocked(request, issues):
    result = {"status": "blocked", "stage": "preflight", "native_consumption_verified": False, "issues": issues}
    return {**result, **native_receipt(request, result)}


class _RequestServer(ProjectServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            cause = error.__cause__
            if isinstance(cause, _RequestError):
                raise cause from None
            if name not in (_REPLAY, _REVISION, _DESIGN) or not isinstance(arguments, dict) or not cause:
                raise
            request = arguments if name == _REPLAY else arguments.get("spec")
            if not isinstance(request, dict):
                request = {}
            if isinstance(cause, ValidationError) and cause.title == name + "Arguments":
                from pvsyst_auto.workflows._inspection_evidence import design_issues, replay_issues, revision_issues
                issues = [{"field": ".".join(map(str, item["loc"])).removeprefix("spec."), "message": item["msg"]}
                          for item in cause.errors(include_input=False, include_url=False)]
                invalid = {row["field"] for row in issues}
                if name == _REPLAY:
                    workspace = self.runtime.config.workspace
                    resolve = partial(workspace_file, workspace) if workspace else workspace_path
                    valid = {key: value for key, value in request.items() if key not in invalid}
                    extra = [] if "job_id" in request else replay_issues(valid, resolve)
                else:
                    extra = (revision_issues if name == _REVISION else design_issues)(request)
                issues.extend(item for item in extra if item["field"] not in invalid)
                result = _blocked(arguments if arguments.get("job_id") is not None else request, issues)
            elif name != _DESIGN:
                result = {"status": "uncertain", "issues": [{"field": "run", "message": str(cause)}]}
                result.update(native_receipt(request, result))
            else:
                raise
            raise ToolError(json.dumps(result, ensure_ascii=False)) from None


def _checked_request(func, arguments):
    from pvsyst_auto.workflows._inspection_evidence import design_issues, replay_issues, revision_issues

    name = func.__name__
    spec = arguments.get("spec")
    if name == _DESIGN and arguments.get("job_id") is not None:
        return func(**arguments)
    if name == _REPLAY:
        request = arguments
        issues = [] if request.get("job_id") is not None else replay_issues(request, workspace_path)
    elif spec is not None:
        request = spec.model_dump(exclude_none=True, exclude_unset=True)
        issues = (revision_issues if name == _REVISION else design_issues)(request)
    else:
        return func(**arguments)
    if issues:
        result = _blocked(request, issues)
        if name == _REPLAY:
            raise _RequestError(json.dumps(result, ensure_ascii=False))
        return {**result, "dry_run": arguments.get("dry_run", True)}
    try:
        result = func(**arguments)
    except SimulationPreflightError as error:
        result = _blocked(request, [{"field": "simulation", "message": str(error)}])
        raise _RequestError(json.dumps(result, ensure_ascii=False)) from None
    if name != _DESIGN and not (name == _REVISION and "decision" in result):
        result = {**result, **native_receipt(request, result)}
    return result


def categorized_tool(meta: dict[str, Any] | None = None):
    """Label MCP descriptions without changing established wire-level tool names."""
    def register(func):
        category = TOOL_CATEGORY[func.__name__]
        signature = inspect.signature(func)
        params = frozenset(name for name in signature.parameters if name != "ctx")

        @wraps(func)
        def guarded(*args, **kwargs):
            try:
                if func.__name__ in (_REPLAY, _REVISION, _DESIGN):
                    return order_response_keys(_checked_request(func, signature.bind(*args, **kwargs).arguments))
                return order_response_keys(func(*args, **kwargs))
            except _REPORTED_ERRORS as exc:
                raise _tool_error(exc) from None

        description = f"[{category}] {inspect.getdoc(func)}"
        func.tool_definition = (description, guarded, params, meta)
        return func

    return register


def _build_server(tool_groups: str | None, runtime: Runtime | None) -> ProjectServer:
    groups = resolve_tool_groups(tool_groups)
    names = tool_names_for_groups(groups)
    modules = [import_module(f".{mod}", __package__) for mod in import_modules_for_groups(groups)]
    server = _RequestServer(build_server_instructions(names), runtime, groups)
    register_guidance(server, active_tools=names, runtime=runtime)
    for name in sorted(names):
        owners = [vars(module)[name] for module in modules if name in vars(module)
                  and getattr(vars(module)[name], "__module__", None) == module.__name__]
        if len(owners) != 1 or not hasattr(owners[0], "tool_definition"):
            raise RuntimeError(f"Expected one registered tool definition for {name}")
        description, guarded, params, meta = owners[0].tool_definition
        server.accepted_arguments[name] = params
        server.add_tool(guarded, name=name, description=description, meta=meta)
    return server


def create_mcp_server(tool_groups: str | None = None, *, config: ServerConfig | None = None) -> MCPServer:
    """Bind tools and resources to one server. Capture environment paths once when config is omitted."""
    return _build_server(tool_groups, Runtime(config or ServerConfig.from_environment()))


def cli() -> PVsystCLI:
    """Factory servers own a client. Legacy direct Python callers follow environment changes."""
    global _cli, _cli_key, _cli_owner
    runtime = current_runtime.get()
    if runtime is not None:
        return runtime.client()
    with _cli_init_lock:
        key = (os.environ.get("PVSYST_CLI"), os.environ.get("PVSYST_WORKSPACE"))
        if _cli is None or (_cli is _cli_owner and _cli_key != key):
            _cli = _cli_owner = None
            _cli_key = None
            _cli = _cli_owner = PVsystCLI(*key)
            _cli_key = key
        return _cli


def components():
    from pvsyst_auto.components.store import ComponentStore
    current = cli()
    runtime = current_runtime.get()
    configured = runtime.config.builtin_components if runtime else os.environ.get("PVSYST_BUILTIN_COMPONENTS")
    if configured:
        builtin = Path(configured).resolve(strict=True)
        if not builtin.is_dir() or builtin.name != "ComposPV":
            raise ValueError("PVSYST_BUILTIN_COMPONENTS must be a ComposPV directory")
    else:
        data_ro = current.cli.parent / "DataRO"
        candidates = sorted(path / "ComposPV" for path in data_ro.iterdir() if path.is_dir() and (path / "ComposPV").is_dir()) if data_ro.is_dir() else []
        if len(candidates) > 1:
            raise ValueError("Multiple DataRO component libraries; set PVSYST_BUILTIN_COMPONENTS")
        builtin = candidates[0] if candidates else None
    return ComponentStore(current.workspace, builtin, current._lock)


def component_call(method: str, *args, **kwargs) -> dict:
    try:
        return getattr(components(), method)(*args, **kwargs)
    except _REPORTED_ERRORS as exc:
        raise _tool_error(exc) from None


def variant_store():
    from pvsyst_auto.project.variants import VariantStore
    store = components()
    return VariantStore(store.workspace, store, store.lock)


def variant_call(method: str, *args, **kwargs) -> dict:
    try:
        return getattr(variant_store(), method)(*args, **kwargs)
    except _REPORTED_ERRORS as exc:
        raise _tool_error(exc) from None


def workspace_path(folder: str, filename: str, extension: str) -> Path:
    """Allow a filename only within a named directory of the configured workspace."""
    return workspace_file(cli().workspace, folder, filename, extension)


def optional_path(folder: str, filename: str, extension: str) -> Path | None:
    return workspace_path(folder, filename, extension) if filename else None


def simulation_csv_path(filename: str) -> Path | None:
    """Accept a bare single-run output name while preserving workspace checks."""
    if not filename:
        return None
    if filename not in (".", "..") and not filename.endswith(".") and not Path(filename).suffix:
        filename += ".csv"
    return workspace_path("Results", filename, ".csv")


def result_path(folder: str, csv_name: str, *, allow_user_data: bool = False) -> Path:
    if folder not in ("Results", "UserHourly") and not (allow_user_data and folder == "UserData"):
        if allow_user_data:
            raise ValueError("Meter folder must be Results, UserHourly or UserData")
        raise ValueError("Results folder must be Results or UserHourly")
    return workspace_path(folder, csv_name, ".csv")


def load_active_tools() -> MCPServer:
    """Lazy compatibility server for direct, environment-driven Python use."""
    global _default_server
    with _default_lock:
        if _default_server is None:
            _default_server = _build_server(_configured_groups(), None)
        return _default_server


def __getattr__(name: str):
    if name == "mcp":
        return load_active_tools()
    if name == "ACTIVE_TOOL_GROUPS":
        return load_active_tools().tool_groups
    if name == "ACTIVE_TOOL_NAMES":
        return frozenset(load_active_tools().accepted_arguments)
    raise AttributeError(name)


def main():
    create_mcp_server(_configured_groups()).run(transport="stdio")


if __name__ == "__main__":
    from pvsyst_auto.api.context import main as _run_main
    _run_main()

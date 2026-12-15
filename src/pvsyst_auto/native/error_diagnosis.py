"""Structured PVsystCLI 8.1.x error fingerprint classifier and self-healing diagnostics."""
from __future__ import annotations

import re
from typing import Any

_RULES: tuple[tuple[str, str, re.Pattern[str], str, str], ...] = (
    (
        "BTR_BATTERY_IN_ERROR",
        "storage_battery",
        re.compile(
            r"selected battery is in error|battery current limitation|battery.*in error|"
            r"nbattserie.*error|btr.*invalid|exceeds 160\s*v",
            re.IGNORECASE,
        ),
        "PVsystCLI rejected the configured .BTR hardware or battery bank power/voltage envelope "
        "(common causes: Category=BatteryModule with single-block voltage > 85 V [> ~21S NMC / 25S LFP], "
        "NCellSerie=1 with NBlockSerie > 1, or AC power exceeding bank current limits).",
        "Rebuild the .BTR with 2 <= NCellSerie <= 21(NMC)/25(LFP) (<= 80 V/block) factored into NBlockSerie, "
        "or model a smaller module and set variant NBattSerie > 1 (or pass battery.target_usable_kwh).",
    ),
    (
        "SHADING_AREA_SMALLER_THAN_PV",
        "shading_geometry",
        re.compile(
            r"shading scene.*area.*(smaller|lower)|area of the 3d.*(smaller|lower)|"
            r"collector area.*smaller|exceeding its 3d collector area|not enough.*area.*shading",
            re.IGNORECASE,
        ),
        "Electrical PV module area exceeds the 3D shading scene's available collector area (overall or on a specific orientation cluster).",
        "Call pvsyst_suggest_sizing(pvc_name=...) to inspect per-orientation max_modules and emit area-compliant spec.subarrays, or enlarge 3D tables.",
    ),
    (
        "ORIENTATION_MISMATCH_OR_LIMIT",
        "orientation_binding",
        re.compile(
            r"orientation.*(mismatch|not defined|does not match|inconsistent)|"
            r"more than 8 orientations|exceeds.*8 orientations",
            re.IGNORECASE,
        ),
        "Variant orientation definitions do not match the 3D scene orientations or exceed PVsyst's 8-orientation ceiling.",
        "Adjust pvc_orientation_tolerance_deg (e.g. 3.0 -> 5.0 deg) and verify orientation_id clusters with pvsyst_suggest_sizing(pvc_name=...).",
    ),
    (
        "METEO_CALENDAR_OR_FILE_ERROR",
        "weather_meteo",
        re.compile(
            r"meteo.*(not found|invalid|error|failed)|weather.*(year|calendar|mismatch)|"
            r"convert-meteo.*failed|create-site.*failed|sub-?hour.*meteo",
            re.IGNORECASE,
        ),
        "Weather .MET/.SIT input is missing, invalid, mismatched to the requested simulation year, or failed PVsyst meteo conversion.",
        "Re-acquire or prepare weather via pvsyst_acquire_weather(..., prepare=true) or pvsyst_prepare_weather and confirm met_declarations.valid=true.",
    ),
    (
        "COMPONENT_MISSING_OR_INVALID",
        "component_library",
        re.compile(
            r"(not found|unable to (load|open|read)|missing).*\.(pan|ond|btr|gen|rlt)|"
            r"\.(pan|ond|btr|gen|rlt).*(not found|missing|invalid|error|unable to load)|"
            r"(pvmodule|inverter|converter).*(error|invalid|missing)",
            re.IGNORECASE,
        ),
        "Referenced component file (.PAN/.OND/.BTR/.GEN/.RLT) is missing from ComposPV/ or failed PVsyst native validation.",
        "Verify exact filename via pvsyst_list_components or rebuild with pvsyst_build_sourced_component(dry_run=true) and inspect validation errors.",
    ),
    (
        "INVERTER_OVERLOAD_OR_SIZING",
        "electrical_sizing",
        re.compile(
            r"strongly (under|over)sized|vabsmax|voc.*exceeds|power\s*sharing.*error|"
            r"inverter.*overload|mppt.*current.*exceed",
            re.IGNORECASE,
        ),
        "Inverter DC/AC sizing is out of bounds (strongly under/oversized), string cold-Voc exceeds VAbsMax/VMaxIEC, per-MPPT current is exceeded, or PowerSharingInverterId allocation is invalid.",
        "Run pvsyst_suggest_sizing to recompute cold-Voc-safe string length, balanced DC/AC ratio, and valid power_sharing_inverter_id allocations.",
    ),
    (
        "LICENSE_OR_TRIAL_BLOCKED",
        "license",
        re.compile(
            r"license.*(error|invalid|expired|missing|not activated)|trial.*expired|"
            r"no remaining trial executions|activation.*failed",
            re.IGNORECASE,
        ),
        "PVsystCLI license is missing, expired, deactivated, or has zero remaining trial executions.",
        "Call pvsyst_license_info to verify license state/quota, or use pvsyst_license_sync / pvsyst_license_activate.",
    ),
    (
        "WINDOW_CREATION_REQUIRED",
        "headless_cli",
        re.compile(
            r"allow[-_]window[-_]creation|window creation|cannot open.*window|gui.*required",
            re.IGNORECASE,
        ),
        "This PVsystCLI operation (such as 3D shading recomputation) requires desktop window creation, which was disabled.",
        "Re-run on an interactive Windows desktop session with allow_window_creation=true.",
    ),
    (
        "WORKSPACE_QUEUE_TIMEOUT",
        "runtime_queue",
        re.compile(r"Timed out waiting for the PVsystCLI workspace(?: settings)? lock", re.IGNORECASE),
        "The workspace or shared Windows profile was busy. This request did not start a CLI process.",
        "Retry after the other task finishes or increase the queue timeout.",
    ),
    (
        "OUTPUT_ARTIFACT_MISSING_OR_LOCKED",
        "runtime_io",
        re.compile(
            r"did not create|output.*(missing|not created)|timed?\s*out|"
            r"sharing violation|permission denied|being used by another process",
            re.IGNORECASE,
        ),
        "PVsystCLI timed out, exited without writing the expected CSV/PDF output, or hit an OS file lock.",
        "Close any open PVsyst GUI or Excel window locking Results/, pick a fresh output filename, and retry.",
    ),
)


def diagnose_pvsyst_cli_error(message: str, diagnostics: str | None = None) -> dict[str, Any] | None:
    """Classify a PVsystCLI error message + diagnostic log into structured root_cause & suggested_fix."""
    combined = f"{message or ''}\n{diagnostics or ''}".strip()
    if not combined:
        return None
    for code, category, pattern, root_cause, suggested_fix in _RULES:
        if m := pattern.search(combined):
            return {
                "error_code": code,
                "category": category,
                "matched_signal": m.group(0)[:120],
                "root_cause": root_cause,
                "suggested_fix": suggested_fix,
            }
    return None


def format_diagnosis_suffix(diagnosis: dict[str, Any] | None) -> str:
    """Format a compact 1-line diagnosis suffix for ToolError text without obscuring the original error."""
    if not isinstance(diagnosis, dict) or not diagnosis.get("error_code"):
        return ""
    return (
        f" [PVSYST_DIAGNOSIS code={diagnosis['error_code']} | "
        f"cause={diagnosis['root_cause']} | fix={diagnosis['suggested_fix']}]"
    )

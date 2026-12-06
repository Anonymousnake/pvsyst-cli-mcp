"""Simulation CSV results inspection, paging, batch parsing, and physics diagnostics."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import StrictInt, StrictStr

from pvsyst_auto.api.context import (
    _maybe_autoload_active_tools,
    categorized_tool,
    resolve_lazy_attr,
    result_path,
    variant_store,
    workspace_path,
)
from pvsyst_auto.api.schemas import StrictNum
from pvsyst_auto.native.cli import (
    is_batch_summary_name,
    parse_batch_results,
    read_result_page,
    summarize_results,
)

_LAZY_EXPORTS = {
    "diagnose_simulation_csv": "pvsyst_auto.engineering.diagnostics",
    "evaluate_verification_gate": "pvsyst_auto.engineering.verification_gate",
    "compare_results": "pvsyst_auto.results",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@categorized_tool()
def pvsyst_read_results(
    csv_name: str,
    columns: str = "E_Grid,PR",
    folder: str = "Results",
    compare_to: str = "",
    compare_folder: str | None = None,
) -> dict:
    """Summarize or diff hourly/sub-hourly SFI result CSVs (use pvsyst_read_rows to page raw rows, pvsyst_diagnose_results for physics loss-chain anomalies, or pvsyst_compare_engineering_scenarios for multi-run reports)."""
    requested = tuple(column.strip() for column in columns.split(",") if column.strip())
    if not 1 <= len(requested) <= 64 or len(set(requested)) != len(requested):
        raise ValueError("Select 1..64 distinct numeric columns")
    if compare_to:
        baseline_folder = folder if compare_folder is None else compare_folder
        result = resolve_lazy_attr(globals(), "compare_results", "pvsyst_auto.results")(
            result_path(baseline_folder, compare_to),
            result_path(folder, csv_name),
            requested,
        )
        result["baseline"]["folder"] = baseline_folder
        result["target"]["folder"] = folder
        return result
    if compare_folder is not None:
        raise ValueError("compare_folder requires compare_to")
    return summarize_results(result_path(folder, csv_name), requested)


@categorized_tool()
def pvsyst_read_rows(
    csv_name: str,
    columns: str = "E_Grid,PR",
    offset: StrictInt = 0,
    limit: StrictInt = 100,
    folder: str = "Results",
) -> dict:
    """Read a bounded page of timestamped rows from Results or batch UserHourly CSVs (use pvsyst_read_results for summary totals)."""
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("Offset must be >= 0 and limit between 1 and 500")
    selected = [s.strip() for s in columns.split(",") if s.strip()]
    return read_result_page(result_path(folder, csv_name), selected, offset, limit)


@categorized_tool()
def pvsyst_read_batch_results(summary_name: str, columns: str = "E_Grid,PR") -> dict:
    """Read SIM_* scenario values from a UserBatch/*Results[_<n>].CSV summary."""
    if not is_batch_summary_name(summary_name):
        raise ValueError("Expected a batch Results.CSV filename")
    target = workspace_path("UserBatch", summary_name, ".csv")
    requested = tuple(s.strip() for s in columns.split(",") if s.strip())
    if not requested:
        raise ValueError("Select at least one batch result column")
    return parse_batch_results(target, requested)


@categorized_tool()
def pvsyst_diagnose_results(
    csv_name: StrictStr,
    folder: Literal["Results", "UserHourly"] = "Results",
    project: StrictStr | None = None,
    variant: StrictStr | None = None,
    thresholds: dict[str, StrictNum] | None = None,
    provenance: dict[StrictStr, Any] | None = None,
    scada_audit: dict[StrictStr, Any] | None = None,
    tx_thermal: dict[StrictStr, Any] | None = None,
) -> dict:
    """Use to audit an SFI simulation CSV for PR anomalies, inverter clipping, voltage/current limits, shading/curtailment, VC0 root causes, and optional IEC 60076-7 transformer thermal or IEC 61724-1 SCADA diagnostics."""
    target = result_path(folder, csv_name)
    store = variant_store() if (project or variant) else None
    _diagnose = resolve_lazy_attr(globals(), "diagnose_simulation_csv", "pvsyst_auto.engineering.diagnostics")
    diag = _diagnose(
        target,
        store=store,
        project=project,
        variant=variant,
        thresholds=thresholds,
    )
    gate_diag = _diagnose(target, store=store, project=project, variant=variant) if thresholds else diag
    if scada_audit is not None or tx_thermal is not None:
        from pvsyst_auto.engineering._om_bridge import enrich_diagnostics_with_om

        ws = variant_store().workspace
        diag = enrich_diagnostics_with_om(
            diag, csv_path=target, workspace=ws, scada_audit=scada_audit, tx_thermal=tx_thermal,
        )
        if thresholds:
            gate_diag = enrich_diagnostics_with_om(
                gate_diag, csv_path=target, workspace=ws, scada_audit=scada_audit, tx_thermal=tx_thermal,
            )
        else:
            gate_diag = diag
    diag["verification_gate"] = resolve_lazy_attr(
        globals(), "evaluate_verification_gate", "pvsyst_auto.engineering.verification_gate"
    )(gate_diag, provenance=provenance)
    return diag


_TOOLS_READY = True
_maybe_autoload_active_tools()

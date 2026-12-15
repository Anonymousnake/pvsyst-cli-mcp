"""Errors raised by the native adapter and launch policy."""
from __future__ import annotations
from pathlib import Path

class PVsystError(RuntimeError):
    """The installed CLI rejected a request or failed to create an artifact."""

    def __init__(self, message: str, diagnostics: str | None = None, launch_diagnostics: list[dict] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.launch_diagnostics = launch_diagnostics
        from pvsyst_auto.native.error_diagnosis import diagnose_pvsyst_cli_error
        self.diagnosis = diagnose_pvsyst_cli_error(message, diagnostics)


class PVsystReportError(PVsystError):
    """Native simulation completed, but the requested PDF report failed."""

    def __init__(self, issue: str, csv: Path | None, diagnostics: str, launches: list[dict], exit_code: int | None):
        self.result = {"status": "report_failed", "stage": "report", "simulation_status": "completed",
                       "report_status": "failed", "report_error": issue, "pdf": None,
                       "csv": str(csv) if csv else None, "exit_code": exit_code,
                       "diagnostics": diagnostics, "launch_diagnostics": launches}
        saved = f" CSV preserved at {csv}." if csv else ""
        message = f"Simulation completed; PDF report failed: {issue}.{saved}"
        super().__init__(f"{message}\n{diagnostics}" if diagnostics else message, diagnostics, launches)

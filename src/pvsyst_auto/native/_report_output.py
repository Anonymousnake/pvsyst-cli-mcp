"""Validate the artifact produced by the native PDF report stage."""
from pathlib import Path

from pvsyst_auto.project.paths import native_path_for_io
from pvsyst_auto.results import verify_pdf_header


def report_issue(path: Path, output: str) -> str | None:
    native_output = output.casefold()
    if "report generation failed" in native_output or ("generating report" in native_output and "fatal error" in native_output):
        return "native report command reported an error"
    try:
        verify_pdf_header(native_path_for_io(path))
    except FileNotFoundError:
        return "PDF file missing"
    except OSError:
        return "PDF file unreadable"
    except ValueError as exc:
        return str(exc)
    return None

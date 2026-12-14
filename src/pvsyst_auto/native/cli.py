"""Typed Windows adapter for installed PVsystCLI 8.0/8.1 releases.

CLI capabilities are discovered from the running executable's own help output.
No PVsyst binaries, licenses, or proprietary project data are included.
"""
from __future__ import annotations

import csv
import locale
import math
import os
import re
import subprocess
import threading
import time
from functools import wraps
from datetime import datetime
from pathlib import Path
from typing import Iterator

from pvsyst_auto.native import _winlaunch
from pvsyst_auto.project.paths import (
    VARIANT_ID_RE, assert_no_pending_synthetic_bootstrap, project_name, project_root,
    native_path_for_io, native_workspace_layout, safe_filename, variant_id, workspace_file, workspace_folder,
    workspace_load_error,
)

VERIFIED_VARIABLES = (
    "viGlobHor", "viGlobInc", "viGlobEff", "viEArray", "viE_Grid", "viPR",
    "viInvLoss", "viIL_Oper", "viIL_Pmin", "viIL_Vmin", "viIL_Pmax", "viILPmxSH", "viIL_Vmax", "viIL_Imax",
)
VAR_GROUPS = {
    "energy": ("viGlobInc", "viGlobEff", "viEArray", "viE_Grid", "viPR"),
    "inverter_losses": ("viInvLoss", "viIL_Oper", "viIL_Pmin", "viIL_Vmin", "viIL_Pmax", "viILPmxSH", "viIL_Vmax", "viIL_Imax"),
    "all_common": (*VERIFIED_VARIABLES, "viEOutInv"),
    "shading": (*VERIFIED_VARIABLES, "viGlobShd", "viShdElec"),
    "soiling": (*VERIFIED_VARIABLES, "viGlobSlg", "viSlgLoss"),
    "grid_limit": (*VERIFIED_VARIABLES, "viPGridLim", "viEGrdLim", "viEUnused", "viEOutInv"),
    "grid_storage": (
        *VERIFIED_VARIABLES, "viE_User", "viEUseful", "viE_Miss", "viE_Avail", "viEBatCh", "viEBatDis",
        "viEFrGrid", "viSOC_Beg", "viSOC_End", "viEArrMPP", "viEDirUse", "viCL_Chrg", "viCL_InvB",
        "viCL_Over", "viEUnused", "viEBatLss", "viE_Solar", "viSolFrac",
    ),
    "bifacial": (*VERIFIED_VARIABLES, "viGlobGnd", "viDiffGnd", "viGlobBak", "viBeamBak", "viDifSBak", "viBmSFBak", "viMismBak", "viPRBifi"),
    "transformers": (*VERIFIED_VARIABLES, "viEOutInv", "viEAcOhmL", "viEMVOhmL", "viEMVTrfL", "viEHVOhmL", "viEHVTrfL"),
    "stand_alone": (
        "viGlobHor", "viGlobInc", "viGlobEff", "viT_Amb", "viEArray", "viE_Avail", "viEUnused",
        "viE_User", "viE_Solar", "viE_Miss", "viE_BkUp", "viBkUp_ON", "viFuelBU", "viEBatCh",
        "viEBatDis", "viEBatLss", "viSOCmean", "viSOC_End", "viT_LOL", "viPr_LOL", "viSolFrac", "viPR",
    ),
}
SFI_TIME_STEPS = {"hour": "Hour", "subhour": "SubHour", "day": "Day", "month": "Month"}
SFI_TEMPLATE = (
    "PVObject_=pvSimulFile\n  Comment={comment}\n  Version=8.0.0\n  Flags=$0001\n  FileNameWr=results.CSV\n"
    "  VarIdentWr={variables},\n  Units=uikW,uiW_m2,uim3_h,uimeterW,\n  TypeValW={type_val_w}\n"
    "  Separator=$003B\n  DecimalSep=$002E\n  NCarCol=6\n  ASCIIFmt=1\n  DatesFmt=1\nEnd of TSimulFich\n"
)
REPORT_PAGES = frozenset(
    "cover summary notes params horizon shadings usersneeds results econeval "
    "circuit losses financialbalance p50p90 carbonbalance predefgraphs".split()
)
REGIONS = frozenset("africa antarctica australia asia europe north_america south_america pacific".split())
WEATHER_WARNING_RE = re.compile(r"\b(warn(?:ing)?s?|caution|shifted|too low|too high|invalid|error)\b", re.I)
_RUN_SIM_INPUTS = (
    ("input-sfi-file", "isf", ".sfi"), ("input-rvt-file", "irf", ".rvt"), ("input-met-file", "imf", ".met"),
    ("input-param-file", "ipf", None), ("batch-params-file", "bpf", ".csv"),
    ("batch-rvt-file", "brf", ".rvt"), ("site", "s", ".sit"),
)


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


def validate_report_pages(pages):
    """Use the native page vocabulary at every entry point, before side effects."""
    if pages is not None and (not isinstance(pages, (list, tuple)) or not pages
            or any(not isinstance(page, str) or page not in REPORT_PAGES for page in pages)):
        raise ValueError("Unknown or empty PDF report page list")


_DEFAULT_REPORT_LANGUAGES = frozenset({"en", "fr", "de", "es", "it", "pt", "tr", "ko", "zh", "ja", "pl", "ru"})


def validate_report_language(cli, report_language: str | None, *, allow_window_creation: bool | None = None) -> None:
    """Validate report_language against the installed CLI's advertised run-simulation list."""
    if report_language is None:
        return
    allowed: set[str] | frozenset[str] = _DEFAULT_REPORT_LANGUAGES
    if callable(getattr(cli, "command_help", None)):
        help_out = cli.command_help("run-simulation", allow_window_creation=allow_window_creation)
        if isinstance(help_out, str) and (langs := re.search(r"Available language:\s*\[([^]]+)\]", help_out)):
            parsed = {tok.strip().strip("'\"") for tok in langs.group(1).split(",") if tok.strip()}
            if parsed:
                allowed = parsed
    if report_language not in allowed:
        raise ValueError(f"Unsupported report language: {report_language}")


def _cli_text(value: str) -> bool:
    """True for a single-line CLI argument without double quotes or control chars."""
    return isinstance(value, str) and not any(c == '"' or ord(c) < 0x20 or ord(c) == 0x7F for c in value)


def _csv_encoding(path: str | os.PathLike) -> str:
    """Detect UTF-8 BOM, strict UTF-8, or legacy PVsyst CP1252 CSV encoding."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1252"


def _is_plain_csv_run(args) -> bool:
    """True only for a bare hourly-CSV numeric simulation."""
    if not args or args[0] != "run-simulation":
        return False
    return any(a.startswith("-ocf:") for a in args) and not any(
        a == "-rst:1" or a.startswith(("-rpf:", "-bpf:", "-brf:")) for a in args
    )


def build_sfi(path: str | os.PathLike, variables: list[str] | str,
              comment: str = "Hourly Results", time_step: str = "hour") -> Path:
    """Create an SFI export definition (hour, subhour, day, or month) from verified groups or vi* identifiers."""
    variables = list(dict.fromkeys(VAR_GROUPS[variables] if isinstance(variables, str) else variables))
    if not variables or any(not re.fullmatch(r"vi[A-Za-z0-9_]+", v) for v in variables):
        raise ValueError("Expected a nonempty list of vi* identifiers")
    if not comment.strip() or "\n" in comment or "\r" in comment:
        raise ValueError("SFI comment must be one nonempty line")
    if not isinstance(time_step, str) or time_step.strip().lower() not in SFI_TIME_STEPS:
        raise ValueError("SFI time_step must be one of: hour, subhour, day, month")
    type_val_w = SFI_TIME_STEPS[time_step.strip().lower()]
    target = Path(path)
    if target.suffix.lower() != ".sfi":
        raise ValueError("SFI destination must end in .sfi")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as file:
        file.write(SFI_TEMPLATE.format(comment=comment, variables=",".join(variables), type_val_w=type_val_w))
    return target


def build_monthly_weather_csv(path: str | os.PathLike, global_h: list[float], temperature: list[float],
                              diffuse_h: list[float] | None = None, wind_velocity: list[float] | None = None) -> Path:
    """Create the 14-row monthly input format required by `create-site`."""
    series = {"GlobH": global_h, "Temp": temperature}
    if diffuse_h is not None:
        series["DiffH"] = diffuse_h
    if wind_velocity is not None:
        series["WindVel"] = wind_velocity
    if any(len(vals) != 12 or any(isinstance(v, bool) or not math.isfinite(v) for v in vals) for vals in series.values()):
        raise ValueError("Every weather series must contain 12 finite monthly values")
    if any(v < 0 for v in global_h) or (diffuse_h is not None and any(d < 0 or d > g for d, g in zip(diffuse_h, global_h))):
        raise ValueError("Monthly irradiation values must be nonnegative and diffuse <= global")
    target = Path(path)
    if target.suffix.lower() != ".csv":
        raise ValueError("Monthly weather destination must end in .csv")
    target.parent.mkdir(parents=True, exist_ok=True)
    units = {"GlobH": "kWh/m2/mth", "Temp": "degC", "DiffH": "kWh/m2/mth", "WindVel": "m/s"}
    with target.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter=";", lineterminator="\n")
        writer.writerow(series)
        writer.writerow([units[name] for name in series])
        writer.writerows(zip(*series.values()))
    return target


def _weather_warnings(text: str) -> list[str]:
    """Select the review-worthy lines of an already redacted weather transcript."""
    return [line.strip() for line in text.splitlines() if WEATHER_WARNING_RE.search(line)]


def _serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


_NON_TRANSIENT_SIM_RE = re.compile(
    r"(?i)(no license|license expired|invalid command syntax|unknown command|unknown command line option|"
    r"simulation can\s*not be run|no weather data file assigned|invalid simulation dates|"
    r"loading (?:project|workspace) .* failed|does not contain a workspace|the site .* is not valid|the weather .* is not valid|"
    r"is in error|cannot be opened|does not exist|not found|"
    r"failed to load|\berror\s*:|you must define|should define)"
)
_STARTUP_PROGRESS_RE = re.compile(
    r"(?i)(checking license|loading workspace|loading project|loading variant|loading sfi|checking va|simulation from)"
)


def _is_transient_simulation_abort(text: str) -> bool:
    """True only when PVsystCLI aborted mid-startup/check with no domain, syntax, or license error."""
    stripped = (text or "").strip()
    if "Simulation done in " in stripped or _NON_TRANSIENT_SIM_RE.search(stripped):
        return False
    return (not stripped) or bool(_STARTUP_PROGRESS_RE.search(stripped))


class PVsystCLI:
    def __init__(self, cli_path: str | os.PathLike | None = None,
                 workspace: str | os.PathLike | None = None, timeout: int = 3600,
                 max_transient_retries: int | None = None):
        cli_path, workspace = cli_path or os.environ.get("PVSYST_CLI"), workspace or os.environ.get("PVSYST_WORKSPACE")
        if not cli_path or not workspace:
            raise ValueError("Set PVSYST_CLI and PVSYST_WORKSPACE or pass both paths")
        self.cli, self.workspace = Path(cli_path).resolve(strict=True), Path(workspace).resolve(strict=True)
        if not self.cli.is_file() or not self.workspace.is_dir():
            raise ValueError("CLI must be a file and workspace must be a directory")
        if timeout < 1:
            raise ValueError("Timeout must be positive")
        if max_transient_retries is None:
            raw_retries = os.environ.get("PVSYST_CLI_TRANSIENT_RETRIES", "1").strip()
            try:
                retries = int(raw_retries)
            except ValueError as exc:
                raise ValueError("PVSYST_CLI_TRANSIENT_RETRIES must be an integer in 0..3") from exc
        else:
            if type(max_transient_retries) is not int:
                raise ValueError("max_transient_retries must be an integer in 0..3")
            retries = max_transient_retries
        if not 0 <= retries <= 3:
            raise ValueError("max_transient_retries must be in 0..3")
        self.timeout, self.max_transient_retries = timeout, retries
        self._help_cache: dict[str, str] = {}
        self._lock = threading.RLock()

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self._launch(args, allow_window_creation=None)

    def _launch(self, args, *, allow_window_creation: bool | None) -> subprocess.CompletedProcess[str]:
        from pvsyst_auto.native._budget import charge_simulation
        charge_simulation(args)
        argv = [str(self.cli), *args]
        if any('"' in s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s) for s in map(str, args)):
            raise ValueError("PVsystCLI arguments cannot contain double quotes or control characters")
        with self._lock:
            if os.name == "nt":
                allow = ((not _is_plain_csv_run(args)) if allow_window_creation is None else allow_window_creation)
                try:
                    with _winlaunch.preserve_workspace_settings(self.cli, restore=True):
                        return _winlaunch.run(argv, self.cli.parent, self.timeout, allow_window_creation=allow)
                except _winlaunch.WorkspaceSettingsError as exc:
                    raise PVsystError(str(exc)) from None
            return subprocess.run(argv, cwd=self.cli.parent, capture_output=True, text=True,
                                  errors="replace", timeout=self.timeout, check=False)

    @staticmethod
    def _output(result: subprocess.CompletedProcess[str]) -> str:
        return (result.stdout or "") + "\n" + (result.stderr or "")

    @staticmethod
    def _redact(text: str) -> str:
        return "\n".join("[redacted]" if re.search(
            r"(?i)(license key|host id|customer.id|activation key)", line) else line
                         for line in text.splitlines())

    @staticmethod
    def _captured_text(value: str | bytes | None) -> str:
        if isinstance(value, bytes):
            return value.decode(locale.getpreferredencoding(False), errors="replace")
        return value or ""

    def _checked_run(self, label: str, *args: str,
                     allow_window_creation: bool | None = None) -> subprocess.CompletedProcess[str]:
        try:
            if allow_window_creation is None:
                return self._run(*args)
            return self._launch(args, allow_window_creation=allow_window_creation)
        except subprocess.TimeoutExpired as exc:
            captured = self._captured_text(exc.stdout) + "\n" + self._captured_text(exc.stderr)
            raise PVsystError(f"{label} timed out after {self.timeout}s", diagnostics=self._redact(captured)) from None

    def _weather_command(self, label: str, args: list[str], *, allow_window_creation: bool | None = None) -> str:
        result = self._checked_run(label, *args, allow_window_creation=allow_window_creation)
        text = self._redact(self._output(result))
        if result.returncode != 0:
            raise PVsystError(f"{label} failed with exit code {result.returncode}", diagnostics=text)
        return text

    def _run_query_with_retry(self, label: str, *args: str, is_empty,
                              allow_window_creation: bool | None = None) -> tuple[subprocess.CompletedProcess[str], str]:
        attempt = 0
        while True:
            result = self._checked_run(label, *args, allow_window_creation=allow_window_creation)
            text = self._output(result)
            transient = (not _NON_TRANSIENT_SIM_RE.search(text)) and (
                is_empty(text) if result.returncode == 0 else _is_transient_simulation_abort(text)
            )
            if not (attempt < self.max_transient_retries and transient):
                return result, text
            attempt += 1
            time.sleep(0.2)

    @staticmethod
    def _parse_license_info(text: str) -> dict:
        info: dict = {"status": "UNSPECIFIED"}
        key_map = {"Status": "status", "Remaining days": "remaining_days",
                   "Remaining executions": "remaining_executions", "Expiration date": "expiration_date"}
        for key, value in re.findall(r"(?m)^\s*(Status|Remaining days|Remaining executions|Expiration date):\s*([^\r\n]*)", text):
            name = key_map[key]
            info[name] = int(value.strip()) if name in ("remaining_days", "remaining_executions") and value.strip().isdigit() else value.strip() or None
        return info

    def command_help(self, command: str = "", *, allow_window_creation: bool | None = None) -> str:
        if command not in self._help_cache:
            result, raw_text = self._run_query_with_retry("PVsystCLI help", "help", *([command] if command else []), is_empty=lambda raw: not raw.strip(), allow_window_creation=allow_window_creation)
            text = raw_text.strip()
            if result.returncode != 0 or not text or "Unknown command" in text:
                raise PVsystError(f"CLI does not support {command or 'help'}")
            self._help_cache[command] = text
        return self._help_cache[command]

    def _options(self, command: str, *, allow_window_creation: bool | None = None) -> set[str]:
        return set(re.findall(r"(?m)^\s*--([a-z][a-z-]+)(?=\||:|\s)", self.command_help(command, allow_window_creation=allow_window_creation)))

    def capabilities(self, command: str | None = None, *, allow_window_creation: bool | None = None) -> dict[str, list[str]]:
        if command is not None:
            if not (cmd := command.strip()) or not re.fullmatch(r"[a-z][a-z-]+", cmd):
                raise ValueError("command must be a valid PVsystCLI subcommand name (e.g. 'run-simulation')")
            return {cmd: sorted(self._options(cmd, allow_window_creation=allow_window_creation))}
        return {name: sorted(self._options(name, allow_window_creation=allow_window_creation))
                for name in re.findall(r"(?m)^\s+([a-z][a-z-]+):", self.command_help(allow_window_creation=allow_window_creation))}

    def _require(self, command: str, option: str, *, allow_window_creation: bool | None = None) -> None:
        if option not in self._options(command, allow_window_creation=allow_window_creation):
            raise PVsystError(f"Installed PVsystCLI lacks {command} --{option}")

    def version(self, *, allow_window_creation: bool | None = None) -> str:
        result, raw_text = self._run_query_with_retry("PVsystCLI version query", "version", is_empty=lambda raw: not raw.strip(), allow_window_creation=allow_window_creation)
        if result.returncode != 0:
            raise PVsystError("PVsystCLI version query failed")
        if not (lines := raw_text.strip().splitlines()):
            raise PVsystError("PVsystCLI version query returned no output")
        return lines[0]

    def license_info(self, *, allow_window_creation: bool | None = None) -> dict:
        _missing = lambda raw: (not any(k in (p := self._parse_license_info(raw)) for k in ("remaining_days", "expiration_date")) and p["status"] == "UNSPECIFIED")
        result, text = self._run_query_with_retry("PVsystCLI license query", "lic-info", is_empty=_missing, allow_window_creation=allow_window_creation)
        if result.returncode != 0:
            raise PVsystError("PVsystCLI license query failed")
        if _missing(text):
            raise PVsystError("PVsystCLI license query returned no recognized fields")
        return self._parse_license_info(text)

    @_serialized
    def _license_change(self, command: str, *args: str, confirm: bool) -> dict:
        if confirm is not True:
            raise ValueError("License changes require confirm=True")
        try:
            result = self._run(command, *args)
        except subprocess.TimeoutExpired:
            raise PVsystError(f"{command} timed out") from None
        if result.returncode != 0:
            raise PVsystError(f"{command} failed (exit {result.returncode})")
        return {"command": command, "exit_code": result.returncode, "license": self.license_info()}

    def license_activate(self, key: str, *, confirm: bool = False) -> dict:
        if not key.strip() or not _cli_text(key):
            raise ValueError("A single-line license key without double quotes is required")
        return self._license_change("lic-activate", f"-k:{key}", confirm=confirm)

    def license_deactivate(self, customer_id: str, *, confirm: bool = False) -> dict:
        if not customer_id.strip() or not _cli_text(customer_id):
            raise ValueError("A single-line customer ID without double quotes is required")
        return self._license_change("lic-deactivate", f"-c:{customer_id}", confirm=confirm)

    def license_sync(self, *, confirm: bool = False) -> dict:
        return self._license_change("lic-sync", confirm=confirm)

    @_serialized
    def export_logs(self, folder: str | os.PathLike) -> Path:
        target = Path(folder).resolve()
        target.mkdir(parents=True, exist_ok=True)
        before = {p.name for p in target.glob("*.zip")}
        result = self._checked_run("Log export", "export-logs", f"-t:{target}")
        created = sorted((p for p in target.glob("*.zip") if p.name not in before), key=lambda p: p.stat().st_mtime, reverse=True)
        if result.returncode != 0 or not created:
            raise PVsystError("Log export did not produce a new ZIP file")
        return created[0]

    def list_projects(self) -> list[str]:
        return sorted(p.name for p in project_root(self.workspace).glob("*.PRJ") if p.is_file())

    def list_variants(self, project: str) -> list[str]:
        stem = Path(self._project_name(project)).stem
        return sorted({p.suffix[1:].upper() for p in project_root(self.workspace).iterdir()
                       if p.stem.casefold() == stem.casefold() and p.is_file()
                       and VARIANT_ID_RE.fullmatch(p.suffix[1:])})

    @staticmethod
    def _project_name(project: str) -> str:
        return project_name(project)

    @staticmethod
    def _input(path: str | os.PathLike, suffix: str | None = None) -> Path:
        item = Path(path).resolve(strict=True)
        if not item.is_file() or (suffix and item.suffix.lower() != suffix):
            raise ValueError(f"Input must be an existing {suffix or 'regular'} file")
        return item

    @staticmethod
    def _target_path(path: str | os.PathLike, suffix: str) -> Path:
        """Validate a new output path without creating its parent (pure check)."""
        item = Path(path).resolve()
        if item.suffix.lower() != suffix or native_path_for_io(item).exists():
            raise ValueError(f"Output must be a new {suffix} file")
        return item

    @staticmethod
    def _target(path: str | os.PathLike, suffix: str) -> Path:
        item = PVsystCLI._target_path(path, suffix)
        item.parent.mkdir(parents=True, exist_ok=True)
        return item

    @staticmethod
    def _log_level(value: int | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 3:
            raise ValueError("Log level must be 0, 1, 2, or 3")
        return f"-ll:{value}"

    def _batch_outputs(self, batch_params: Path) -> tuple[list[str], dict[str, tuple[int, int]], Path]:
        """Validate hourly output names before a batch can write workspace files."""
        summary = workspace_file(self.workspace, "UserBatch", batch_summary_name(batch_params.name), ".csv")
        workspace_folder(self.workspace, "UserHourly")
        batch_dir = workspace_folder(self.workspace, "UserBatch")
        names: list[str] = []
        with batch_params.open("r", encoding=_csv_encoding(batch_params), errors="replace", newline="") as stream:
            for fields in csv.reader(stream, delimiter=";"):
                if fields and re.fullmatch(r"SIM_[A-Za-z0-9_-]+", fields[0].strip()) and len(fields) > 1 and fields[1].strip():
                    name = fields[1].strip()
                    try:
                        safe_filename(name, ".csv")
                    except ValueError:
                        raise ValueError("Batch hourly output must be a unique CSV filename") from None
                    if name.casefold() in (item.casefold() for item in names):
                        raise ValueError("Batch hourly output must be a unique CSV filename")
                    if workspace_file(self.workspace, "UserHourly", name, ".csv").exists():
                        raise ValueError(f"Batch hourly output already exists: {name}")
                    names.append(name)
        if summary.exists():
            raise ValueError(f"Batch summary already exists: {summary.name}")
        before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                  for p in (batch_dir.iterdir() if batch_dir.is_dir() else ())
                  if p.is_file() and is_batch_summary_name(p.name)}
        return names, before, summary

    def preflight_run_simulation(self, project: str, variant: str, *, sfi: str | os.PathLike | None = None,
                                 out_csv: str | os.PathLike | None = None, met: str | os.PathLike | None = None,
                                 report_pdf: str | os.PathLike | None = None, rvt: str | os.PathLike | None = None,
                                 params: str | os.PathLike | None = None, batch_params: str | os.PathLike | None = None,
                                 batch_rvt: str | os.PathLike | None = None, site: str | os.PathLike | None = None,
                                 synthetic_weather: bool = False, time_step: str | None = None,
                                 start_date: str | None = None, end_date: str | None = None,
                                 report_language: str | None = None, report_pages: list[str] | None = None,
                                 recompute_shading: bool | None = None, log_level: int | None = None,
                                 allow_window_creation: bool | None = None) -> dict:
        """Pure pre-launch checks for run_simulation: no mkdir, no output, no child CLI."""
        if report_pdf is not None and allow_window_creation is False:
            raise ValueError("Simulation preflight: native PDF requires allow_window_creation=true or unset; "
                             "omit the PDF output to run CSV-only with windows disabled")
        if recompute_shading is True and allow_window_creation is False:
            raise ValueError("Shading recomputation requires allow_window_creation=true or unset")
        layout = native_workspace_layout(self.workspace)
        project, variant = self._project_name(project), variant_id(variant)
        if project not in self.list_projects() or variant not in self.list_variants(project):
            raise ValueError("Project and variant must exist in the workspace")
        if batch_params and (out_csv is not None or report_pdf is not None):
            raise ValueError("Batch output is generated by the CLI in UserBatch/UserHourly")
        if out_csv is None and report_pdf is None and not batch_params:
            raise ValueError("Request a CSV and/or a PDF output")
        if batch_rvt and not batch_params:
            raise ValueError("Batch RVT requires a batch parameters file")
        if synthetic_weather and batch_params:
            raise ValueError("Synthetic weather cannot be combined with batch_params; run a single simulation first to generate and bind the synthetic .MET")
        if synthetic_weather and (not site or met):
            raise ValueError("Synthetic weather requires a site and no MET input")
        if not synthetic_weather and met is None:
            assert_no_pending_synthetic_bootstrap(self.workspace, project)
        if time_step and time_step not in ("hour", "subhour"):
            raise ValueError("Time step must be hour or subhour")
        formats = ((r"[0-9]{2}\.[0-9]{2}", "%m.%d"), (r"[0-9]{2}\.[0-9]{2}\.[0-9]{2}", "%y.%m.%d"),
                   (r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}", "%Y.%m.%d"))
        for value in (start_date, end_date):
            if value:
                matching = next((fmt for pat, fmt in formats if re.fullmatch(pat, value)), None)
                if matching is None:
                    raise ValueError("Date must use MM.DD, YY.MM.DD, or YYYY.MM.DD")
                try:
                    datetime.strptime(f"2000.{value}", "%Y.%m.%d") if matching == "%m.%d" else datetime.strptime(value, matching)
                except ValueError:
                    raise ValueError(f"Invalid calendar date: {value}") from None
        validate_report_pages(report_pages)
        self._log_level(log_level)
        values = {"input-sfi-file": sfi, "input-rvt-file": rvt, "input-met-file": met,
                  "input-param-file": params, "batch-params-file": batch_params, "batch-rvt-file": batch_rvt, "site": site}
        inputs = {opt: (self._input(values[opt], ext) if values[opt] else None) for opt, _flag, ext in _RUN_SIM_INPUTS}
        if out_csv:
            self._target_path(out_csv, ".csv")
        if report_pdf:
            self._target_path(report_pdf, ".pdf")
        if batch_params:
            self._batch_outputs(inputs["batch-params-file"])
        return {"project": project, "variant": variant, "inputs": inputs, "workspace_layout": layout}

    @_serialized
    def run_simulation(self, project: str, variant: str, *, sfi: str | os.PathLike | None = None,
                       out_csv: str | os.PathLike | None = None, met: str | os.PathLike | None = None,
                       report_pdf: str | os.PathLike | None = None, rvt: str | os.PathLike | None = None,
                       params: str | os.PathLike | None = None, batch_params: str | os.PathLike | None = None,
                       batch_rvt: str | os.PathLike | None = None, site: str | os.PathLike | None = None,
                       synthetic_weather: bool = False, time_step: str | None = None,
                       start_date: str | None = None, end_date: str | None = None,
                       report_language: str | None = None, report_pages: list[str] | None = None,
                       recompute_shading: bool | None = None, log_level: int | None = None,
                       allow_window_creation: bool | None = None) -> dict:
        pre = self.preflight_run_simulation(
            project, variant, sfi=sfi, out_csv=out_csv, met=met, report_pdf=report_pdf, rvt=rvt,
            params=params, batch_params=batch_params, batch_rvt=batch_rvt, site=site,
            synthetic_weather=synthetic_weather, time_step=time_step, start_date=start_date,
            end_date=end_date, report_language=report_language, report_pages=report_pages,
            recompute_shading=recompute_shading, log_level=log_level, allow_window_creation=allow_window_creation)
        project, variant, inputs = pre["project"], pre["variant"], pre["inputs"]
        args = ["run-simulation", f"-w:{self.workspace}", f"-p:{project}", f"-v:{variant}"]
        for option, flag, _ext in _RUN_SIM_INPUTS:
            if path := inputs[option]:
                self._require("run-simulation", option, allow_window_creation=allow_window_creation)
                args.append(f"-{flag}:{path}")
        if synthetic_weather:
            self._require("run-simulation", "synthetic-weatherdata-generation", allow_window_creation=allow_window_creation)
            args.append("-swg")
        if time_step:
            self._require("run-simulation", "time-step", allow_window_creation=allow_window_creation)
            args.append(f"-ts:{time_step}")
        for flag, value, opt in (("sd", start_date, "start-date"), ("ed", end_date, "end-date")):
            if value:
                self._require("run-simulation", opt, allow_window_creation=allow_window_creation)
                args.append(f"-{flag}:{value}")
        if report_language:
            validate_report_language(self, report_language, allow_window_creation=allow_window_creation)
            args.append(f"-rl:{report_language}")
        if report_pages is not None:
            args.append("-rp:" + ",".join(report_pages))
        if recompute_shading is not None:
            self._require("run-simulation", "recompute-shadingfactors-tables", allow_window_creation=allow_window_creation)
            args.append("-rst:1" if recompute_shading else "-rst:0")
        if level := self._log_level(log_level):
            args.append(level)
        csv_target = self._target(out_csv, ".csv") if out_csv else None
        pdf_target = self._target(report_pdf, ".pdf") if report_pdf else None
        if csv_target:
            args.append(f"-ocf:{csv_target}")
        if pdf_target:
            args.append(f"-rpf:{pdf_target}")
        batch_names, batch_before, batch_summary = self._batch_outputs(inputs["batch-params-file"]) if batch_params else ([], {}, None)
        transient_retries, transient_evidence, launch_diags, max_retries = 0, [], [], (0 if batch_params else self.max_transient_retries)
        from pvsyst_auto.native._cli_diagnostics import append_launch_failure
        from pvsyst_auto.native._report_output import report_issue

        while True:
            t0 = time.monotonic()
            try:
                result = self._checked_run("Simulation", *args, allow_window_creation=allow_window_creation)
            except (PVsystError, OSError) as exc:
                append_launch_failure(launch_diags, cli_exe=self.cli, args=args, workspace=self.workspace,
                                      attempt=transient_retries + 1, allow_window_creation=allow_window_creation,
                                      exit_code=None, elapsed_s=time.monotonic() - t0, output=f"{exc}\n{getattr(exc, 'diagnostics', '') or ''}")
                captured = getattr(exc, "diagnostics", None) or ""
                if pdf_target and "Simulation done in " in captured:
                    saved_csv = csv_target if csv_target is not None and csv_target.is_file() else None
                    raise PVsystReportError(str(exc), saved_csv, captured[-12000:], launch_diags, None) from exc
                if isinstance(exc, PVsystError):
                    exc.launch_diagnostics = launch_diags
                    raise
                raise PVsystError(f"Simulation launch failed: {exc}", launch_diagnostics=launch_diags) from exc
            elapsed_s, text = time.monotonic() - t0, self._output(result)
            completed = "Simulation done in " in text
            csv_written = csv_target is not None and csv_target.is_file()
            pdf_error = report_issue(pdf_target, text) if pdf_target is not None else None
            failed = (result.returncode != 0 or (log_level in (None, 3) and not completed)
                      or (csv_target is not None and not csv_written) or pdf_error is not None)
            if not failed:
                break
            append_launch_failure(launch_diags, cli_exe=self.cli, args=args, workspace=self.workspace,
                                  attempt=transient_retries + 1, allow_window_creation=allow_window_creation,
                                  exit_code=result.returncode, elapsed_s=elapsed_s, output=text)
            if pdf_error and (completed or (csv_written and (result.returncode == 0 or "generating report" in text.casefold()))):
                raise PVsystReportError(pdf_error, csv_target if csv_written else None, self._redact(text)[-12000:],
                                       launch_diags, result.returncode)
            if issue := workspace_load_error(self.workspace, pre["workspace_layout"], text):
                detail = self._redact(text)[-3000:]
                raise PVsystError(f"{issue}\n{detail}", diagnostics=detail, launch_diagnostics=launch_diags)
            if transient_retries < max_retries and _is_transient_simulation_abort(text):
                transient_retries += 1
                transient_evidence.append(self._redact(text)[-1000:])
                for partial in (csv_target, pdf_target):
                    if partial is not None and partial.is_file():
                        try:
                            partial.unlink()
                        except OSError as exc:
                            raise PVsystError(f"Cannot remove partial simulation output {partial.name}: {exc}", launch_diagnostics=launch_diags) from exc
                time.sleep(0.5 * transient_retries)
                continue
            code_note = f" (exit code {result.returncode})" if result.returncode != 0 else ""
            detail = self._redact(text)[-3000:]
            if transient_retries:
                detail = f"[after {transient_retries} transient retry(s)]\n" + detail
            raise PVsystError(
                f"Simulation did not complete or produce requested output{code_note}: " + detail,
                diagnostics=detail,
                launch_diagnostics=launch_diags,
            )
        summary, hourly, runs = None, [], None
        if batch_params:
            batch_dir = workspace_folder(self.workspace, "UserBatch")
            changed = [p for p in (batch_dir.iterdir() if batch_dir.is_dir() else ())
                       if p.is_file() and is_batch_summary_name(p.name) and batch_before.get(p.name) != (p.stat().st_size, p.stat().st_mtime_ns)]
            if len(changed) != 1 or changed[0].name.casefold() != batch_summary.name.casefold():
                append_launch_failure(launch_diags, cli_exe=self.cli, args=args, workspace=self.workspace, attempt=transient_retries + 1, allow_window_creation=allow_window_creation, exit_code=result.returncode, elapsed_s=elapsed_s, output=text)
                raise PVsystError("Batch simulation did not produce exactly one new summary CSV: " + batch_summary.name + "\n" + self._redact(text)[-3000:], launch_diagnostics=launch_diags)
            summary = workspace_file(self.workspace, "UserBatch", changed[0].name, ".csv")
            hourly = [workspace_file(self.workspace, "UserHourly", name, ".csv") for name in batch_names]
            if any(not p.is_file() for p in hourly):
                append_launch_failure(launch_diags, cli_exe=self.cli, args=args, workspace=self.workspace, attempt=transient_retries + 1, allow_window_creation=allow_window_creation, exit_code=result.returncode, elapsed_s=elapsed_s, output=text)
                raise PVsystError("Batch simulation did not produce all requested hourly CSVs", launch_diagnostics=launch_diags)
            runs = len(parse_batch_results(summary, columns=())["scenarios"])
            if not runs:
                raise PVsystError("Batch summary contains no completed scenarios")
        timing = re.search(r"Simulation done in (\d+)min\s*(\d+)sec", text)
        out = {"csv": str(csv_target) if csv_target else None, "pdf": str(pdf_target) if pdf_target else None,
               "seconds": int(timing[1]) * 60 + int(timing[2]) if timing else None,
               "batch_summary": str(summary) if summary else None, "batch_hourly": [str(p) for p in hourly], "batch_runs": runs,
               "warnings": [ln.strip() for ln in self._redact(text).splitlines() if re.search(r"\b(warn(?:ing)?s?|caution)\b", ln, re.I)],
               "diagnostics": self._redact(text)[-12000:]}
        if transient_retries:
            out.update(transient_retries=transient_retries, transient_retry_evidence=transient_evidence)
        return out

    def convert_meteo(self, input_csv: str | os.PathLike, mef: str | os.PathLike, sit: str | os.PathLike,
                      out_met: str | os.PathLike, timeshift: int = 0, log_level: int | None = None, *,
                      allow_window_creation: bool | None = None) -> Path:
        return Path(self.convert_meteo_details(input_csv, mef, sit, out_met, timeshift, log_level,
                                               allow_window_creation=allow_window_creation)["met"])

    @_serialized
    def convert_meteo_details(self, input_csv: str | os.PathLike, mef: str | os.PathLike, sit: str | os.PathLike,
                              out_met: str | os.PathLike, timeshift: int = 0, log_level: int | None = None, *,
                              allow_window_creation: bool | None = None) -> dict:
        if isinstance(timeshift, bool) or not -30 <= timeshift <= 30:
            raise ValueError("MEF timeshift must be between -30 and 30")
        sources = [self._input(path, ext) for path, ext in ((input_csv, ".csv"), (mef, ".mef"), (sit, ".sit"))]
        target = self._target(out_met, ".met")
        args = ["convert-meteo", f"-icf:{sources[0]}", f"-imf:{sources[1]}", f"-isf:{sources[2]}", f"-omf:{target}", f"-imt:{timeshift}"]
        if level := self._log_level(log_level):
            args.append(level)
        text = self._weather_command("Weather conversion", args, allow_window_creation=allow_window_creation)
        if "Conversion ended successfully" not in text or not target.is_file():
            raise PVsystError("Conversion did not produce the expected MET", diagnostics=text)
        return {"met": str(target), "diagnostics": text, "warnings": _weather_warnings(text)}

    def create_site(self, name: str, latitude: float, longitude: float, weather_csv: str | os.PathLike,
                    out_sit: str | os.PathLike, *, altitude: float | None = None, timezone: float | None = None,
                    country_code: str = "", region: str = "", source: str = "", albedo: float | None = None,
                    log_level: int | None = None, allow_window_creation: bool | None = None) -> Path:
        return Path(self.create_site_details(
            name, latitude, longitude, weather_csv, out_sit, altitude=altitude, timezone=timezone,
            country_code=country_code, region=region, source=source, albedo=albedo, log_level=log_level,
            allow_window_creation=allow_window_creation)["sit"])

    @_serialized
    def create_site_details(self, name: str, latitude: float, longitude: float, weather_csv: str | os.PathLike,
                            out_sit: str | os.PathLike, *, altitude: float | None = None, timezone: float | None = None,
                            country_code: str = "", region: str = "", source: str = "", albedo: float | None = None,
                            log_level: int | None = None, allow_window_creation: bool | None = None) -> dict:
        self._require("create-site", "site-name", allow_window_creation=allow_window_creation)
        if not name.strip() or not _cli_text(name):
            raise ValueError("Site name must be one nonempty line without double quotes")
        for value, low, high, label in ((latitude, -90, 90, "Latitude"), (longitude, -180, 180, "Longitude"),
                                        (timezone, -12, 12, "Timezone"), (albedo, 0, 1, "Albedo")):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value) or not low <= value <= high):
                raise ValueError(f"{label} outside [{low}, {high}]")
        if altitude is not None and (isinstance(altitude, bool) or not math.isfinite(altitude)):
            raise ValueError("Altitude must be finite")
        if country_code and not re.fullmatch(r"[A-Za-z]{2}", country_code):
            raise ValueError("Country code must have two letters")
        if region and region not in REGIONS:
            raise ValueError(f"Unknown region: {region!r}; allowed regions: {', '.join(sorted(REGIONS))}")
        if not _cli_text(source):
            raise ValueError("Source must be one line without double quotes")
        input_path, target = self._input(weather_csv, ".csv"), self._target(out_sit, ".sit")
        args = ["create-site", f"-sn:{name}", f"-lat:{latitude}", f"-lon:{longitude}", f"-wdf:{input_path}", f"-osf:{target}"]
        for flag, value in (("alt", altitude), ("tz", timezone), ("cc", country_code), ("r", region), ("s", source), ("alb", albedo)):
            if value is not None and value != "":
                args.append(f"-{flag}:{value}")
        if level := self._log_level(log_level):
            args.append(level)
        text = self._weather_command("Site creation", args, allow_window_creation=allow_window_creation)
        if not target.is_file():
            raise PVsystError("Site creation did not produce a SIT file", diagnostics=text)
        return {"sit": str(target), "diagnostics": text, "warnings": _weather_warnings(text)}


_BATCH_NAME = re.compile(r"(?P<prefix>.*?)(?P<kind>params|results)(?P<index>_\d+)?\.csv", re.IGNORECASE)


def batch_summary_name(params_filename: str) -> str:
    """Derive <prefix>Results[_<n>].CSV from a <prefix>Params[_<n>].CSV batch file."""
    match = _BATCH_NAME.fullmatch(params_filename)
    if match is None or match.group("kind").lower() != "params":
        raise ValueError("Batch parameters filename must be <name>Params[_<n>].CSV")
    return f"{match.group('prefix')}Results{match.group('index') or ''}.CSV"


def is_batch_summary_name(filename: str) -> bool:
    """True for the documented <prefix>Results[_<n>].CSV batch summary names."""
    match = _BATCH_NAME.fullmatch(filename)
    return match is not None and match.group("kind").lower() == "results"


def _parse_batch_param_value(raw: str) -> int | float | str:
    if re.fullmatch(r"[+-]?\d+", raw):
        return int(raw)
    try:
        val = float(raw)
        if math.isfinite(val):
            return val
    except ValueError:
        pass
    return raw


def parse_batch_results(path: str | os.PathLike, columns: tuple[str, ...] | None = ("E_Grid", "PR")) -> dict:
    """Read SIM_* rows. With columns=None, select the outputs following Error."""
    headers: list[str] = []
    units: dict[str, str] = {}
    param_indices: list[int] = []
    param_names: list[str] = []
    subtitle_pending = False
    scenarios: list[dict] = []
    with open(path, "r", encoding=_csv_encoding(path), errors="replace", newline="") as stream:
        for fields in csv.reader(stream, delimiter=";"):
            if len(fields) > 1 and fields[0].strip() == "Ident" and fields[1].strip() == "Create hourly":
                headers = [field.strip() for field in fields]
                if columns is None:
                    if "Error" in headers:
                        columns = tuple(name for name in headers[headers.index("Error") + 1:] if name)
                    else:
                        columns = tuple(name for name in ("E_Grid", "PR") if name in headers)
                    if not columns:
                        raise ValueError("No identifiable batch result columns")
                for column in columns:
                    if headers.count(column) != 1:
                        reason = "missing" if column not in headers else "duplicated"
                        raise ValueError(f"Batch result column {column!r} {reason}")
                if "Error" in headers:
                    param_end = headers.index("Error")
                else:
                    metric_starts = [headers.index(col) for col in columns if headers.index(col) >= 2]
                    param_end = min(metric_starts) if metric_starts else 2
                param_indices = [i for i in range(2, param_end) if headers[i]]
                param_names = [headers[i] for i in param_indices]
                subtitle_pending = True
            elif subtitle_pending and any(field.strip() for field in fields) and fields[0].strip() == "":
                subtitle_pending = False
                units = {col: fields[i].strip().strip("[]") for col in columns
                         if (i := headers.index(col)) < len(fields) and fields[i].strip()}
                for pos, idx in enumerate(param_indices):
                    sub = fields[idx].strip() if idx < len(fields) else ""
                    if sub and not sub.startswith("[") and sub.upper() != "Y/N":
                        param_names[pos] = f"{param_names[pos]} {sub}".strip()
            elif headers and fields and re.fullmatch(r"SIM_[A-Za-z0-9_-]+", fields[0].strip()):
                subtitle_pending = False
                field = lambda name: fields[idx].strip() if (idx := headers.index(name)) < len(fields) else ""
                values = {}
                for column in columns:
                    try:
                        values[column] = float(field(column))
                    except ValueError:
                        values[column] = None
                entry: dict = {
                    "id": fields[0].strip(), "hourly_file": field("Create hourly"),
                    "error": field("Error") if "Error" in headers else "", "values": values,
                }
                if entry["error"].casefold().startswith("warning:"):
                    entry["warning"], entry["error"] = entry["error"], ""
                if param_indices:
                    entry["parameters"] = {
                        param_names[pos]: _parse_batch_param_value(raw_val)
                        for pos, idx in enumerate(param_indices)
                        if (raw_val := (fields[idx].strip() if idx < len(fields) else "")) != ""
                    }
                scenarios.append(entry)
    if not headers or not scenarios:
        raise ValueError("No SIM_* rows found in batch summary")
    result = {"columns": list(columns), "scenarios": scenarios,
              "parameter_columns": [" ".join(name.lower().split()) for name in param_names]}
    if units:
        result["units"] = units
    return result


def result_units(path: str | os.PathLike, *, strict: bool = False) -> dict[str, str]:
    """Read variable units from the row following a date header."""
    with open(path, "r", encoding=_csv_encoding(path), errors="replace", newline="") as stream:
        for line in stream:
            if re.match(r"^\s*date[;,]", line, re.IGNORECASE):
                separator = line.lstrip()[4]
                headers = [h.strip() for h in next(csv.reader([line], delimiter=separator))]
                units = [u.strip() for u in next(csv.reader([next(stream, "")], delimiter=separator), [])]
                if strict and (len(units) != len(headers) or (units and units[0])):
                    raise ValueError("Comparison requires a complete units row after the SFI header")
                return dict(zip(headers[1:], units[1:]))
    raise ValueError("Missing SFI result header")


from ._csv_cache import (
    ColumnarResultTable,
    _SFI_TIMESTAMP,
    _iter_result_cells_stream,
    _result_number,
    _result_timestamp,
    _rows_from_cells,
    cached_iter_result_csv,
    get_cached_result_table,
)


def _iter_result_cells(path, *, strict=False):
    """Validate every timestamp and row shape before projecting numeric cells."""
    with open(path, "r", encoding=_csv_encoding(path), errors="replace", newline="") as stream:
        yield from _iter_result_cells_stream(stream, strict=strict)


def iter_result_csv(
    path: str | os.PathLike, *, strict: bool = False, strict_numeric: bool | None = None,
) -> Iterator[tuple[list[str], list]]:
    """Yield complete numeric SFI rows without loading the full file."""
    eff_strict_num = strict if strict_numeric is None else strict_numeric
    return cached_iter_result_csv(
        path,
        strict=strict,
        strict_numeric=eff_strict_num,
        stream_from_text=lambda s: _rows_from_cells(_iter_result_cells_stream(s, strict=strict), strict=eff_strict_num),
        stream_from_path=lambda: _rows_from_cells(_iter_result_cells(path, strict=strict), strict=eff_strict_num),
    )


def _validate_result_columns(headers: list[str], columns) -> None:
    if len(set(headers)) != len(headers):
        raise ValueError("Duplicate column names in SFI result header")
    if not columns or any(name not in headers[1:] for name in columns):
        raise ValueError(f"Choose columns from {headers[1:]}")


def read_result_page(path, columns, offset, limit):
    """Count all timestamped rows; convert only the requested page's columns."""
    indices, total, page = None, 0, []
    for headers, stamp, values in _iter_result_cells(path):
        if indices is None:
            _validate_result_columns(headers, columns)
            indices = [headers.index(name, 1) - 1 for name in columns]
        if offset <= total < offset + limit:
            page.append([str(stamp), *(v if math.isfinite(v) else None for v in (_result_number(values[i]) for i in indices))])
        total += 1
    units = result_units(path)
    return {"total": total, "offset": offset, "columns": ["date", *columns],
            "units": {name: units.get(name, "") for name in columns}, "rows": page}


def summarize_results(path: str | os.PathLike, columns: tuple[str, ...]) -> dict:
    """Summarize a native result CSV using the shared boundary integration rules."""
    from pvsyst_auto.results import summarize_native_results

    return summarize_native_results(path, columns)

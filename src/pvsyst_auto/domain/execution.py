"""Compiled native requirements and observed proof; no native I/O."""

from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Literal

from .physical import Inverter, Loss, ModelPlan, Topology, Variable
from .values import Digest, HoldSet, Value, Version, distinct, fingerprint, logical_name_key, require


LossChannel = Literal["IL_Imax", "IL_Pmax"]
PDF_REPORT_PAGES = (
    "cover", "summary", "notes", "params", "horizon", "shadings", "usersneeds",
    "results", "econeval", "circuit", "losses", "financialbalance", "p50p90",
    "carbonbalance", "predefgraphs",
)


@dataclass(frozen=True, slots=True)
class PdfReportSpec(Value):
    language: Literal["zh", "en"] = "zh"
    pages: tuple[str, ...] = ()

    def _check(self):
        distinct(self.pages, "PDF report pages", required=False)
        require(all(page in PDF_REPORT_PAGES for page in self.pages), "unsupported PDF report page")


_CHANNELS = (
    ("E_Grid", "viE_Grid", "kWh"),
    ("EOutInv", "viEOutInv", "kWh"),
    ("EArray", "viEArray", "kWh"),
    ("IL_Imax", "viIL_Imax", "kWh"),
    ("IL_Pmax", "viIL_Pmax", "kWh"),
    ("EGrdLim", "viEGrdLim", "kWh"),
    ("WindVel", "viWindVel", "m/s"),
    ("GlobInc", "viGlobInc", "W/m2"),
    ("T_Amb", "viT_Amb", "degC"),
    ("GlobShd", "viGlobShd", "W/m2"),
    ("ShdElec", "viShdElec", "kWh"),
    ("GlobSlg", "viGlobSlg", "W/m2"),
    ("SlgLoss", "viSlgLoss", "W/m2"),
    ("GlobBak", "viGlobBak", "W/m2"),
    ("PhiAng", "viPhiAng", "deg"),
    ("PlTilt", "viPlTilt", "deg"),
    ("EACOhmL", "viEAcOhmL", "kWh"),
    ("EMVTrfL", "viEMVTrfL", "kWh"),
    ("EHVTrfL", "viEHVTrfL", "kWh"),
    ("EMVOhmL", "viEMVOhmL", "kWh"),
    ("EHVOhmL", "viEHVOhmL", "kWh"),
    ("GlobHrz", "viGlobHrz", "W/m2"),
    ("E_User", "viE_User", "kWh"),
    ("EFrGrid", "viEFrGrid", "kWh"),
    ("EDirUse", "viEDirUse", "kWh"),
    ("E_Miss", "viE_Miss", "kWh"),
    ("EBatCh", "viEBatCh", "kWh"),
    ("EBatDis", "viEBatDis", "kWh"),
    ("SOC_End", "viSOC_End", "frac"),
    ("CL_Chrg", "viCL_Chrg", "kWh"),
    ("CL_InvB", "viCL_InvB", "kWh"),
)
VARIABLE_TO_SFI = MappingProxyType({key: sfi for key, sfi, _ in _CHANNELS})
SFI_TO_VARIABLE = MappingProxyType({sfi: key for key, sfi, _ in _CHANNELS})
VARIABLE_UNITS = MappingProxyType({key: unit for key, _, unit in _CHANNELS})


def storage_available_kwh(totals):
    """PVsyst EAvailB includes both load supply and surplus export."""
    if "EDirUse" in totals or "EBatDis" in totals:
        return totals.get("EDirUse", 0.0) + totals.get("EBatDis", 0.0) - totals.get("CL_InvB", 0.0)
    if "E_User" in totals and "EFrGrid" in totals:
        supplied = totals["E_User"] - totals["EFrGrid"] - totals.get("E_Miss", 0.0)
        return totals.get("E_Grid", 0.0) + supplied
    return None


def useful_energy_kwh(totals):
    available = storage_available_kwh(totals)
    return totals.get("E_Grid") if available is None else available


def unmet_load_ratio(totals):
    if "E_Miss" in totals and totals.get("E_User", 0) > 0:
        return totals["E_Miss"] / totals["E_User"]
    return None


def storage_ratios(totals):
    available = storage_available_kwh(totals)
    supplied = max(0.0, available - totals.get("E_Grid", 0.0)) if available is not None else None
    load = totals.get("E_User", 0.0)
    return dict(autarky_ratio=supplied / load if supplied is not None and load > 0 else None,
                self_consumption_ratio=supplied / available if available is not None and available > 0 else None,
                unmet_load_ratio=unmet_load_ratio(totals))


@dataclass(frozen=True, slots=True)
class OutputContract(Value):
    source_sha256: Digest
    required_variables: tuple[Variable, ...]
    calendar: Literal["gregorian", "no_leap"]
    start_utc: int
    cadence_seconds: int
    interval_count: int
    mapped_wind: bool
    output_version: Version = "1.0.0"

    def _check(self):
        distinct(self.required_variables, "output variables")
        require(self.interval_count > 0 and self.cadence_seconds > 0, "missing_coverage")
        require(self.mapped_wind == ("WindVel" in self.required_variables),
                "WindVel must match the source mapping")
        if self.loss_channels:
            require("EArray" in self.required_variables, "required_channel_missing: EArray denominator")

    @property
    def loss_channels(self):
        return tuple(key for key in self.required_variables if key in ("IL_Imax", "IL_Pmax"))

    @property
    def sfi_variables(self) -> tuple[str, ...]:
        return tuple(VARIABLE_TO_SFI[key] for key in self.required_variables)

    def validate(self, readback: "IntervalReadback") -> None:
        require(type(readback) is IntervalReadback, "mandatory_readback")
        require(readback.source_sha256 == self.source_sha256, "source binding mismatch")
        require(readback.sfi_variables == self.sfi_variables, "required_channel_missing: SFI mismatch")
        require(readback.calendar == self.calendar, "calendar mismatch")
        observed = {series.variable: series for series in readback.series}
        require(observed.keys() == set(self.required_variables), "required_channel_missing")
        for series in readback.series:
            require(series.unit == VARIABLE_UNITS[series.variable], "incompatible_units")
            require(len(series.samples) == self.interval_count, "missing_coverage")
            require(all(stamp == self.start_utc + index * self.cadence_seconds
                        for index, stamp in enumerate(series.timestamps_utc)), "unaligned timestamps")
        totals = {item.channel: item for item in readback.loss_totals}
        require(totals.keys() == set(self.loss_channels), "required_channel_missing: loss totals")
        for key in self.loss_channels:
            totals[key].reconcile(observed[key], observed["EArray"])


@dataclass(frozen=True, slots=True)
class IntervalSeries(Value):
    variable: Variable
    unit: str
    timestamps_utc: tuple[int, ...]
    samples: tuple[float, ...]

    def _check(self):
        require(self.unit == VARIABLE_UNITS[self.variable], "incompatible_units")
        require(self.samples and len(self.timestamps_utc) == len(self.samples), "missing_coverage")
        if self.variable == "PhiAng":
            require(min(self.samples) >= -90 and max(self.samples) <= 90, "inconsistent_results")
        elif self.variable == "PlTilt":
            require(min(self.samples) >= 0 and max(self.samples) <= 90, "inconsistent_results")
        elif self.variable == "T_Amb":
            require(min(self.samples) >= -273.15, "inconsistent_results")
        elif self.variable == "SOC_End":
            require(min(self.samples) >= 0 and max(self.samples) <= 1.0001, "inconsistent_results")
        elif self.variable not in ("E_Grid", "EOutInv", "EDirUse"):
            require(min(self.samples) >= 0, "inconsistent_results")


@dataclass(frozen=True, slots=True)
class LossObservation(Value):
    channel: LossChannel
    loss_kwh: float
    denominator_kwh: float

    def _check(self):
        require(0 <= self.loss_kwh <= self.denominator_kwh and self.denominator_kwh > 0,
                "inconsistent_results")

    def reconcile(self, losses: IntervalSeries, denominator: IntervalSeries) -> None:
        require(losses.variable == self.channel and denominator.variable == "EArray",
                "required_channel_missing")
        for series, expected in ((losses, self.loss_kwh), (denominator, self.denominator_kwh)):
            try:
                total = math.fsum(series.samples)
            except OverflowError as error:
                raise ValueError("inconsistent_results") from error
            require(math.isclose(total, expected, rel_tol=1e-9), "inconsistent_results")

    @property
    def observed_zero(self) -> bool:
        return self.loss_kwh == 0


@dataclass(frozen=True, slots=True)
class IntervalReadback(Value):
    source_sha256: Digest
    sfi_variables: tuple[str, ...]
    calendar: Literal["gregorian", "no_leap"]
    series: tuple[IntervalSeries, ...]
    loss_totals: tuple[LossObservation, ...]

    def _check(self):
        require(self.sfi_variables and self.series, "required_channel_missing")
        distinct(self.sfi_variables, "SFI variables")
        distinct((item.variable for item in self.series), "observed variables")
        distinct((item.channel for item in self.loss_totals), "loss totals", required=False)


@dataclass(frozen=True, slots=True)
class Runtime(Value):
    build_sha256: Digest
    kernel_abi: Literal[1]
    execution_version: Version = "1.0.0"


@dataclass(frozen=True, slots=True)
class Dependency(Value):
    role: Literal["PRJ", "variant", "parent_variant", "PAN", "OND", "BTR", "SIT", "MET", "scene", "SFI", "transitive"]
    name: str
    sha256: Digest
    redistributable: bool


@dataclass(frozen=True, slots=True)
class NativeExecutionPlan(Value):
    model: ModelPlan
    dependencies: tuple[Dependency, ...]
    materialization_sha256: Digest
    runtime: Runtime
    output: OutputContract
    compiler_version: Version = "1.0.0"

    def _check(self):
        require(self.model.feasible and not self.model.holds.prohibits("launch"), "launch prohibited")
        distinct((logical_name_key(item.name) for item in self.dependencies), "dependency names")
        require(set(self.model.required_observations) <= set(self.output.required_variables),
                "required_channel_missing")
        if self.model.spec.intent.export_limit_kw is not None:
            require("E_Grid" in self.output.required_variables, "required_channel_missing: E_Grid")
        weather = self.model.spec.intent.weather_sha256
        require(self.output.mapped_wind == self.model.spec.intent.mapped_wind, "WindVel mapping mismatch")
        require(self.output.source_sha256 == weather, "unbound output source")
        for role in ("PRJ", "variant", "SIT", "MET", "scene", "SFI"):
            matches = [item for item in self.dependencies if item.role == role]
            require(len(matches) == 1, f"missing or ambiguous {role} dependency")
            if role == "MET":
                require(matches[0].sha256 == weather, "stale weather dependency")
        for kind, role in (("module", "PAN"), ("inverter", "OND"), ("battery", "BTR")):
            required = {item.sha256 for item in self.model.spec.equipment if item.kind == kind}
            actual = {item.sha256 for item in self.dependencies if item.role == role}
            require(required == actual, "missing or stale component dependency")

    @property
    def execution_id(self) -> str:
        return fingerprint("native-execution", self.model.model_id, self.dependencies,
                           self.materialization_sha256, self.runtime, self.output, self.compiler_version)


@dataclass(frozen=True, slots=True)
class Attempt(Value):
    launch_id: str
    status: Literal["pre_start_failure", "post_start_failure", "timeout", "success"]
    journal_sha256: Digest


@dataclass(frozen=True, slots=True)
class SavedModel(Value):
    topology: Topology
    inverters: tuple[Inverter, ...]
    losses: tuple[Loss, ...]
    model_id: Digest
    saved_sha256: Digest

    def validate(self, model: ModelPlan):
        require(self.model_id == model.model_id and self.topology == model.spec.wiring.topology
                and self.inverters == model.inverters and self.losses == model.losses,
                "mandatory_readback: saved model mismatch")


@dataclass(frozen=True, slots=True)
class VerificationFinding(Value):
    check: Literal["dependencies", "saved_model", "intervals"]
    evidence_sha256: Digest
    status: Literal["verified", "review"]


@dataclass(frozen=True, slots=True)
class NativeReceipt(Value):
    execution: NativeExecutionPlan
    original_request_sha256: Digest
    effective_request_sha256: Digest
    attempts: tuple[Attempt, ...]
    result_sha256: Digest
    saved_model: SavedModel
    readback: IntervalReadback
    findings: tuple[VerificationFinding, ...]
    holds: HoldSet
    schema_version: Literal[2] = field(default=2, kw_only=True)

    def _check(self):
        self.holds.includes(self.execution.model.holds)
        distinct((item.launch_id for item in self.attempts), "attempt journal")
        require(self.attempts[-1].status == "success" and all(item.status != "success"
                for item in self.attempts[:-1]), "receipt requires one final success")
        distinct((item.check for item in self.findings), "verification findings")
        require({item.check for item in self.findings} == {"dependencies", "saved_model", "intervals"},
                "missing verification evidence")
        self.saved_model.validate(self.execution.model)
        self.execution.output.validate(self.readback)
        limit = self.execution.model.spec.intent.export_limit_kw
        if limit is not None:
            grid = next(series for series in self.readback.series if series.variable == "E_Grid")
            maximum_kwh = limit * self.execution.output.cadence_seconds / 3600
            require(max(grid.samples) <= maximum_kwh + 0.001, "inconsistent_results: grid export limit exceeded")

    @property
    def run_id(self) -> str:
        return fingerprint("native-run", self.schema_version, self.execution.execution_id,
                           self.original_request_sha256, self.effective_request_sha256, self.attempts,
                           self.result_sha256, self.saved_model, self.readback, self.findings)

    def observed_loss(self, channel: LossChannel) -> LossObservation:
        for observation in self.readback.loss_totals:
            if observation.channel == channel:
                return observation
        raise ValueError("required_channel_missing")

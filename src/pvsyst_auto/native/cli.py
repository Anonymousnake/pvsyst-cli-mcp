"""Concrete workspace backend. Neither importing nor compiling starts the simulator."""

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol

from ..domain import NativeExecutionPlan, NativeReceipt, PdfReportSpec, Runtime, require
from .materialize import (
    PDF_REPORT, RESULT, check_inventory, create_workspace, digest, guard_path, inventory, one, read_regular,
    relative, write_input,
)
from .outputs import emit_sfi
from .readback import observe
from .receipt import Launch, UncertainLaunch, journal, reconcile
from .variant import saved_model
from .windows import check_build, profile_ini, profile_queue, protect_profile, run_contained, verify_profile


@dataclass(frozen=True)
class Simulation:
    workspace: Path
    plan: NativeExecutionPlan
    pdf: PdfReportSpec | None = None

    @property
    def result(self) -> Path:
        return self.workspace / RESULT

    @property
    def pdf_report(self) -> Path:
        return self.workspace / PDF_REPORT

    def path(self, role: str) -> Path:
        return self.workspace / relative(one(self.plan, role))

    def arguments(self) -> list[str]:
        step = "hour" if self.plan.output.cadence_seconds == 3600 else "subhour"
        args = ["run-simulation", f"-w:{self.workspace}", f"-p:{self.path('PRJ').name}",
                f"-v:{self.path('variant').suffix[1:].upper()}", f"-isf:{self.path('SFI')}",
                f"-imf:{self.path('MET')}", f"-ts:{step}", "-rst:1", f"-ocf:{self.result}"]
        if self.pdf is not None:
            args.append(f"-rl:{self.pdf.language}")
            if self.pdf.pages:
                args.append(f"-rp:{','.join(self.pdf.pages)}")
            args.append(f"-rpf:{self.pdf_report}")
        return args


class Transport(Protocol):
    @property
    def profile(self) -> Path: ...

    def validate(self, runtime: Runtime) -> None: ...

    def dispatch(self, simulation: Simulation, resumed: Callable[[], None]) -> None:
        """Signal exactly once on process resume, and return only after the tree exits."""
        ...


@dataclass(frozen=True)
class PVsystCLI:
    executable: Path
    timeout: float

    @property
    def profile(self) -> Path:
        return profile_ini()

    def validate(self, runtime: Runtime) -> None:
        require(type(self.timeout) in (int, float) and 0.001 <= self.timeout <= 86400, "invalid process timeout")
        check_build(self.executable, runtime.build_sha256)

    def dispatch(self, simulation: Simulation, resumed: Callable[[], None]) -> None:
        self.validate(simulation.plan.runtime)
        argv = [str(self.executable), *simulation.arguments()]

        def revalidate():
            self.validate(simulation.plan.runtime)
            inventory(simulation.workspace, simulation.plan, completed=False, phase="pre_dispatch")
            verify_profile(self.profile)

        run_contained(argv, simulation.workspace, self.timeout, resumed, before_resume=revalidate)


class NativeBackend:
    def __init__(self, *, inputs: Mapping[str, bytes], workspace: Path, transport: Transport,
                 case_sha256: str, budget: int | None = None, queue_timeout: float = 60):
        require(type(case_sha256) is str and re.fullmatch("[0-9a-f]{64}", case_sha256), "stable case ID required")
        require(type(queue_timeout) in (int, float) and 0.001 <= queue_timeout <= 86400, "invalid queue timeout")
        require(workspace.is_absolute() and ".." not in workspace.parts, "isolated absolute workspace required")
        self.inputs = inputs
        self.workspace = workspace
        self.transport = transport
        self.case_sha256 = case_sha256
        self.budget = budget
        self.queue_timeout = queue_timeout

    @contextmanager
    def _locked(self):
        profile = self.transport.profile
        require(profile.is_absolute() and ".." not in profile.parts and profile.name.casefold() == "pvsystcli.ini",
                "invalid CLI profile")
        require(not self.workspace.is_relative_to(profile.parent) and not profile.is_relative_to(self.workspace),
                "isolate workspace from profile")
        with profile_queue(profile, self.queue_timeout):
            require(self.transport.profile == profile, "profile changed while queued")
            guard_path(profile)
            guard_path(self.workspace)
            with journal(profile.parent / "native-session") as database:
                yield profile, database

    def reconcile_launch(self, launch_id: str, *, resumed: bool, evidence_sha256: str) -> None:
        with self._locked() as (_, database):
            reconcile(database, self.case_sha256, launch_id, resumed=resumed, evidence_sha256=evidence_sha256)

    @contextmanager
    def request(self, plan: NativeExecutionPlan, *, request_id: str, original_request_sha256: str,
                effective_request_sha256: str, pdf: PdfReportSpec | None = None):
        require(pdf is None or type(pdf) is PdfReportSpec, "invalid PDF report specification")
        with self._locked() as (profile, database):
            launch = Launch(database, self.case_sha256, self.budget, request_id, plan,
                            original_request_sha256, effective_request_sha256)
            try:
                root = self.workspace / launch.launch_id / "PVsyst8.1_Data"
                guard_path(root, within=self.workspace)
                run = WorkspaceRun(Simulation(root, plan, pdf=pdf), launch, profile, self.transport, self.inputs)
                if launch.run_id is not None:
                    run.replay()
                yield run
                require(launch.finished, "incomplete native session")
            except BaseException as error:
                launch.failed(error)
                raise


class WorkspaceRun:
    def __init__(self, simulation, launch, profile, transport, inputs):
        self.simulation = simulation
        self.expect_pdf = simulation.pdf is not None
        self.launch = launch
        self.profile = profile
        self.transport = transport
        self.inputs = inputs
        self.replayed = None
        self.observations = None
        self.phase = "reserved"

    def _inputs(self):
        plan = self.simulation.plan
        bound = dict(self.inputs)
        bound.setdefault(one(plan, "SFI").name, emit_sfi(plan.output))
        check_inventory(plan, bound)
        return bound

    def replay(self) -> None:
        require(self.launch.run_id is not None, "missing sealed run ID")
        self._inputs()
        observations = observe(self.simulation.workspace, self.simulation.plan, expect_pdf=self.expect_pdf)
        self.replayed = self.launch.seal(observations)
        self.phase = "sealed"

    def materialize_inputs(self) -> None:
        require(self.phase == "reserved" and not self.launch.finished, "unexpected materialization")
        inputs = self._inputs()
        self.transport.validate(self.simulation.plan.runtime)
        root = self.simulation.workspace
        create_workspace(root)
        for item in self.simulation.plan.dependencies:
            if item.role not in ("SFI", "variant"):
                write_input(root, item, inputs[item.name])
        self.phase = "materialized"

    def build_sfi_and_variant(self) -> None:
        require(self.phase == "materialized", "materialize inputs first")
        plan = self.simulation.plan
        inputs = self._inputs()
        saved_model(plan, inputs)
        variant = one(plan, "variant")
        write_input(self.simulation.workspace, variant, inputs[variant.name])
        write_input(self.simulation.workspace, one(plan, "SFI"), emit_sfi(plan.output))
        self.phase = "prepared"

    def run_pvsyst_cli(self) -> None:
        require(self.phase == "prepared", "prepare the native variant first")
        plan = self.simulation.plan
        with protect_profile(self.profile, self.simulation.workspace):
            require(self.profile == self.transport.profile, "profile changed before dispatch")
            self.transport.validate(plan.runtime)
            require(self._inputs() == inventory(self.simulation.workspace, plan, completed=False,
                                                phase="pre_dispatch"),
                    "inputs changed before dispatch")
            verify_profile(self.profile)
            self.transport.dispatch(self.simulation, self.launch.started)
            if not self.launch.resumed:
                raise UncertainLaunch("transport did not confirm resume, retry after process exit")
        self.phase = "completed"

    def readback_and_verify(self) -> None:
        require(self.phase == "completed", "missing completed native process")
        self.observations = observe(self.simulation.workspace, self.simulation.plan, expect_pdf=self.expect_pdf)
        self.phase = "verified"

    def seal_receipt(self) -> NativeReceipt:
        require(self.phase == "verified", "mandatory_readback")
        inventory(self.simulation.workspace, self.simulation.plan, completed=True, expect_pdf=self.expect_pdf,
                  phase="seal")
        data = read_regular(self.simulation.result, within=self.simulation.workspace)
        require(digest(data) == self.observations[2], "result changed before sealing")
        receipt = self.launch.seal(self.observations)
        self.phase = "sealed"
        return receipt

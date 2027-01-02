"""The single entry point for compiled, explicitly bound native work."""

from contextlib import AbstractContextManager
import re
from typing import Protocol

from ..domain import (
    Dependency, ModelPlan, NativeExecutionPlan, NativeReceipt, OutputContract, PdfReportSpec, Runtime, require,
)


def _validate_plan(plan: NativeExecutionPlan) -> None:
    require(type(plan) is NativeExecutionPlan, "compile a native plan before launch")
    require(plan.output.cadence_seconds <= 3600 and 3600 % plan.output.cadence_seconds == 0,
            "unsupported native cadence: select hourly or a subdivision of one hour")
    require(plan.compiler_version == plan.runtime.execution_version == plan.output.output_version == "1.0.0",
            "unsupported native semantics: recompile with supported versions")


def compile_native_plan(model: ModelPlan, *, dependencies: tuple[Dependency, ...],
                        materialization_sha256: str, runtime: Runtime,
                        output: OutputContract) -> NativeExecutionPlan:
    plan = NativeExecutionPlan(model, dependencies, materialization_sha256, runtime, output)
    _validate_plan(plan)
    return plan


class WorkspaceRun(Protocol):
    replayed: NativeReceipt | None

    def materialize_inputs(self) -> None: ...

    def build_sfi_and_variant(self) -> None: ...

    def run_pvsyst_cli(self) -> None: ...

    def readback_and_verify(self) -> None: ...

    def seal_receipt(self) -> NativeReceipt: ...


class WorkspaceBackend(Protocol):
    def request(self, plan: NativeExecutionPlan, *, request_id: str, original_request_sha256: str,
                effective_request_sha256: str,
                pdf: PdfReportSpec | None = None) -> AbstractContextManager[WorkspaceRun]: ...


class NativeFiles(Protocol):
    """Read-only native codecs and catalog operations available without a simulator."""

    def roots(self, workspace_root): ...

    def discover_catalog(self, workspace_root, kind, *, query, project, source): ...

    def resolve_component(self, workspace_root, ref, kind): ...

    def inspect_component(self, path): ...

    def normalize_nameplate(self, kind, nameplate): ...

    def create_component(self, kind, nameplate): ...

    def station_file(self, root, reference, extension): ...

    def met_inputs(self, met, sit, station): ...

    def inspect_site(self, data): ...

    def compile(self, model, field, origins, station, weather, met, sit, panel=None, inverter=None, *,
                parent_variant=None, components=()): ...

    def validate(self, receipt: NativeReceipt, inputs, results, weather, origins) -> None: ...

    def project(self, root, project, variant, year): ...

    def layout(self, dependency): ...

    def ratings(self, model, panel=None, inverter=None, *, components=()): ...

    def capacity(self, model, inputs, dependencies): ...

    def validate_project(self, plan, inputs): ...


class NativeProvider(Protocol):
    runtime: Runtime | None
    files: NativeFiles

    def backend(self, inputs, *, case_id, budget=None, replay=False) -> WorkspaceBackend: ...

    def convert(self, station, weather) -> tuple[bytes, bytes]: ...

    def results(self, receipt: NativeReceipt, *, replay: bool = False) -> bytes: ...

    def pdf_report(self, receipt: NativeReceipt, *, replay: bool = False) -> bytes | None: ...


class NativeWorkspaceSession:
    def __init__(self, backend: WorkspaceBackend):
        self.backend = backend

    def run(self, plan: NativeExecutionPlan, *, request_id: str, original_request_sha256: str,
            effective_request_sha256: str, pdf: PdfReportSpec | None = None) -> NativeReceipt:
        _validate_plan(plan)
        require(pdf is None or type(pdf) is PdfReportSpec, "invalid PDF report specification")
        require(type(request_id) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", request_id),
                "invalid request ID")
        for digest in (original_request_sha256, effective_request_sha256):
            require(type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest), "invalid request SHA-256")
        options = {} if pdf is None else {"pdf": pdf}
        with self.backend.request(plan, request_id=request_id, original_request_sha256=original_request_sha256,
                                  effective_request_sha256=effective_request_sha256, **options) as run:
            receipt = run.replayed
            if receipt is None:
                run.materialize_inputs()
                run.build_sfi_and_variant()
                run.run_pvsyst_cli()
                run.readback_and_verify()
                receipt = run.seal_receipt()
            require(type(receipt) is NativeReceipt and receipt.execution == plan
                    and receipt.original_request_sha256 == original_request_sha256
                    and receipt.effective_request_sha256 == effective_request_sha256,
                    "receipt binding mismatch")
            return receipt

"""The single entry point for compiled, explicitly bound native work."""

from contextlib import AbstractContextManager
import re
from typing import Protocol

from .codecs import decode_component

from ..domain import (
    Dependency, ModelPlan, NativeExecutionPlan, NativeReceipt, OutputContract, Runtime, require,
)


def _validate_plan(plan: NativeExecutionPlan) -> None:
    require(type(plan) is NativeExecutionPlan, "compile a native plan before launch")
    require(plan.output.cadence_seconds <= 3600 and 3600 % plan.output.cadence_seconds == 0,
            "unsupported native cadence: select hourly or a subdivision of one hour")
    require(plan.compiler_version == plan.runtime.execution_version == plan.output.output_version == "1.0.0",
            "unsupported native semantics: recompile with supported versions")
    if plan.model.spec.intent.export_limit_kw is not None:
        require("E_Grid" in plan.output.required_variables, "required_channel_missing: grid export limit")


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
                effective_request_sha256: str) -> AbstractContextManager[WorkspaceRun]: ...


class NativeProvider(Protocol):
    runtime: Runtime

    def backend(self, inputs, *, case_id, budget, replay) -> WorkspaceBackend: ...

    def convert(self, station, weather) -> tuple[bytes, bytes]: ...

    def compile(self, model, field, origins, station, weather, met, sit, panel, inverter, *, parent_variant): ...

    def results(self, receipt: NativeReceipt, *, replay: bool) -> bytes: ...

    def validate(self, receipt: NativeReceipt, inputs, results, weather, origins) -> None: ...


class NativeWorkspaceSession:
    def __init__(self, backend: WorkspaceBackend):
        self.backend = backend

    def run(self, plan: NativeExecutionPlan, *, request_id: str, original_request_sha256: str,
            effective_request_sha256: str) -> NativeReceipt:
        _validate_plan(plan)
        require(type(request_id) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", request_id),
                "invalid request ID")
        for digest in (original_request_sha256, effective_request_sha256):
            require(type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest), "invalid request SHA-256")
        with self.backend.request(plan, request_id=request_id, original_request_sha256=original_request_sha256,
                                  effective_request_sha256=effective_request_sha256) as run:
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
            limit = plan.model.spec.intent.export_limit_kw
            if limit is not None:
                grid, = (series for series in receipt.readback.series if series.variable == "E_Grid")
                require(max(grid.samples) <= limit * plan.output.cadence_seconds / 3600 + 0.001,
                        "inconsistent_results: metered export exceeds grid limit")
            return receipt

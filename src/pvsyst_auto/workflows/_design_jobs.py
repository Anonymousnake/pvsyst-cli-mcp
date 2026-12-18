"""Background submission and polling for the design workflow."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._design_outputs import design_job_targets
from pvsyst_auto.workflows._sim_jobs import poll_sim_job, submit_sim_job


_TOOL = "pvsyst_simulate_design"


def submit_design_job(*, workspace: Path, spec_dict: dict, extras: dict,
                      runtime: Any, runner: Callable[[], dict]) -> dict:
    targets = design_job_targets(workspace, spec_dict, extras)
    targets.ensure_supported()
    return submit_sim_job(
        workspace=workspace, tool_name=_TOOL,
        request_payload={"spec": spec_dict, "extras": extras},
        output_targets=list(targets.targets), family_prefixes=targets.family_prefixes,
        runtime=runtime, runner=runner,
    )


def poll_design_job(workspace: Path, *, job_id: str) -> dict:
    return poll_sim_job(workspace, tool_name=_TOOL, job_id=job_id)

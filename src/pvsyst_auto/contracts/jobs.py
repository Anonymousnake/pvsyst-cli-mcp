"""Shared background job lifecycle constants, target descriptors, and errors."""
from __future__ import annotations

from dataclasses import dataclass


JOB_STATUS_QUEUED = "queued"
JOB_STATUS_RUNNING = "running"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_FAILED = "failed"
JOB_STATUS_NEEDS_ATTENTION = "needs_attention"

ACTIVE_JOB_STATUSES = frozenset({JOB_STATUS_QUEUED, JOB_STATUS_RUNNING})
TERMINAL_JOB_STATUSES = frozenset({JOB_STATUS_COMPLETED, JOB_STATUS_FAILED, JOB_STATUS_NEEDS_ATTENTION})


class BackgroundJobUnsupportedError(ValueError):
    """Raised when a caller requests background execution for a mode without statically enumerable output targets."""


@dataclass(frozen=True)
class JobTargetSet:
    """Normalized workspace-relative output targets and optional family prefixes reserved by a background job."""

    targets: tuple[str, ...]
    family_prefixes: tuple[str, ...] = ()
    unsupported_reason: str | None = None

    def ensure_supported(self) -> None:
        if self.unsupported_reason:
            raise BackgroundJobUnsupportedError(self.unsupported_reason)

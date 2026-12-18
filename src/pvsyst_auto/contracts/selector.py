"""Typed evidence-gating contracts for multi-architecture design selection."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class SelectorCandidateGate:
    """Per-candidate eligibility assessment separating numeric rank from recommendation eligibility."""

    label: str
    eligible: bool
    confidence_tier: str  # "green" | "yellow" | "red"
    red_count: int = 0
    yellow_count: int = 0
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "eligible": self.eligible,
            "confidence_tier": self.confidence_tier,
            "red_count": self.red_count,
            "yellow_count": self.yellow_count,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class SelectorGateDecision:
    """Aggregate recommendation decision separating numeric top score from gate-approved recommendation."""

    numeric_top_label: str | None
    recommended_label: str | None
    top_blocked_by_gate: bool
    diagnostic_only: bool
    reason: str | None = None
    candidates: tuple[SelectorCandidateGate, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["candidates"] = [c.to_dict() for c in self.candidates]
        return data

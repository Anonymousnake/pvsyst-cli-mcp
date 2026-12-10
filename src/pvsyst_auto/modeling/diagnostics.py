"""Three-tier plain-language modeling diagnostics: physical infeasible, backend unsupported, and CLI warnings."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

PHYSICAL_INFEASIBLE = "physical_infeasible"
BACKEND_UNSUPPORTED = "backend_unsupported"
CLI_UNVERIFIED_WARNING = "cli_unverified_warning"

_BLOCKING_CATEGORIES = frozenset((PHYSICAL_INFEASIBLE, BACKEND_UNSUPPORTED))


@dataclass(frozen=True)
class ModelingDiagnostic:
    """Structured pre-simulation diagnostic with a clear PV engineering message."""

    category: str  # physical_infeasible | backend_unsupported | cli_unverified_warning
    field: str
    message: str
    orientation_id: int | None = None

    @property
    def blocking(self) -> bool:
        return self.category in _BLOCKING_CATEGORIES

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["blocking"] = self.blocking
        if out["orientation_id"] is None:
            del out["orientation_id"]
        return out

    def to_issue(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "category": self.category,
            "message": self.message,
            **({"orientation_id": self.orientation_id} if self.orientation_id is not None else {}),
        }

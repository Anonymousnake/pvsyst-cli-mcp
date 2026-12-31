"""Resolve physical inputs, size circuits and solve fixed-plane designs."""

from .electrical import validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .project import Field, evidence_holds, placement, resolve_fields, solve
from .reconcile import reconcile
from .roof import RoofOptions, plan_roof_layout
from .shading import annual_shading
from .wiring import expand_wiring

__all__ = (
    "Field", "GroundOptions", "RoofOptions", "annual_shading", "evidence_holds", "expand_wiring",
    "placement", "plan_ground_layout", "plan_roof_layout", "reconcile", "resolve_fields",
    "solve", "validate_electrical",
)

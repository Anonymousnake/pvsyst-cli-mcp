"""Resolve physical inputs, size circuits and place arrays."""

from .electrical import validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .project import Field, evidence_holds, placement, resolve_fields, solve
from .reconcile import reconcile
from .roof import RoofOptions, plan_roof_layout
from .scene import resolve_scene
from .shading import annual_shading
from .wiring import check_inventory, expand_wiring

__all__ = (
    "Field", "GroundOptions", "RoofOptions", "annual_shading", "check_inventory", "evidence_holds", "expand_wiring",
    "placement", "plan_ground_layout", "plan_roof_layout", "reconcile", "resolve_fields",
    "resolve_scene", "solve", "validate_electrical",
)

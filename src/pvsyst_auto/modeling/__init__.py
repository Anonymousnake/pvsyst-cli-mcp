"""Reconcile cited facts and evaluate physical designs."""

from .electrical import validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .reconcile import ReconciliationIntent, reconcile
from .roof import RoofOptions, plan_roof_layout, roof_holds
from .shading import annual_shading
from .wiring import propose_wiring

__all__ = (
    "GroundOptions", "ReconciliationIntent", "RoofOptions", "annual_shading",
    "plan_ground_layout", "plan_roof_layout", "propose_wiring", "reconcile",
    "roof_holds", "validate_electrical",
)

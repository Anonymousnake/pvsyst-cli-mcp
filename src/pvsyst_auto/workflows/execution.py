"""Stable workflow operations for configuring, comparing and delivering a design."""
from ._package_result import compact_execution, delivery_preflight, finish_delivery
from ._input_resolution import resolve_project_inputs, summarize_sources
from ._simulation_weather import check_run_weather
from ._cabling_feedback import maybe_run_design_cad_and_cabling, preflight_design_cad_targets

__all__ = [
    "check_run_weather", "compact_execution", "delivery_preflight", "finish_delivery",
    "maybe_run_design_cad_and_cabling", "preflight_design_cad_targets", "resolve_project_inputs", "summarize_sources",
]

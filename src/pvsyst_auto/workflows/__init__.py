"""Lazy public exports of PVsyst workflows operations."""
from importlib import import_module

_OPERATIONS = {
    "build_preconstruction_excel_sheets": "_delivery_hooks",
    "compute_bifacial_view_factor_3d": "_bifacial_vf",
    "compute_shading_factor_table": "_shading_table",
    "evaluate_8760_from_shading_table": "_shading_table",
    "inject_preconstruction_sheets_into_xlsx": "_delivery_hooks",
    "optimize_predesign_pareto": "_pareto_opt",
    "simulate_string_electrical_mismatch": "_shade_mismatch",
}
__all__ = list(_OPERATIONS)


def __getattr__(name):
    if name not in _OPERATIONS:
        raise AttributeError(name)
    value = getattr(import_module(f".{_OPERATIONS[name]}", __name__), name)
    globals()[name] = value
    return value

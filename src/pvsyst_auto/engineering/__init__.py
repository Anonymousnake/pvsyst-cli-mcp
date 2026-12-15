"""Lazy public exports of PVsyst engineering operations."""
from importlib import import_module

_OPERATIONS = {
    "diagnose_scada_iec61724": "_scada_diag",
    "simulate_mv_loadflow_and_short_circuit": "_mv_powerflow",
    "simulate_transformer_thermal_ageing": "_tx_thermal",
}
__all__ = list(_OPERATIONS)


def __getattr__(name):
    if name not in _OPERATIONS:
        raise AttributeError(name)
    value = getattr(import_module(f".{_OPERATIONS[name]}", __name__), name)
    globals()[name] = value
    return value

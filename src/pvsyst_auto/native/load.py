"""Compatibility interface for existing Python consumers of native/load."""
from pvsyst_auto.native.load_records import (
    flat_load, grid_limit_state, horizon_state, native_load_block, p50_state,
    replace_grid_limit, replace_horizon, replace_p50,
)
from pvsyst_auto.native import load_records as _records
from pvsyst_auto.workflows.load_variant import create_native_load_variant


def __getattr__(name):
    return getattr(_records, name)

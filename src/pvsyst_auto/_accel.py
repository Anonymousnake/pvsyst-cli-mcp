"""Optional native Rust accelerator (`pvsyst_auto._core_rs`) loader with transparent Python fallback.

Set ``PVSYST_DISABLE_RUST=1`` in the environment to force pure-Python fallback (useful for
cross-backend parity verification and debugging).
"""
from __future__ import annotations

import os
from types import ModuleType

_RUST_CORE: ModuleType | None = None
_RUST_CHECKED = False


def get_rust_core() -> ModuleType | None:
    """Return the compiled ``pvsyst_auto._core_rs`` extension module if available and enabled."""
    global _RUST_CORE, _RUST_CHECKED
    if os.environ.get("PVSYST_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes"):
        return None
    if not _RUST_CHECKED:
        _RUST_CHECKED = True
        try:
            from pvsyst_auto import _core_rs  # type: ignore[attr-defined]
            _RUST_CORE = _core_rs
        except ImportError:
            _RUST_CORE = None
    return _RUST_CORE


def rust_accelerator_info() -> dict[str, object]:
    """Return diagnostic metadata indicating whether the native Rust kernel is active."""
    mod = get_rust_core()
    return {
        "enabled": mod is not None,
        "version": getattr(mod, "__version__", None) if mod is not None else None,
        "disabled_by_env": os.environ.get("PVSYST_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes"),
    }

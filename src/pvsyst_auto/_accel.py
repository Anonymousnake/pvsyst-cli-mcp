"""Mandatory native Rust core (`pvsyst_auto._core_rs`) loader.

Since ``v0.45.0``, the compiled PyO3/abi3 extension ``pvsyst_auto._core_rs`` is required
(precompiled wheels are published on PyPI for Windows x64, Linux manylinux x64, and macOS arm64;
source installs compile via maturin).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
import sys
import threading
from types import ModuleType

EXPECTED_RUST_CORE_VERSION = "0.100.0"
_RUST_CORE: ModuleType | None = None
_LOAD_LOCK = threading.Lock()


def _load_installed_core_rs() -> tuple[ModuleType | None, str | None]:
    """Locate a matching compiled ``pvsyst_auto._core_rs`` extension in another ``sys.path`` entry.

    Allows source-checkout launchers (such as ``pvsyst_mcp_server.py`` or ``PYTHONPATH=src``)
    to load the compiled extension from an installed wheel in ``site-packages`` when the
    checkout's ``src/pvsyst_auto/`` directory does not contain an in-place build.
    """
    this_pkg_dir = Path(__file__).resolve().parent
    seen: set[Path] = {this_pkg_dir}
    mismatched_version: str | None = None
    for entry in sys.path:
        if not entry:
            continue
        try:
            candidate_dir = (Path(entry) / "pvsyst_auto").resolve()
        except OSError:
            continue
        if candidate_dir in seen or not candidate_dir.is_dir():
            continue
        seen.add(candidate_dir)
        spec = importlib.machinery.PathFinder.find_spec("pvsyst_auto._core_rs", [str(candidate_dir)])
        if spec is None or spec.loader is None:
            continue
        prev_mod = sys.modules.get("pvsyst_auto._core_rs")
        try:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            if prev_mod is None:
                sys.modules.pop("pvsyst_auto._core_rs", None)
            else:
                sys.modules["pvsyst_auto._core_rs"] = prev_mod
            raise
        ver = str(getattr(mod, "__version__", "") or "")
        if ver != EXPECTED_RUST_CORE_VERSION:
            mismatched_version = ver or "unknown"
            if prev_mod is None:
                sys.modules.pop("pvsyst_auto._core_rs", None)
            else:
                sys.modules["pvsyst_auto._core_rs"] = prev_mod
            continue
        sys.modules["pvsyst_auto._core_rs"] = mod
        pkg = sys.modules.get("pvsyst_auto")
        if pkg is not None:
            setattr(pkg, "_core_rs", mod)
        return mod, None
    return None, mismatched_version


def require_rust_core() -> ModuleType:
    """Return the compiled ``pvsyst_auto._core_rs`` extension module or raise a clear RuntimeError."""
    global _RUST_CORE
    if _RUST_CORE is not None:
        return _RUST_CORE
    with _LOAD_LOCK:
        if _RUST_CORE is not None:
            return _RUST_CORE
        mismatched: str | None = None
        import_err: ImportError | None = None
        try:
            from pvsyst_auto import _core_rs  # type: ignore[attr-defined]
            ver = str(getattr(_core_rs, "__version__", "") or "")
            if ver == EXPECTED_RUST_CORE_VERSION:
                _RUST_CORE = _core_rs
                return _RUST_CORE
            mismatched = ver or "unknown"
        except ImportError as exc:
            import_err = exc

        installed, other_mismatched = _load_installed_core_rs()
        if installed is not None:
            _RUST_CORE = installed
            return _RUST_CORE
        found_ver = mismatched or other_mismatched
        if found_ver is not None:
            raise RuntimeError(
                f"Native Rust core 'pvsyst_auto._core_rs' version {found_ver!r} does not match "
                f"required version {EXPECTED_RUST_CORE_VERSION!r}. "
                "Upgrade your wheel (`pip install --upgrade pvsyst-cli-mcp`) or rebuild in-place (`maturin develop --release`)."
            ) from import_err
        raise RuntimeError(
            f"Native Rust core 'pvsyst_auto._core_rs' ({EXPECTED_RUST_CORE_VERSION}) is required in pvsyst-cli-mcp >= 0.45.0. "
            "Install a prebuilt wheel (`pip install --upgrade pvsyst-cli-mcp`) or build from source with maturin + Rust."
        ) from import_err


def get_rust_core() -> ModuleType:
    """Return the compiled ``pvsyst_auto._core_rs`` extension module (always required)."""
    return require_rust_core()


def rust_accelerator_info() -> dict[str, object]:
    """Return diagnostic metadata for the active native Rust core."""
    mod = require_rust_core()
    return {
        "enabled": True,
        "required": True,
        "version": getattr(mod, "__version__", None),
    }

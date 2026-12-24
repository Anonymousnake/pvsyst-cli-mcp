"""Identity checks for catalog ONDs and their bare native filename references."""
from __future__ import annotations

from typing import Any

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import safe_filename


def matches_ond_origin(entry: dict[str, Any], library: str) -> bool:
    """The loader uses bare workspace filenames and qualified builtin IDs."""
    try:
        filename = safe_filename(entry.get("native_filename"), ".OND", 180)
    except ValueError:
        return False
    expected_id = filename if library == "workspace" else f"{library}:{filename}"
    return entry.get("component_id") == expected_id and entry.get("library", library) == library


def workspace_ond_names(store: ComponentStore) -> set[str]:
    """Native lookup prefers workspace files even when catalog parsing or electrical checks reject them."""
    folder = store._folder("OND", "workspace")
    try:
        return {path.name.casefold() for path in folder.iterdir() if path.suffix.casefold() == ".ond"}
    except FileNotFoundError:
        return set()

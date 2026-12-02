"""Independent file-backed component catalog store, index search, and PVsyst workspace sync."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, safe_filename

INDEX_SCHEMA_VERSION = 1
CATALOG_SUBDIRS: dict[str, tuple[str, str]] = {
    "PAN": ("PVmodules", ".PAN"),
    "OND": ("Inverters", ".OND"),
    "BESS": ("Batteries", ".BTR"),
}
BESS_SPEC_DIR = "BessSystems"
PROVENANCE_DIR = "Provenance"
INDEX_FILENAME = "catalog_index.json"
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def default_catalog_dir() -> Path:
    env = os.environ.get("PVSYST_CATALOG_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.cwd() / "pvsyst_catalog"


def make_component_id(component_type: str, manufacturer: str, model: str) -> str:
    ctype = "BESS" if component_type.upper() == "BTR" else component_type.upper()
    raw = f"{ctype}_{manufacturer}_{model}"
    slug = _SLUG_RE.sub("_", raw).strip("._-")
    if not slug:
        raise ValueError("Cannot derive a valid component_id from manufacturer and model")
    return slug[:120]


def make_native_filename(component_type: str, stem: str) -> str:
    ctype = "BESS" if component_type.upper() == "BTR" else component_type.upper()
    _, ext = CATALOG_SUBDIRS[ctype]
    clean = _SLUG_RE.sub("_", stem).strip("._-")
    if clean.lower().endswith(ext.lower()):
        clean = clean[: -len(ext)]
    name = f"{clean[:140]}{ext}"
    return safe_filename(name, ext)


def _check_safe_dir(root: Path, sub: str | None = None, *, create: bool = False) -> Path:
    if root.exists() and is_reparse_point(root):
        raise ValueError("Catalog root cannot be a symlink or reparse point")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()
    if sub is None:
        return resolved_root
    target = resolved_root / sub
    if target.exists() and is_reparse_point(target):
        raise ValueError(f"Catalog folder {sub!r} cannot be a symlink or reparse point")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    resolved_target = target.resolve()
    if resolved_target != resolved_root and resolved_root not in resolved_target.parents:
        raise ValueError(f"Catalog folder {sub!r} resolves outside catalog root")
    return resolved_target


def _casefold_collision(folder: Path, filename: str) -> Path | None:
    if not folder.is_dir():
        return None
    target_cf = filename.casefold()
    for entry in folder.iterdir():
        if entry.name.casefold() == target_cf:
            return entry
    return None


class CatalogStore:
    """Thread-safe, symlink-guarded independent PVsyst component library."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else default_catalog_dir()
        self._lock = threading.RLock()

    def _index_path(self, *, create: bool = False) -> Path:
        r = _check_safe_dir(self.root, create=create)
        idx = r / INDEX_FILENAME
        if idx.exists() and is_reparse_point(idx):
            raise ValueError("catalog_index.json cannot be a symlink or reparse point")
        return idx

    def load_index(self) -> dict[str, Any]:
        with self._lock:
            idx = self._index_path(create=False)
            if not idx.is_file():
                return {"schema_version": INDEX_SCHEMA_VERSION, "components": {}}
            data = json.loads(idx.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
                raise ValueError("Corrupted catalog_index.json")
            return data

    def _save_index(self, index_data: dict[str, Any]) -> Path:
        idx = self._index_path(create=True)
        encoded = (json.dumps(index_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        atomic_replace(idx, encoded)
        return idx

    def save_component(
        self,
        *,
        component_id: str,
        component_type: str,
        native_filename: str,
        native_bytes: bytes,
        index_entry: dict[str, Any],
        provenance_record: dict[str, Any],
        bess_spec: dict[str, Any] | None = None,
        overwrite: bool = False,
    ) -> dict[str, str]:
        """Atomically persist native file, optional BESS spec, provenance, and index entry."""
        ctype = "BESS" if component_type.upper() == "BTR" else component_type.upper()
        subdir, ext = CATALOG_SUBDIRS[ctype]
        safe_native = safe_filename(native_filename, ext)
        safe_prov = safe_filename(f"{component_id}.provenance.json", ".json")
        safe_bess = safe_filename(f"{component_id}.bess.json", ".json") if bess_spec is not None else None

        with self._lock:
            native_dir = _check_safe_dir(self.root, subdir, create=True)
            prov_dir = _check_safe_dir(self.root, PROVENANCE_DIR, create=True)
            bess_dir = _check_safe_dir(self.root, BESS_SPEC_DIR, create=True) if safe_bess else None

            native_path = native_dir / safe_native
            prov_path = prov_dir / safe_prov
            bess_path = (bess_dir / safe_bess) if (bess_dir and safe_bess) else None

            index_data = self.load_index()
            existing_id_match = next(
                (k for k in index_data["components"] if k.casefold() == component_id.casefold()),
                None,
            )
            if not overwrite:
                if existing_id_match is not None:
                    raise FileExistsError(f"Component {component_id!r} already exists in catalog (pass overwrite=True)")
                for folder, fname in ((native_dir, safe_native), (prov_dir, safe_prov)):
                    if _casefold_collision(folder, fname) is not None:
                        raise FileExistsError(f"Catalog file already exists: {folder.name}/{fname}")
                if bess_dir and safe_bess and _casefold_collision(bess_dir, safe_bess) is not None:
                    raise FileExistsError(f"Catalog BESS spec already exists: {BESS_SPEC_DIR}/{safe_bess}")

            for p in (native_path, prov_path, bess_path):
                if p is not None and p.exists() and is_reparse_point(p):
                    raise ValueError(f"Target catalog file cannot be a symlink or reparse point: {p.name}")

            # Snapshot prior bytes for clean rollback if any subsequent write fails.
            snapshots: list[tuple[Path, bytes | None]] = []
            for p in (native_path, prov_path, bess_path):
                if p is not None:
                    snapshots.append((p, p.read_bytes() if p.is_file() else None))
            idx_path = self._index_path(create=True)
            snapshots.append((idx_path, idx_path.read_bytes() if idx_path.is_file() else None))

            try:
                atomic_replace(native_path, native_bytes)
                prov_bytes = (json.dumps(provenance_record, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                atomic_replace(prov_path, prov_bytes)
                if bess_path is not None and bess_spec is not None:
                    bess_bytes = (json.dumps(bess_spec, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                    atomic_replace(bess_path, bess_bytes)

                entry_copy = dict(index_entry)
                entry_copy["sha256"] = hashlib.sha256(native_bytes).hexdigest()
                entry_copy["native_relpath"] = f"{subdir}/{safe_native}"
                entry_copy["provenance_relpath"] = f"{PROVENANCE_DIR}/{safe_prov}"
                if bess_path is not None and safe_bess is not None:
                    entry_copy["bess_spec_relpath"] = f"{BESS_SPEC_DIR}/{safe_bess}"
                if existing_id_match and existing_id_match != component_id:
                    del index_data["components"][existing_id_match]
                index_data["components"][component_id] = entry_copy
                self._save_index(index_data)
            except BaseException:
                for p, prev in reversed(snapshots):
                    try:
                        if prev is None:
                            p.unlink(missing_ok=True)
                        else:
                            atomic_replace(p, prev)
                    except OSError:
                        pass
                raise

            out = {
                "native_file": str(native_path),
                "provenance_file": str(prov_path),
                "index_file": str(idx_path),
            }
            if bess_path is not None:
                out["bess_spec_file"] = str(bess_path)
            return out

    def get(self, component_id: str) -> dict[str, Any]:
        with self._lock:
            index_data = self.load_index()
            entry = index_data["components"].get(component_id)
            if entry is None:
                raise FileNotFoundError(f"Component {component_id!r} not found in catalog")
            r = _check_safe_dir(self.root, create=False)
            prov_path = r / entry["provenance_relpath"]
            prov = json.loads(prov_path.read_text(encoding="utf-8")) if prov_path.is_file() else None
            bess = None
            if entry.get("bess_spec_relpath"):
                bp = r / entry["bess_spec_relpath"]
                if bp.is_file():
                    bess = json.loads(bp.read_text(encoding="utf-8"))
            return {"component_id": component_id, "entry": entry, "provenance": prov, "bess_spec": bess}

    def search(
        self,
        *,
        component_type: str | None = None,
        manufacturer: str | None = None,
        query: str | None = None,
        min_power_kw: float | None = None,
        max_power_kw: float | None = None,
        ac_voltage_v: float | None = None,
        coupling_type: str | None = None,
        min_idc_per_mppt_a: float | None = None,
        verified_only: bool = False,
    ) -> list[dict[str, Any]]:
        ctype_filter = None
        if component_type:
            ctype_filter = "BESS" if component_type.upper() == "BTR" else component_type.upper()
        q = query.casefold().strip() if query else None
        mfr = manufacturer.casefold().strip() if manufacturer else None

        results: list[dict[str, Any]] = []
        index_data = self.load_index()
        for cid, entry in sorted(index_data["components"].items()):
            if ctype_filter and entry.get("component_type") != ctype_filter:
                continue
            if mfr and mfr not in str(entry.get("manufacturer", "")).casefold():
                continue
            if q:
                hay = f"{cid} {entry.get('manufacturer', '')} {entry.get('model', '')} {entry.get('native_filename', '')}".casefold()
                if q not in hay:
                    continue
            if verified_only and not entry.get("native_verified", False):
                continue
            specs = entry.get("specs", {})
            p_kw = specs.get("pnom_ac_kw") or specs.get("rated_power_kw") or (
                (specs.get("pnom_w") / 1000.0) if specs.get("pnom_w") else None
            )
            if min_power_kw is not None and (p_kw is None or p_kw < min_power_kw):
                continue
            if max_power_kw is not None and (p_kw is None or p_kw > max_power_kw):
                continue
            if ac_voltage_v is not None:
                v_ac = specs.get("vout_ac_v") or specs.get("ac_voltage_v")
                if v_ac is None or abs(float(v_ac) - ac_voltage_v) > 15.0:
                    continue
            if coupling_type is not None and specs.get("coupling_type") != coupling_type:
                continue
            if min_idc_per_mppt_a is not None:
                idc_m = specs.get("idc_max_per_mppt_a")
                if idc_m is None or float(idc_m) < min_idc_per_mppt_a:
                    continue
            results.append({"component_id": cid, **entry})
        return results

    def sync_to_workspace(
        self,
        workspace: Path | str,
        *,
        component_ids: list[str] | None = None,
        overwrite: bool = False,
        include_bess_specs: bool = False,
    ) -> dict[str, Any]:
        """Copy catalog .PAN/.OND/.BTR files into a PVsyst workspace's ComposPV/ tree."""
        ws = Path(workspace)
        if not ws.is_dir() or is_reparse_point(ws):
            raise ValueError(f"Workspace must be an existing non-symlink directory: {workspace}")
        ws_resolved = ws.resolve()
        compos = ws_resolved / "ComposPV"
        if compos.exists() and is_reparse_point(compos):
            raise ValueError("Workspace ComposPV directory cannot be a symlink or reparse point")
        compos.mkdir(parents=True, exist_ok=True)

        with self._lock:
            index_data = self.load_index()
            all_items = index_data["components"]
            if component_ids is not None:
                missing = [cid for cid in component_ids if cid not in all_items]
                if missing:
                    raise FileNotFoundError(f"Unknown catalog component_id(s): {', '.join(missing)}")
                selected = [(cid, all_items[cid]) for cid in component_ids]
            else:
                selected = sorted(all_items.items())

            root_dir = _check_safe_dir(self.root, create=False)
            copied: list[dict[str, str]] = []
            skipped_existing: list[dict[str, str]] = []

            for cid, entry in selected:
                ctype = entry["component_type"]
                subdir, ext = CATALOG_SUBDIRS[ctype]
                src = (root_dir / entry["native_relpath"]).resolve()
                if not src.is_file() or root_dir not in src.parents:
                    raise FileNotFoundError(f"Catalog native file missing or invalid for {cid}: {entry['native_relpath']}")
                dest_dir = compos / subdir
                if dest_dir.exists() and is_reparse_point(dest_dir):
                    raise ValueError(f"Workspace ComposPV/{subdir} cannot be a symlink or reparse point")
                dest_dir.mkdir(parents=True, exist_ok=True)
                fname = safe_filename(src.name, ext)
                dest = dest_dir / fname
                collision = _casefold_collision(dest_dir, fname)
                if collision is not None and not overwrite:
                    skipped_existing.append({"component_id": cid, "destination": str(collision)})
                    continue
                if dest.exists() and is_reparse_point(dest):
                    raise ValueError(f"Workspace destination cannot be a symlink: {dest}")
                atomic_replace(dest, src.read_bytes())
                record = {"component_id": cid, "component_type": ctype, "destination": str(dest)}

                if include_bess_specs and entry.get("bess_spec_relpath"):
                    b_src = (root_dir / entry["bess_spec_relpath"]).resolve()
                    if b_src.is_file() and root_dir in b_src.parents:
                        ud = ws_resolved / "UserData"
                        if ud.exists() and is_reparse_point(ud):
                            raise ValueError("Workspace UserData cannot be a symlink or reparse point")
                        b_dir = ud / "BessCatalog"
                        if b_dir.exists() and is_reparse_point(b_dir):
                            raise ValueError("Workspace UserData/BessCatalog cannot be a symlink or reparse point")
                        b_dir.mkdir(parents=True, exist_ok=True)
                        b_dest = b_dir / safe_filename(b_src.name, ".json")
                        atomic_replace(b_dest, b_src.read_bytes())
                        record["bess_spec_destination"] = str(b_dest)

                copied.append(record)

            return {
                "status": "synced",
                "workspace": str(ws_resolved),
                "copied_count": len(copied),
                "skipped_existing_count": len(skipped_existing),
                "copied": copied,
                "skipped_existing": skipped_existing,
            }

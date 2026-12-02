"""Independent file-backed component catalog store, index search, and PVsyst workspace sync."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from pvsyst_auto.catalog._io import (
    assert_no_reparse_ancestors,
    assert_within_allowed_root,
    catalog_read_lock,
    catalog_write_lock,
    clear_journal,
    read_regular_file_anchored,
    stage_journal_backups,
    verify_dir_handle_contained,
    workspace_sync_lock,
    write_journal,
)
from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, publish_new, safe_filename

_PAN_VMAX_UL_RE = re.compile(r"^\s*VMaxUL\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*$", re.MULTILINE)


class CatalogPostCommitError(RuntimeError):
    """Raised when catalog_index.json committed successfully but post-commit cleanup failed."""

    def __init__(self, message: str, *, artifacts: dict[str, str]) -> None:
        super().__init__(message)
        self.artifacts = artifacts
        self.committed = True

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
_COMPONENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_OTHER_COMPONENT_EXTS = {".pan", ".ond", ".btr", ".json"}


def default_catalog_dir() -> Path:
    env = os.environ.get("PVSYST_CATALOG_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.cwd() / "pvsyst_catalog"


def _normalize_ctype(component_type: str) -> str:
    raw = str(component_type or "").strip().upper()
    ctype = "BESS" if raw == "BTR" else raw
    if ctype not in CATALOG_SUBDIRS:
        raise ValueError(f"Unsupported component_type {component_type!r}; expected PAN, OND, or BESS")
    return ctype


def validate_component_id(component_id: Any) -> str:
    if not isinstance(component_id, str) or not component_id or component_id != component_id.strip():
        raise ValueError("component_id must be a non-empty string without surrounding whitespace")
    if ".." in component_id or not _COMPONENT_ID_RE.fullmatch(component_id):
        raise ValueError("component_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$ and not contain '..'")
    safe_filename(f"{component_id}.provenance.json", ".json")
    return component_id


def make_component_id(component_type: str, manufacturer: str, model: str) -> str:
    ctype = _normalize_ctype(component_type)
    raw = f"{ctype}_{manufacturer}_{model}"
    slug = _SLUG_RE.sub("_", raw).strip("._-")
    while ".." in slug:
        slug = slug.replace("..", "_")
    if not slug:
        raise ValueError("Cannot derive a valid component_id from manufacturer and model")
    return validate_component_id(slug[:120])


def make_native_filename(component_type: str, stem: str) -> str:
    ctype = _normalize_ctype(component_type)
    _, ext = CATALOG_SUBDIRS[ctype]
    clean = _SLUG_RE.sub("_", stem).strip("._-")
    while ".." in clean:
        clean = clean.replace("..", "_")
    if clean.lower().endswith(ext.lower()):
        clean = clean[: -len(ext)]
    name = f"{clean[:140]}{ext}"
    return safe_filename(name, ext)


def validate_explicit_native_filename(component_type: str, filename: Any) -> str:
    """Strictly validate a caller-supplied native filename without silently mutating it."""
    ctype = _normalize_ctype(component_type)
    _, ext = CATALOG_SUBDIRS[ctype]
    if not isinstance(filename, str) or not filename or filename != filename.strip() or not filename.isprintable():
        raise ValueError("native_filename must be a non-empty printable filename without surrounding spaces")
    if "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("native_filename must not contain path separators or '..'")
    if filename.lower().endswith(ext.lower()):
        candidate = filename
    else:
        suffix = Path(filename).suffix.lower()
        if suffix in _OTHER_COMPONENT_EXTS:
            raise ValueError(f"native_filename extension {suffix!r} does not match {ctype} ({ext})")
        candidate = f"{filename}{ext}"
    return safe_filename(candidate, ext)


def _check_safe_subdir(root_dir: Path, sub: str, *, create: bool = False) -> Path:
    target = root_dir / sub
    if is_reparse_point(target):
        raise ValueError(f"Catalog folder {sub!r} cannot be a symlink or reparse point")
    if target.exists() and not target.is_dir():
        raise ValueError(f"Catalog folder {sub!r} exists and is not a directory")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    resolved_target = target.resolve()
    if resolved_target.parent != root_dir or resolved_target.name != sub:
        raise ValueError(f"Catalog folder {sub!r} resolves outside catalog root")
    return resolved_target


def _safe_catalog_child(root_dir: Path, expected_subdir: str, relpath: Any, expected_ext: str) -> tuple[Path, Path]:
    """Validate an index relpath strictly stays as `<expected_subdir>/<safe_filename>` with zero reparse points."""
    if not isinstance(relpath, str) or not relpath or "\\" in relpath or relpath.startswith("/"):
        raise ValueError(f"Invalid catalog relative path: {relpath!r}")
    parts = relpath.split("/")
    if len(parts) != 2 or parts[0] != expected_subdir:
        raise ValueError(f"Catalog path {relpath!r} must lie directly under {expected_subdir!r}")
    fname = safe_filename(parts[1], expected_ext)
    sub_dir = _check_safe_subdir(root_dir, expected_subdir, create=False)
    child = sub_dir / fname
    if is_reparse_point(child):
        raise ValueError(f"Catalog artifact cannot be a symlink or reparse point: {relpath}")
    resolved_child = child.resolve()
    if resolved_child.parent != sub_dir or resolved_child.name != fname:
        raise ValueError(f"Catalog artifact resolves outside {expected_subdir!r}: {relpath}")
    return resolved_child, sub_dir


def _casefold_collision(folder: Path, filename: str) -> Path | None:
    if not folder.is_dir():
        return None
    target_cf = filename.casefold()
    for entry in folder.iterdir():
        if entry.name.casefold() == target_cf:
            return entry
    return None


def _same_file_safe(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _rollback_snapshots(snapshots: list[tuple[Path, bytes | None]], original_exc: BaseException) -> None:
    rollback_errors: list[str] = []
    for path, prev in reversed(snapshots):
        try:
            if prev is None:
                path.unlink(missing_ok=True)
            else:
                atomic_replace(path, prev)
        except OSError as rb_exc:
            rollback_errors.append(f"{path.name}: {rb_exc}")
    if rollback_errors:
        raise RuntimeError(
            f"Operation failed ({original_exc}); rollback also failed: {'; '.join(rollback_errors)}"
        ) from original_exc


def _other_referenced_relpaths(index_data: dict[str, Any], *, exclude_id: str) -> set[str]:
    refs: set[str] = set()
    for cid, entry in index_data.get("components", {}).items():
        if cid == exclude_id:
            continue
        for rk in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
            val = entry.get(rk)
            if isinstance(val, str):
                refs.add(val.casefold())
    return refs


def _verify_bess_sidecar_pairing(cid: str, entry: dict[str, Any], native_name: str, parsed_bess: dict[str, Any]) -> None:
    if parsed_bess.get("component_id") != cid:
        raise ValueError(
            f"Catalog BESS sidecar component_id mismatch for {cid}: got {parsed_bess.get('component_id')!r}"
        )
    if parsed_bess.get("btr_file_name") != native_name:
        raise ValueError(
            f"Catalog BESS sidecar btr_file_name mismatch for {cid}: expected {native_name!r}, got {parsed_bess.get('btr_file_name')!r}"
        )
    for k in ("manufacturer", "model"):
        if parsed_bess.get(k) != entry.get(k):
            raise ValueError(f"Catalog BESS sidecar {k} mismatch for {cid}")
    specs = entry.get("specs") or {}
    for sk in ("coupling_type", "chemistry"):
        if sk in specs and parsed_bess.get(sk) != specs[sk]:
            raise ValueError(f"Catalog BESS sidecar {sk} mismatch for {cid}")
    for nk in (
        "rated_energy_kwh", "usable_energy_kwh", "rated_power_kw", "nominal_voltage_v", "ac_voltage_v",
        "max_charge_current_a", "max_discharge_current_a", "round_trip_efficiency_pct", "pcs_efficiency_pct",
        "dod_max_pct", "aux_power_kw", "cycle_life_80dod", "soh_eol", "lifetime_years_20c", "c_rate", "duration_hours",
    ):
        if nk in specs and specs[nk] is not None:
            side_val = parsed_bess.get(nk)
            if not isinstance(side_val, (int, float)) or isinstance(side_val, bool):
                raise ValueError(f"Catalog BESS sidecar missing or invalid numeric {nk} for {cid}")
            if abs(float(side_val) - float(specs[nk])) > 1e-4:
                raise ValueError(f"Catalog BESS sidecar {nk} mismatch for {cid}: {side_val} vs {specs[nk]}")


class CatalogStore:
    """Process-safe, handle-guarded, crash-recoverable independent PVsyst component library."""

    def __init__(self, root: Path | str | None = None, *, allowed_root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else default_catalog_dir()
        if allowed_root is not None:
            assert_no_reparse_ancestors(allowed_root, label="Approved catalog root")
            self.allowed_root: Path | None = Path(allowed_root).resolve()
            assert_no_reparse_ancestors(self.root, label="Catalog root")
            assert_within_allowed_root(self.root.resolve(), self.allowed_root)
        else:
            self.allowed_root = None

    def _index_path_in(self, root_dir: Path) -> Path:
        idx = root_dir / INDEX_FILENAME
        if is_reparse_point(idx):
            raise ValueError("catalog_index.json cannot be a symlink or reparse point")
        if idx.exists() and not idx.is_file():
            raise ValueError("catalog_index.json exists and is not a regular file")
        return idx

    def _load_index_unlocked(self, root_dir: Path) -> dict[str, Any]:
        idx = self._index_path_in(root_dir)
        if not idx.exists():
            return {"schema_version": INDEX_SCHEMA_VERSION, "components": {}}
        raw = read_regular_file_anchored(idx, root_dir, allowed_root=self.allowed_root)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            raise ValueError("Corrupted catalog_index.json")
        return data

    def load_index(self) -> dict[str, Any]:
        with catalog_read_lock(self.root, allowed_root=self.allowed_root) as root_dir:
            return self._load_index_unlocked(root_dir)

    def _save_index_unlocked(self, root_dir: Path, index_data: dict[str, Any]) -> Path:
        idx = self._index_path_in(root_dir)
        encoded = (json.dumps(index_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        atomic_replace(idx, encoded)
        return idx

    def preflight_save(
        self,
        *,
        component_id: str,
        component_type: str,
        native_filename: str,
        has_bess_spec: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Validate target catalog paths, folder types, and ownership/collision rules without mutating disk."""
        cid = validate_component_id(component_id)
        ctype = _normalize_ctype(component_type)
        subdir, ext = CATALOG_SUBDIRS[ctype]
        safe_native = safe_filename(native_filename, ext)
        safe_prov = safe_filename(f"{cid}.provenance.json", ".json")
        safe_bess = safe_filename(f"{cid}.bess.json", ".json") if has_bess_spec else None

        with catalog_read_lock(self.root, allowed_root=self.allowed_root) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            existing_id_match = next(
                (k for k in index_data["components"] if k.casefold() == cid.casefold()),
                None,
            )
            self._check_ownership_and_collisions(
                root_dir=root_dir,
                index_data=index_data,
                component_id=cid,
                existing_id_match=existing_id_match,
                subdir=subdir,
                safe_native=safe_native,
                safe_prov=safe_prov,
                safe_bess=safe_bess,
                overwrite=overwrite,
            )
            return {
                "component_id": cid,
                "native_relpath": f"{subdir}/{safe_native}",
                "provenance_relpath": f"{PROVENANCE_DIR}/{safe_prov}",
                "bess_spec_relpath": f"{BESS_SPEC_DIR}/{safe_bess}" if safe_bess else None,
            }

    def _check_ownership_and_collisions(
        self,
        *,
        root_dir: Path,
        index_data: dict[str, Any],
        component_id: str,
        existing_id_match: str | None,
        subdir: str,
        safe_native: str,
        safe_prov: str,
        safe_bess: str | None,
        overwrite: bool,
    ) -> None:
        self._index_path_in(root_dir)
        target_rels = {
            f"{subdir}/{safe_native}".casefold(): f"{subdir}/{safe_native}",
            f"{PROVENANCE_DIR}/{safe_prov}".casefold(): f"{PROVENANCE_DIR}/{safe_prov}",
        }
        if safe_bess is not None:
            target_rels[f"{BESS_SPEC_DIR}/{safe_bess}".casefold()] = f"{BESS_SPEC_DIR}/{safe_bess}"

        for other_id, other_entry in index_data["components"].items():
            if other_id == existing_id_match:
                continue
            for rel_key in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                other_rel = other_entry.get(rel_key)
                if isinstance(other_rel, str) and other_rel.casefold() in target_rels:
                    raise FileExistsError(
                        f"Catalog artifact {target_rels[other_rel.casefold()]!r} is owned by another component {other_id!r}"
                    )

        if not overwrite and existing_id_match is not None:
            raise FileExistsError(f"Component {component_id!r} already exists in catalog (pass overwrite=True)")

        owned_rels: set[str] = set()
        if existing_id_match is not None:
            existing_entry = index_data["components"][existing_id_match]
            for rel_key in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                val = existing_entry.get(rel_key)
                if isinstance(val, str):
                    owned_rels.add(val.casefold())

        checks: list[tuple[str, str]] = [(subdir, safe_native), (PROVENANCE_DIR, safe_prov)]
        if safe_bess is not None:
            checks.append((BESS_SPEC_DIR, safe_bess))

        for folder_name, fname in checks:
            folder = root_dir / folder_name
            if not folder.exists():
                continue
            if is_reparse_point(folder):
                raise ValueError(f"Catalog folder {folder_name!r} cannot be a symlink or reparse point")
            if not folder.is_dir():
                raise ValueError(f"Catalog folder {folder_name!r} exists and is not a directory")
            collision = _casefold_collision(folder, fname)
            if collision is not None:
                if is_reparse_point(collision):
                    raise ValueError(f"Target catalog file cannot be a symlink or reparse point: {collision.name}")
                if not collision.is_file():
                    raise ValueError(f"Target catalog path exists and is not a regular file: {folder_name}/{collision.name}")
                coll_rel = f"{folder_name}/{collision.name}".casefold()
                if not overwrite:
                    raise FileExistsError(f"Catalog file already exists: {folder_name}/{collision.name}")
                if coll_rel not in owned_rels:
                    raise FileExistsError(
                        f"Refusing to overwrite catalog file not owned by {component_id!r}: {folder_name}/{collision.name}"
                    )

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
        """Journal-backed atomic persistence of native file, optional BESS spec, provenance, and index."""
        cid = validate_component_id(component_id)
        ctype = _normalize_ctype(component_type)
        subdir, ext = CATALOG_SUBDIRS[ctype]
        safe_native = safe_filename(native_filename, ext)
        safe_prov = safe_filename(f"{cid}.provenance.json", ".json")
        safe_bess = safe_filename(f"{cid}.bess.json", ".json") if bess_spec is not None else None

        with catalog_write_lock(self.root, create=True, allowed_root=self.allowed_root) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            existing_id_match = next(
                (k for k in index_data["components"] if k.casefold() == cid.casefold()),
                None,
            )
            self._check_ownership_and_collisions(
                root_dir=root_dir,
                index_data=index_data,
                component_id=cid,
                existing_id_match=existing_id_match,
                subdir=subdir,
                safe_native=safe_native,
                safe_prov=safe_prov,
                safe_bess=safe_bess,
                overwrite=overwrite,
            )

            native_dir = _check_safe_subdir(root_dir, subdir, create=True)
            prov_dir = _check_safe_subdir(root_dir, PROVENANCE_DIR, create=True)
            bess_dir = _check_safe_subdir(root_dir, BESS_SPEC_DIR, create=True) if safe_bess else None
            verify_dir_handle_contained(native_dir, expected_dir=native_dir, allowed_root=self.allowed_root)
            verify_dir_handle_contained(prov_dir, expected_dir=prov_dir, allowed_root=self.allowed_root)
            if bess_dir is not None:
                verify_dir_handle_contained(bess_dir, expected_dir=bess_dir, allowed_root=self.allowed_root)

            native_path = native_dir / safe_native
            prov_path = prov_dir / safe_prov
            bess_path = (bess_dir / safe_bess) if (bess_dir and safe_bess) else None

            for p in (native_path, prov_path, bess_path):
                if p is not None and is_reparse_point(p):
                    raise ValueError(f"Target catalog file cannot be a symlink or reparse point: {p.name}")

            prov_bytes = (json.dumps(provenance_record, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            bess_bytes = (
                (json.dumps(bess_spec, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                if (bess_path is not None and bess_spec is not None)
                else None
            )

            entry_copy = dict(index_entry)
            entry_copy["sha256"] = hashlib.sha256(native_bytes).hexdigest()
            entry_copy["provenance_sha256"] = hashlib.sha256(prov_bytes).hexdigest()
            entry_copy["native_relpath"] = f"{subdir}/{safe_native}"
            entry_copy["provenance_relpath"] = f"{PROVENANCE_DIR}/{safe_prov}"
            if bess_bytes is not None and safe_bess is not None:
                entry_copy["bess_spec_relpath"] = f"{BESS_SPEC_DIR}/{safe_bess}"
                entry_copy["bess_spec_sha256"] = hashlib.sha256(bess_bytes).hexdigest()
            else:
                entry_copy.pop("bess_spec_relpath", None)
                entry_copy.pop("bess_spec_sha256", None)

            new_index_data = {**index_data, "components": dict(index_data["components"])}
            if existing_id_match and existing_id_match != cid:
                del new_index_data["components"][existing_id_match]
            new_index_data["components"][cid] = entry_copy

            # Compute superseded old artifacts: exclude OTHER entries (casefolded) and this entry's EXACT new paths
            # (so case-only renames on case-sensitive filesystems are cleaned up while shared files remain protected).
            other_referenced = _other_referenced_relpaths(new_index_data, exclude_id=cid)
            new_exact = {
                entry_copy[rk]
                for rk in ("native_relpath", "provenance_relpath", "bess_spec_relpath")
                if isinstance(entry_copy.get(rk), str)
            }
            superseded: list[tuple[str, Path, Path | None]] = []
            if existing_id_match is not None:
                old_entry = index_data["components"][existing_id_match]
                old_ctype = old_entry.get("component_type", ctype)
                old_sub, old_ext = CATALOG_SUBDIRS.get(old_ctype, (subdir, ext))
                for rel_key, exp_sub, exp_ext, new_p in (
                    ("native_relpath", old_sub, old_ext, native_path),
                    ("provenance_relpath", PROVENANCE_DIR, ".json", prov_path),
                    ("bess_spec_relpath", BESS_SPEC_DIR, ".json", bess_path),
                ):
                    old_rel = old_entry.get(rel_key)
                    if isinstance(old_rel, str) and old_rel not in new_exact and old_rel.casefold() not in other_referenced:
                        try:
                            old_p, _ = _safe_catalog_child(root_dir, exp_sub, old_rel, exp_ext)
                        except ValueError:
                            continue
                        if old_p != new_p:
                            superseded.append((old_rel, old_p, new_p))

            target_rels = [f"{subdir}/{safe_native}", f"{PROVENANCE_DIR}/{safe_prov}"]
            if safe_bess is not None:
                target_rels.append(f"{BESS_SPEC_DIR}/{safe_bess}")
            target_rels.append(INDEX_FILENAME)

            snapshots: list[tuple[Path, bytes | None]] = []
            for p in (native_path, prov_path, bess_path):
                if p is not None:
                    snapshots.append((p, read_regular_file_anchored(p, p.parent, allowed_root=self.allowed_root) if p.exists() else None))
            idx_path = self._index_path_in(root_dir)
            snapshots.append((idx_path, read_regular_file_anchored(idx_path, root_dir, allowed_root=self.allowed_root) if idx_path.exists() else None))

            # Durable write-ahead journal on disk before mutating any live file.
            backups = stage_journal_backups(root_dir, target_rels, allowed_root=self.allowed_root)
            superseded_rels = [rel for rel, _, _ in superseded]
            write_journal(root_dir, phase="writing", backups=backups, superseded=superseded_rels)

            try:
                atomic_replace(native_path, native_bytes)
                atomic_replace(prov_path, prov_bytes)
                if bess_path is not None and bess_bytes is not None:
                    atomic_replace(bess_path, bess_bytes)
                self._save_index_unlocked(root_dir, new_index_data)
            except BaseException as exc:
                _rollback_snapshots(snapshots, exc)
                clear_journal(root_dir)
                raise

            out = {
                "native_file": str(native_path),
                "provenance_file": str(prov_path),
                "index_file": str(idx_path),
            }
            if bess_path is not None:
                out["bess_spec_file"] = str(bess_path)

            # Index commit succeeded: wrap post-commit cleanup so callers distinguish committed vs uncommitted.
            try:
                write_journal(root_dir, phase="committed", backups={}, superseded=superseded_rels)
                cleanup_errors: list[str] = []
                for rel, old_p, new_p in superseded:
                    if old_p.exists() and (new_p is None or not _same_file_safe(old_p, new_p)):
                        try:
                            old_p.unlink()
                        except OSError as exc:
                            cleanup_errors.append(f"{rel}: {exc}")
                if cleanup_errors:
                    raise OSError("; ".join(cleanup_errors))
                clear_journal(root_dir)
            except OSError as exc:
                raise CatalogPostCommitError(
                    f"Committed {cid!r}, but post-commit cleanup failed: {exc}",
                    artifacts=out,
                ) from exc

            return out

    def get(self, component_id: str) -> dict[str, Any]:
        with catalog_read_lock(self.root, allowed_root=self.allowed_root) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            entry = index_data["components"].get(component_id)
            if entry is None:
                raise FileNotFoundError(f"Component {component_id!r} not found in catalog")
            ctype = _normalize_ctype(entry.get("component_type", ""))
            subdir, ext = CATALOG_SUBDIRS[ctype]
            _safe_catalog_child(root_dir, subdir, entry.get("native_relpath"), ext)

            prov_path, prov_dir = _safe_catalog_child(root_dir, PROVENANCE_DIR, entry.get("provenance_relpath"), ".json")
            prov = None
            if prov_path.exists():
                prov_raw = read_regular_file_anchored(prov_path, prov_dir, allowed_root=self.allowed_root)
                expected_psha = entry.get("provenance_sha256")
                if isinstance(expected_psha, str) and hashlib.sha256(prov_raw).hexdigest() != expected_psha:
                    raise ValueError(f"Catalog integrity check failed for {component_id}: provenance SHA-256 mismatch")
                prov = json.loads(prov_raw.decode("utf-8"))

            bess = None
            if entry.get("bess_spec_relpath") is not None:
                bp, b_dir = _safe_catalog_child(root_dir, BESS_SPEC_DIR, entry["bess_spec_relpath"], ".json")
                if bp.exists():
                    b_raw = read_regular_file_anchored(bp, b_dir, allowed_root=self.allowed_root)
                    expected_bsha = entry.get("bess_spec_sha256")
                    if isinstance(expected_bsha, str) and hashlib.sha256(b_raw).hexdigest() != expected_bsha:
                        raise ValueError(f"Catalog integrity check failed for {component_id}: BESS spec SHA-256 mismatch")
                    bess = json.loads(b_raw.decode("utf-8"))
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
        bifacial: bool | None = None,
        min_system_voltage_v: float | None = None,
        min_mppt: int | None = None,
        verified_only: bool = False,
    ) -> list[dict[str, Any]]:
        ctype_filter = _normalize_ctype(component_type) if component_type else None
        q = query.casefold().strip() if query else None
        mfr = manufacturer.casefold().strip() if manufacturer else None

        results: list[dict[str, Any]] = []
        with catalog_read_lock(self.root, allowed_root=self.allowed_root) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            for cid, entry in sorted(index_data["components"].items()):
                entry_type = entry.get("component_type")
                if ctype_filter and entry_type != ctype_filter:
                    continue
                if mfr and mfr not in str(entry.get("manufacturer", "")).casefold():
                    continue
                if q:
                    hay = f"{cid} {entry.get('manufacturer', '')} {entry.get('model', '')} {entry.get('native_filename', '')}".casefold()
                    if q not in hay:
                        continue
                if verified_only and not (entry.get("native_verified") is True and entry.get("native_cli_loaded") is True):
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
                if bifacial is not None:
                    if entry_type != "PAN":
                        continue
                    is_bi = specs.get("bifacial")
                    if is_bi is None:
                        bf = specs.get("bifaciality_factor")
                        is_bi = bool(bf is not None and float(bf) > 0)
                    if bool(is_bi) is not bifacial:
                        continue
                if min_system_voltage_v is not None:
                    if entry_type == "PAN":
                        v_cands = [float(v) for v in (specs.get("vmax_iec_v"), specs.get("vmax_ul_v")) if v is not None]
                        if specs.get("vmax_ul_v") is None and (not v_cands or max(v_cands) < min_system_voltage_v):
                            try:
                                pan_p, pan_d = _safe_catalog_child(root_dir, "PVmodules", entry.get("native_relpath"), ".PAN")
                                if pan_p.exists():
                                    m_ul = _PAN_VMAX_UL_RE.search(
                                        read_regular_file_anchored(pan_p, pan_d, allowed_root=self.allowed_root).decode("utf-8", errors="ignore")
                                    )
                                    if m_ul:
                                        v_cands.append(float(m_ul.group(1)))
                            except (ValueError, OSError):
                                pass
                        vmax = max(v_cands) if v_cands else None
                    elif entry_type == "OND":
                        vmax = specs.get("vabs_max_v")
                    else:
                        vmax = specs.get("nominal_voltage_v")
                    if vmax is None or float(vmax) < min_system_voltage_v:
                        continue
                if min_mppt is not None:
                    mppt = specs.get("nb_mppt")
                    if mppt is None or int(mppt) < min_mppt:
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
        """Copy catalog .PAN/.OND/.BTR files (and verified BESS specs) into a PVsyst workspace."""
        ws = Path(workspace)
        assert_no_reparse_ancestors(ws, label="Workspace")
        if not ws.is_dir():
            raise ValueError(f"Workspace must be an existing non-symlink directory: {workspace}")
        ws_resolved = ws.resolve()
        compos = ws_resolved / "ComposPV"
        if is_reparse_point(compos):
            raise ValueError("Workspace ComposPV directory cannot be a symlink or reparse point")
        compos.mkdir(parents=True, exist_ok=True)

        with catalog_read_lock(self.root, allowed_root=self.allowed_root) as root_dir, workspace_sync_lock(ws_resolved):
            index_data = self._load_index_unlocked(root_dir)
            all_items = index_data["components"]
            if component_ids is not None:
                missing = [cid for cid in component_ids if cid not in all_items]
                if missing:
                    raise FileNotFoundError(f"Unknown catalog component_id(s): {', '.join(missing)}")
                selected = [(cid, all_items[cid]) for cid in component_ids]
            else:
                selected = sorted(all_items.items())

            copied: list[dict[str, str]] = []
            skipped_existing: list[dict[str, str]] = []

            for cid, entry in selected:
                ctype = _normalize_ctype(entry.get("component_type", ""))
                subdir, ext = CATALOG_SUBDIRS[ctype]
                src, src_dir = _safe_catalog_child(root_dir, subdir, entry.get("native_relpath"), ext)
                if not src.exists():
                    raise FileNotFoundError(f"Catalog native file missing for {cid}: {entry.get('native_relpath')}")
                native_bytes = read_regular_file_anchored(src, src_dir, allowed_root=self.allowed_root)
                expected_sha = entry.get("sha256")
                if not isinstance(expected_sha, str) or hashlib.sha256(native_bytes).hexdigest() != expected_sha:
                    raise ValueError(f"Catalog integrity check failed for {cid}: native file SHA-256 mismatch")

                bess_bytes: bytes | None = None
                b_fname: str | None = None
                if include_bess_specs and ctype == "BESS":
                    b_rel = entry.get("bess_spec_relpath")
                    if not b_rel:
                        raise FileNotFoundError(f"Catalog BESS spec path missing in index for {cid}")
                    b_src, b_src_dir = _safe_catalog_child(root_dir, BESS_SPEC_DIR, b_rel, ".json")
                    if not b_src.exists():
                        raise FileNotFoundError(f"Catalog BESS spec file missing for {cid}: {b_rel}")
                    bess_bytes = read_regular_file_anchored(b_src, b_src_dir, allowed_root=self.allowed_root)
                    expected_bsha = entry.get("bess_spec_sha256")
                    if isinstance(expected_bsha, str) and hashlib.sha256(bess_bytes).hexdigest() != expected_bsha:
                        raise ValueError(f"Catalog integrity check failed for {cid}: BESS spec SHA-256 mismatch")
                    parsed_bess = json.loads(bess_bytes.decode("utf-8"))
                    if not isinstance(parsed_bess, dict):
                        raise ValueError(f"Corrupted BESS spec JSON for {cid}")
                    _verify_bess_sidecar_pairing(cid, entry, src.name, parsed_bess)
                    b_fname = safe_filename(b_src.name, ".json")

                dest_dir = compos / subdir
                if is_reparse_point(dest_dir):
                    raise ValueError(f"Workspace ComposPV/{subdir} cannot be a symlink or reparse point")
                if dest_dir.exists() and not dest_dir.is_dir():
                    raise ValueError(f"Workspace ComposPV/{subdir} exists and is not a directory")
                fname = safe_filename(src.name, ext)
                dest = dest_dir / fname
                if is_reparse_point(dest):
                    raise ValueError(f"Workspace destination cannot be a symlink or reparse point: {dest}")
                native_collision = _casefold_collision(dest_dir, fname)
                if native_collision is not None and is_reparse_point(native_collision):
                    raise ValueError(f"Workspace destination cannot be a symlink or reparse point: {native_collision}")

                b_dir: Path | None = None
                b_dest: Path | None = None
                bess_collision: Path | None = None
                if bess_bytes is not None and b_fname is not None:
                    ud = ws_resolved / "UserData"
                    if is_reparse_point(ud):
                        raise ValueError("Workspace UserData cannot be a symlink or reparse point")
                    if ud.exists() and not ud.is_dir():
                        raise ValueError("Workspace UserData exists and is not a directory")
                    b_dir = ud / "BessCatalog"
                    if is_reparse_point(b_dir):
                        raise ValueError("Workspace UserData/BessCatalog cannot be a symlink or reparse point")
                    if b_dir.exists() and not b_dir.is_dir():
                        raise ValueError("Workspace UserData/BessCatalog exists and is not a directory")
                    b_dest = b_dir / b_fname
                    if is_reparse_point(b_dest):
                        raise ValueError(f"Workspace BESS spec destination cannot be a symlink or reparse point: {b_dest}")
                    bess_collision = _casefold_collision(b_dir, b_fname)
                    if bess_collision is not None and is_reparse_point(bess_collision):
                        raise ValueError(f"Workspace BESS spec destination cannot be a symlink or reparse point: {bess_collision}")

                if not overwrite and (native_collision is not None or bess_collision is not None):
                    skip_rec: dict[str, str] = {"component_id": cid}
                    if native_collision is not None:
                        skip_rec["destination"] = str(native_collision)
                    if bess_collision is not None:
                        skip_rec["bess_spec_destination"] = str(bess_collision)
                    skipped_existing.append(skip_rec)
                    continue

                if not overwrite:
                    # Prepare target directories OUTSIDE the FileExistsError collision catch so bad dirs fail loudly.
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    if b_dir is not None:
                        b_dir.mkdir(parents=True, exist_ok=True)
                    created_native = False
                    try:
                        publish_new(dest, native_bytes)
                        created_native = True
                        record = {"component_id": cid, "component_type": ctype, "destination": str(dest)}
                        if b_dest is not None and bess_bytes is not None:
                            publish_new(b_dest, bess_bytes)
                            record["bess_spec_destination"] = str(b_dest)
                    except FileExistsError:
                        if created_native:
                            dest.unlink(missing_ok=True)
                        skipped_existing.append({"component_id": cid, "destination": str(dest)})
                        continue
                    except BaseException as exc:
                        if created_native:
                            _rollback_snapshots([(dest, None)], exc)
                        raise
                    copied.append(record)
                    continue

                snapshots: list[tuple[Path, bytes | None]] = [
                    (dest, read_regular_file_anchored(dest, dest_dir) if dest.exists() else None)
                ]
                if b_dest is not None and b_dir is not None:
                    snapshots.append((b_dest, read_regular_file_anchored(b_dest, b_dir) if b_dest.exists() else None))

                try:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    atomic_replace(dest, native_bytes)
                    record = {"component_id": cid, "component_type": ctype, "destination": str(dest)}
                    if b_dir is not None and b_dest is not None and bess_bytes is not None:
                        b_dir.mkdir(parents=True, exist_ok=True)
                        atomic_replace(b_dest, bess_bytes)
                        record["bess_spec_destination"] = str(b_dest)
                except BaseException as exc:
                    _rollback_snapshots(snapshots, exc)
                    raise

                for coll, new_target in ((native_collision, dest), (bess_collision, b_dest)):
                    if coll is not None and new_target is not None and coll.exists() and not _same_file_safe(coll, new_target):
                        coll.unlink()

                copied.append(record)

            return {
                "status": "synced",
                "workspace": str(ws_resolved),
                "copied_count": len(copied),
                "skipped_existing_count": len(skipped_existing),
                "copied": copied,
                "skipped_existing": skipped_existing,
            }

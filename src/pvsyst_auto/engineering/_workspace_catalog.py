"""Workspace ComponentStore loaders for PAN/OND selection (with unit-aware & verified sidecars)."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.sizing import _inspect_ond_mppt_limits
from pvsyst_auto.project.paths import is_reparse_point, workspace_file


def _finite_float(val: Any, label: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite, got {val!r}")
    if minimum is not None and out < minimum:
        raise ValueError(f"{label} must be >= {minimum}, got {out}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{label} must be <= {maximum}, got {out}")
    return out


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def resolve_comp_store(store: Any) -> ComponentStore:
    comp = store.components if hasattr(store, "components") else store
    if not isinstance(comp, ComponentStore):
        raise ValueError("Expected a ComponentStore or VariantStore instance")
    return comp


def _sidecar_verifies_bytes(sidecar: dict[str, Any], raw_bytes: bytes) -> tuple[bool, bool]:
    """Return (has_valid_provenance, is_verified_without_elec_defaults). Never fails open without digest."""
    if not sidecar:
        return False, False
    recorded_sha = sidecar.get("sha256")
    if not recorded_sha and isinstance(sidecar.get("artifacts"), dict):
        comp_art = sidecar["artifacts"].get("component")
        if isinstance(comp_art, dict):
            recorded_sha = comp_art.get("sha256")
    if not isinstance(recorded_sha, str) or not recorded_sha.strip():
        return False, False
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha.lower() != recorded_sha.strip().lower():
        return False, False
    defaulted = sidecar.get("defaulted_fields")
    has_elec_defaults = False
    if isinstance(defaulted, dict):
        has_elec_defaults = any(
            isinstance(v, dict) and v.get("impact") == "electrical"
            for v in defaulted.values()
        )
    elif isinstance(defaulted, list) and defaulted:
        has_elec_defaults = True
    if sidecar.get("synthesized") is True or sidecar.get("template"):
        return True, False
    evidence = sidecar.get("source_evidence")
    if evidence is not None and (not isinstance(evidence, dict) or evidence.get("engineering_grade_eligible") is not True
                                 or evidence.get("classification") in ("exact_model_reconstruction", "series_proxy", "unverified")):
        return True, False
    return True, not has_elec_defaults


from pvsyst_auto.components.source_evidence import read_sources_sidecar


def _parse_pan_mu_voc_mv(raw_val: float | None) -> float | None:
    """Convert PAN muVocSpec to mV/degC (unit-aware: abs<=1.0 is V/degC per PVsyst convention)."""
    if raw_val is None or raw_val >= 0.0:
        return None
    return raw_val * 1000.0 if abs(raw_val) <= 1.0 else raw_val


def _parse_pan_mu_isc_ma(raw_val: float | None) -> float | None:
    """Convert PAN MuISC to mA/degC (unit-aware: abs<=0.5 is A/degC)."""
    if raw_val is None:
        return None
    return raw_val * 1000.0 if abs(raw_val) <= 0.5 else raw_val


def load_workspace_pan_record(comp_store: ComponentStore, pan_ref: str) -> dict[str, Any]:
    raw_ref = str(pan_ref or "").strip()
    if not raw_ref:
        raise ValueError("pan_name / pan_component_id must be a non-empty .PAN filename")
    fname = raw_ref if raw_ref.upper().endswith(".PAN") else f"{raw_ref}.PAN"
    target = comp_store._path("PAN", fname, "workspace")
    library = "workspace"
    if not target.is_file():
        builtin = comp_store._path("PAN", fname, "builtin")
        if builtin.is_file():
            target, library = builtin, "builtin"
        else:
            raise FileNotFoundError(f"PAN component not found in workspace: {fname}")
    raw_bytes = comp_store._read(target)
    _fmt, text = comp_store._text("PAN", raw_bytes)
    if not text:
        raise ValueError(f"PAN component is not readable text: {fname}")
    rf = comp_store._fields(text)
    f = lambda key: (rf.get(key) or [None])[0]
    bf = _opt_float(f("BifacialityFactor"))
    flags_raw = str(f("Flags") or "")
    bi_flag = False
    if flags_raw.startswith("$"):
        try:
            bi_flag = bool(int(flags_raw[1:], 16) & 0x00800000)
        except ValueError:
            bi_flag = False
    sidecar = read_sources_sidecar(comp_store, target.name) if library == "workspace" else {}
    has_prov, clean_ver = _sidecar_verifies_bytes(sidecar, raw_bytes)
    trust_tier = (
        "datasheet_verified" if clean_ver
        else ("preliminary_with_assumptions" if has_prov
              else ("workspace_local" if library == "workspace" else "builtin_unverified"))
    )
    specs = {
        "pnom_w": _opt_float(f("PNom")),
        "voc_v": _opt_float(f("Voc")),
        "isc_a": _opt_float(f("ISC") or f("Isc")),
        "vmp_v": _opt_float(f("Vmp")),
        "imp_a": _opt_float(f("Imp")),
        "vmax_iec_v": _opt_float(f("VMaxIEC")),
        "vmax_ul_v": _opt_float(f("VMaxUL")),
        "bifacial": bool(bi_flag or (bf is not None and bf > 0)),
        "bifaciality_factor": bf,
        "mu_voc_mv_per_c": _parse_pan_mu_voc_mv(_opt_float(f("muVocSpec"))),
        "mu_isc_ma_per_c": _parse_pan_mu_isc_ma(_opt_float(f("MuISC") or f("muISC"))),
        "mu_pmp_pct_per_c": _opt_float(f("muPmpReq")),
    }
    return {
        "entry": {
            "component_type": "PAN",
            "component_id": target.name,
            "manufacturer": str(f("Manufacturer") or "Workspace"),
            "model": str(f("Model") or target.stem),
            "native_filename": target.name,
            "trust_tier": trust_tier,
            "specs": specs,
        },
        "provenance": sidecar if has_prov else {},
    }


def _parse_ond_phases(rf: dict[str, list[str]], extra: dict[str, Any], vout_ac: float | None) -> int:
    f = lambda key: (rf.get(key) or [None])[0]
    mono_tri = str(f("MonoTri") or "").strip().casefold()
    if mono_tri in ("tri", "three", "3", "3-phase"):
        return 3
    if mono_tri in ("mono", "single", "1", "1-phase"):
        return 1
    nb_ph = _opt_float(f("NbPhases"))
    if nb_ph in (1.0, 3.0):
        return int(nb_ph)
    if extra.get("phases") is not None:
        return int(extra["phases"])
    return 3 if (vout_ac or 400.0) >= 350.0 else 1


def parse_ond_entry(comp_store: ComponentStore, name: str, library: str = "workspace") -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        path = comp_store._path("OND", name, library)
        raw_bytes = comp_store._read(path)
        _fmt, text = comp_store._text("OND", raw_bytes)
        if not text:
            return None
        rf = comp_store._fields(text)
    except (ValueError, OSError):
        return None
    f = lambda key: (rf.get(key) or [None])[0]
    nb_mppt = int(_opt_float(f("NbMPPT")) or 1)
    nb_inputs = int(_opt_float(f("NbInputs")) or nb_mppt)
    idc_max = _opt_float(f("IDCMax"))
    vout_ac = _opt_float(f("VOutConv"))
    asym_issues, native_uniform_isc = _inspect_ond_mppt_limits(text)
    sidecar = read_sources_sidecar(comp_store, path.name) if library == "workspace" else {}
    has_prov, clean_ver = _sidecar_verifies_bytes(sidecar, raw_bytes)
    extra: dict[str, Any] = {}
    extra_path = path.with_suffix(".ond.json")
    if library == "workspace" and extra_path.is_file() and not is_reparse_point(extra_path):
        try:
            loaded = json.loads(extra_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                extra = loaded
        except (OSError, json.JSONDecodeError):
            extra = {}
    # Never allow an unverified sidecar alone to claim datasheet_verified without valid .sources.json
    if extra.get("trust_tier") == "preliminary_with_assumptions":
        trust_tier = "preliminary_with_assumptions"
    elif clean_ver:
        trust_tier = "datasheet_verified"
    elif has_prov:
        trust_tier = "preliminary_with_assumptions"
    elif library == "workspace":
        trust_tier = "workspace_local"
    else:
        trust_tier = "unverified_workspace_fallback"
    mfr = str(f("Manufacturer") or "Workspace")
    is_generic = (
        library == "builtin"
        or (not clean_ver and (mfr.strip().casefold() == "generic" or path.name.casefold().startswith("generic")))
    )
    phases_int = _parse_ond_phases(rf, extra, vout_ac)
    native_idc = (idc_max / nb_mppt) if idc_max and nb_mppt > 0 else None
    sidecar_idc = _opt_float(extra.get("idc_max_per_mppt_a"))
    idc_per_mppt = min(native_idc, sidecar_idc) if (native_idc is not None and sidecar_idc is not None) else (native_idc if native_idc is not None else sidecar_idc)
    sidecar_isc = _opt_float(extra.get("isc_max_per_mppt_a"))
    isc_per_mppt = min(native_uniform_isc, sidecar_isc) if (native_uniform_isc is not None and sidecar_isc is not None) else (native_uniform_isc if native_uniform_isc is not None else sidecar_isc)
    ond_entry = {
        "component_id": path.name if library == "workspace" else f"builtin:{path.name}",
        "manufacturer": mfr,
        "model": str(f("Model") or path.stem),
        "native_filename": path.name,
        "trust_tier": trust_tier,
        "native_verified": bool(clean_ver and (extra.get("native_verified", True) is not False)),
        "is_workspace_generic": is_generic,
        "asymmetric_mppt_issues": asym_issues,
        "assumption_fields": list(extra.get("assumption_fields") or ()),
        "specs": {
            "pnom_ac_kw": _opt_float(f("PNomConv")),
            "pmax_ac_kw": _opt_float(f("PMaxOUT")),
            "vout_ac_v": vout_ac,
            "phases": phases_int,
            "vmpp_min_v": _opt_float(f("VMppMin")),
            "vmpp_max_v": _opt_float(f("VMPPMax")),
            "vabs_max_v": _opt_float(f("VAbsMax")),
            "nb_mppt": nb_mppt, "nb_inputs": nb_inputs, "idc_max_a": idc_max,
            "idc_max_per_mppt_a": idc_per_mppt,
            "isc_max_per_mppt_a": isc_per_mppt,
            "effic_max_pct": _opt_float(f("EfficMax")),
            "effic_euro_pct": _opt_float(f("EfficEuro")),
            "vnom_dc_v": _opt_float(extra.get("vnom_dc_v") or f("VNomEff")),
        },
    }
    return ond_entry, (sidecar.get("normalized_values") or {})


def list_ond_candidates(
    comp_store: ComponentStore, *, library: str = "workspace", manufacturer: str | None = None,
    verified_only: bool = False, unverified_only: bool = False, include_generic: bool = False,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    out: list[tuple[dict[str, Any], dict[str, Any]]] = []
    mfg_filter = manufacturer.strip().casefold() if manufacturer else None
    offset, page_size = 0, 200
    while True:
        try:
            listed = comp_store.list("OND", library=library, offset=offset, limit=page_size)
        except (ValueError, OSError):
            break
        items = listed.get("items") or ()
        for item in items:
            name = item.get("name") or item.get("file_name")
            if not name:
                continue
            parsed = parse_ond_entry(comp_store, name, library=library)
            if parsed is None:
                continue
            entry, norm = parsed
            if not include_generic and entry.get("is_workspace_generic"):
                continue
            if mfg_filter and mfg_filter not in str(entry.get("manufacturer", "")).casefold():
                continue
            is_ver = entry["trust_tier"] == "datasheet_verified" and bool(entry.get("native_verified"))
            if verified_only and not is_ver:
                continue
            if unverified_only and is_ver:
                continue
            out.append((entry, norm))
        total = int(listed.get("total") or 0)
        offset += len(items)
        if not items or offset >= total:
            break
    return out

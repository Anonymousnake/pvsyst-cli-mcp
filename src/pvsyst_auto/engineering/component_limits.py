"""Shared electrical ratings and crystalline silicon temperature assumptions."""
from __future__ import annotations
import math
from pathlib import Path
from pvsyst_auto.pvobject import objects
from pvsyst_auto.validation import finite_number as _finite

DEFAULT_BETA_VOC_PCT_PER_C, DEFAULT_BETA_VMP_PCT_PER_C, DEFAULT_ALPHA_ISC_PCT_PER_C = -0.30, -0.35, 0.05
_ASYMMETRIC_MPPT_PAIRS = (
    ("IscMaxMain", "IscMaxSec", "A"), ("IMaxMain", "IMaxSec", "A"), ("IMaxDCMain", "IMaxDCSec", "A"),
    ("IDCMaxMain", "IDCMaxSec", "A"), ("PNomMain", "PNomSec", "kW"), ("PMaxMain", "PMaxSec", "kW"),
    ("NbInputsMain", "NbInputsSec", "inputs"), ("NbMPPTMain", "NbMPPTSec", "MPPTs"),
)


def _inspect_ond_mppt_limits(ond_text: str) -> tuple[list[str], float | None]:
    fields: dict[str, list[float]] = {}
    for block in objects(ond_text):
        if block.path not in ("", "Converter"):
            continue
        for key, entries in block.fields.items():
            for _, raw in entries:
                try:
                    if math.isfinite(val := float(raw)):
                        fields.setdefault(key, []).append(val)
                except ValueError:
                    pass
    issues: list[str] = []
    for main_key, sec_key, unit in _ASYMMETRIC_MPPT_PAIRS:
        main_vals, sec_vals = [v for v in fields.get(main_key, ()) if v > 0], [v for v in fields.get(sec_key, ()) if v > 0]
        if main_vals and sec_vals and not math.isclose(main_vals[0], sec_vals[0], rel_tol=1e-9, abs_tol=1e-9):
            issues.append(f"OND declares asymmetric MPPT limits ({main_key}={main_vals[0]:g} {unit} != {sec_key}={sec_vals[0]:g} {unit}); uniform per-MPPT sizing cannot guarantee every input stays within rating")
        elif sec_vals and not main_vals:
            issues.append(f"OND declares secondary MPPT limit {sec_key}={sec_vals[0]:g} {unit} without a matching {main_key}; uniform per-MPPT sizing cannot assume equal inputs")
    isc_main, isc_sec = [v for v in fields.get("IscMaxMain", ()) if v > 0], [v for v in fields.get("IscMaxSec", ()) if v > 0]
    uniform_isc = isc_main[0] if (isc_main and ((isc_sec and math.isclose(isc_main[0], isc_sec[0], rel_tol=1e-9, abs_tol=1e-9)) or not isc_sec)) else None
    return issues, uniform_isc


def _resolve_loose_component(components, kind: str, filename: str) -> tuple[Path, str, str]:
    for library in ("workspace", "builtin"):
        if not (library == "builtin" and components.builtin is None) and (path := components._path(kind, filename, library)).is_file():
            raw = components._read(path)
            components._require_valid(components._inspect(kind, raw), complete=True)
            return path, library, raw.decode("utf-8-sig")
    raise FileNotFoundError(f"No readable loose {kind} file {filename!r} found in workspace or builtin library; sizing estimation requires readable text PAN and OND files")


def _infer_beta_voc_pct(pan_fields: dict, voc: float, caller_pct: float | None, assumptions: list[str]) -> float:
    if caller_pct is not None:
        val = _finite(caller_pct, "beta_voc_pct_per_c", minimum=-1.0, maximum=-0.05)
        assumptions.append(f"beta_voc={val:.3f} %/degC (caller-supplied)")
        return val
    raw_list = pan_fields.get("muVocSpec") or []
    if len(raw_list) == 1:
        try:
            raw_val = float(raw_list[0])
            if math.isfinite(raw_val) and raw_val < 0:
                v_per_c = raw_val / 1000.0 if abs(raw_val) > 1.0 else raw_val
                pct = (v_per_c / voc) * 100.0
                if -0.60 <= pct <= -0.15:
                    assumptions.append(f"beta_voc={pct:.3f} %/degC derived from PAN muVocSpec={raw_val} ({'mV/degC' if abs(raw_val) > 1.0 else 'V/degC'}) / Voc={voc:.2f} V")
                    return pct
        except ValueError:
            pass
    assumptions.append(f"beta_voc={DEFAULT_BETA_VOC_PCT_PER_C:.3f} %/degC (standard c-Si default; PAN muVocSpec absent or out of range)")
    return DEFAULT_BETA_VOC_PCT_PER_C

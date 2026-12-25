"""Disclose the loss assumptions of a synthesized design, not a measured site derate."""
from __future__ import annotations

from collections.abc import Collection
from copy import deepcopy
from math import isfinite
from typing import Any


# The synthesis defaults store 3% in PQualityMod{P,U,I} but leave the
# module-tolerance flag enabled. This is not an explicit 3% yield penalty.
_DEFAULTS: dict[str, tuple[str, Any, str, tuple[str, ...]]] = {
    "thermal_u_factor": ("W/m2K", 29.0, "native_default", ("UFactor", "u_factor")),
    "dc_cabling": ("%_stc", 1.5, "native_default", ("dc_wiring_loss_pct", "dc_wiring", "RSCablagePC")),
    "mismatch": ("%", 2.0, "native_default", ("PMismMPP", "pmism_mpp", "mismatch_pct")),
    "module_quality": ("%", 3.0, "native_default", ("ModuleQualityLoss", "module_quality_loss", "module_quality_pct")),
    "lid": ("%", 0.0, "zero_unmodeled", ("LIDLoss", "lid_loss", "lid_pct")),
    "soiling": ("%", 0.0, "zero_unmodeled", ("soiling_pct", "monthly_soiling_pct")),
    "ac_cabling": ("mode", "none", "zero_unmodeled", ("ac_wiring",)),
    "transformer": ("mode", "none", "zero_unmodeled", ("transformers",)),
    "unavailability": ("mode", "none", "zero_unmodeled", ("system_unavailability",)),
    "horizon": ("mode", "none", "zero_unmodeled", ("horizon_profile",)),
    "snow": ("%", 0.0, "zero_unmodeled", ("snow_pct", "snow_loss_pct")),
}
_ADVISORY_KEYS = ("soiling", "ac_cabling", "lid", "unavailability")


def _pr_percent(metrics: dict[str, Any] | None) -> float | None:
    for key in ("pr_percent", "pr"):
        value = (metrics or {}).get(key)
        if type(value) in (float, int) and isfinite(value) and value > 0:
            return value * 100 if key == "pr" and value <= 1.5 else value
    return None


def build_loss_provenance(spec: dict[str, Any], purpose: str = "new_design", flow: str = "ground",
                          metrics: dict[str, Any] | None = None,
                          source_fields: Collection[str] | None = None) -> dict[str, Any]:
    """Classify submitted inputs before defaults, retaining explicit zeros and source evidence.

    Values describe the requested loss assumptions, not verified native readback.
    """
    containers = [s for s in (spec.get("losses"), spec.get("loss_model"), spec) if isinstance(s, dict)]
    subarrays = [s for s in (spec.get("subarrays") or ()) if isinstance(s, dict)]
    subarray_loss_names = {"dc_cabling", "mismatch", "module_quality", "lid"}
    sources = {s.removeprefix("losses.").removeprefix("loss_model.") for s in source_fields or ()}
    items: dict[str, dict[str, Any]] = {}
    for name, (unit, default, status, aliases) in _DEFAULTS.items():
        keys = (name, *aliases)
        pair = next(((k, obj[k]) for obj in containers for k in keys if obj.get(k) is not None), None)
        if pair is None and name in subarray_loss_names and subarrays:
            sub_pairs = [
                next(((k, sub[k]) for k in keys if sub.get(k) is not None), None)
                for sub in subarrays
            ]
            declared_subs = [p for p in sub_pairs if p is not None]
            if declared_subs and len(declared_subs) == len(subarrays):
                first_k, first_v = declared_subs[0]
                if all(v == first_v for _, v in declared_subs):
                    pair = (first_k, first_v)
                else:
                    pair = (first_k, [v for _, v in declared_subs])
        if pair is None:
            value = 20.0 if name == "thermal_u_factor" and flow in ("roof", "rooftop", "house") else default
        else:
            key, value = pair
            status = "source_backed" if sources.intersection(keys) else "declared"
            if key == "dc_wiring" and isinstance(value, dict):
                # Native derives % STC from the resistance; do not relabel mOhm as percent.
                unit, value = "mode", value.get("mode", "resistance")
            if unit == "mode" and isinstance(value, dict):
                if name == "transformer":
                    value = "mv_hv" if value.get("hv") is not None else "mv"
                else:
                    value = value.get("mode", "points" if name == "horizon" else "configured")
        items[name] = {"value": deepcopy(value), "unit": unit, "status": status}
        if name == "module_quality" and status == "native_default":
            items[name]["basis"] = "Native module-tolerance mode; 3% is the stored fallback, not a verified loss."
    wind = next((obj["wind_factor"] for obj in containers if obj.get("wind_factor") is not None), None)
    if wind is not None:
        items["thermal_wind_factor"] = {"value": wind, "unit": "W/m2K per m/s",
                                        "status": "source_backed" if "wind_factor" in sources else "declared"}

    defaulted = [k for k, v in items.items() if v["status"] == "native_default"]
    unmodeled = [k for k, v in items.items() if v["status"] == "zero_unmodeled"]
    missing = [k for k in _ADVISORY_KEYS if k in unmodeled]
    pr = _pr_percent(metrics)
    advisory = None
    if pr is not None and pr >= 81 and len(missing) >= 2:
        advisory = (f"At {pr:.1f}% PR, {', '.join(missing)} are zero/unmodeled. Annual net yield in the field "
                    "is typically ~5–10% lower unless these losses are confirmed or modeled. "
                    "This is a screening advisory, not a site-specific correction.")
    elif purpose == "as_built" and pr is not None and pr < 81 and len(missing) >= 3:
        advisory = (f"At {pr:.1f}% PR, {', '.join(missing)} are zero/unmodeled. "
                    "Confirm actual site losses before comparing this as-built simulation with meter data.")
    return {"purpose": purpose, "items": items, "defaulted_losses": defaulted, "zero_unmodeled_losses": unmodeled,
            "as_built_loss_confirmation_required": purpose == "as_built" and bool(defaulted or unmodeled),
            "conservative_pr_advisory": advisory}

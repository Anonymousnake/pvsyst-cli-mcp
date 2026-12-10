"""Verified PVsyst 8.1.7 embedded built-in .BTR catalog and battery bank power-limit preflight."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

_FIELD_RE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.*?)\s*$")
_CHARGE_MARGIN = 1.01
_DISCHARGE_MARGIN = 1.00
_POWER_TOL_KW = 0.05

# Verified against PVsystCLI 8.1.7 embedded database.
BUILTIN_BTR_CATALOG: dict[str, dict[str, Any]] = {
    "Generic_LI_Module_180Ah.BTR": {
        "name": "Generic_LI_Module_180Ah.BTR",
        "manufacturer": "Generic",
        "model": "Generic Li-ion Module 25.6V 180Ah (LFP)",
        "batt_technol": "btLi_LFP",
        "v_nom_cell": 3.2,
        "n_cell_serie": 8,
        "n_cell_parall": 1,
        "n_block_serie": 1,
        "n_block_parall": 1,
        "v_nom_v": 25.6,
        "module_voltage_v": 25.6,
        "cap_nom_ah": 180.0,
        "energy_kwh": 4.608,
        "nominal_energy_kwh": 4.608,
        "usable_energy_kwh": 3.917,
        "i_max_charge_a": 174.0,
        "i_max_discharge_a": 348.0,
        "max_charge_kw_per_module": 4.50,
        "max_discharge_kw_per_module": 8.90625,
        "power_limit_verified": True,
        "source": "PVsyst 8.1.7 embedded database (verified via PVsystCLI 16S1P: 409.6 V, 73.7 kWh, 72.0 kW chg / 142.5 kW dis)",
    },
    "Generic_Solar_12V160Ah.BTR": {
        "name": "Generic_Solar_12V160Ah.BTR",
        "manufacturer": "Generic",
        "model": "Generic Lead-Acid Solar 12V 160Ah",
        "batt_technol": "btLeadAcid",
        "v_nom_cell": 2.0,
        "n_cell_serie": 6,
        "n_cell_parall": 1,
        "n_block_serie": 1,
        "n_block_parall": 1,
        "v_nom_v": 12.0,
        "module_voltage_v": 12.0,
        "cap_nom_ah": 160.0,
        "energy_kwh": 1.92,
        "nominal_energy_kwh": 1.92,
        "usable_energy_kwh": 0.96,
        "i_max_charge_a": 32.0,
        "i_max_discharge_a": 80.0,
        "max_charge_kw_per_module": None,
        "max_discharge_kw_per_module": None,
        "power_limit_verified": False,
        "source": "PVsyst 8.1.7 embedded database (referenced by _DEMO_StandAlone)",
    },
}

_BUILTIN_BTR_BY_LOWER = {k.casefold(): v for k, v in BUILTIN_BTR_CATALOG.items()}


def lookup_builtin_btr(filename: str) -> dict[str, Any] | None:
    """Case-insensitive lookup in the verified PVsyst embedded .BTR catalog."""
    if not isinstance(filename, str):
        return None
    entry = _BUILTIN_BTR_BY_LOWER.get(filename.strip().casefold())
    return dict(entry) if entry is not None else None


def list_builtin_btr_entries() -> list[dict[str, Any]]:
    """Return all curated embedded built-in .BTR entries sorted by filename."""
    return [dict(BUILTIN_BTR_CATALOG[k]) for k in sorted(BUILTIN_BTR_CATALOG, key=str.casefold)]


def _parse_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw.strip())
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def parse_btr_electrical(text: str | bytes) -> dict[str, Any]:
    """Parse key electrical specs and per-module AC power ceilings from UTF-8 .BTR text or bytes."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8-sig", errors="replace")
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if m := _FIELD_RE.match(line):
            fields.setdefault(m[1], m[2])
    v_cell = _parse_float(fields.get("VNomCell"))
    n_cs = _parse_float(fields.get("NCellSerie"))
    n_cp = _parse_float(fields.get("NCellParall"))
    n_bs = _parse_float(fields.get("NBlockSerie"))
    n_bp = _parse_float(fields.get("NBlockParall"))
    cap = _parse_float(fields.get("CapNomC10") or fields.get("CapaRef"))
    i_ch = _parse_float(fields.get("IMaxCharge"))
    i_dis = _parse_float(fields.get("IMaxDischarge"))

    n_cs_i = int(n_cs) if n_cs is not None and n_cs >= 1 else None
    n_cp_i = int(n_cp) if n_cp is not None and n_cp >= 1 else 1
    n_bs_i = int(n_bs) if n_bs is not None and n_bs >= 1 else 1
    n_bp_i = int(n_bp) if n_bp is not None and n_bp >= 1 else 1

    v_nom = round(v_cell * n_cs_i * n_bs_i, 3) if (v_cell is not None and v_cell > 0 and n_cs_i is not None) else None
    energy_kwh = round((v_nom * cap * n_bp_i) / 1000.0, 3) if (v_nom is not None and cap is not None and cap > 0) else None
    max_ch_kw = (
        round(_CHARGE_MARGIN * v_nom * i_ch * n_bp_i / 1000.0, 4)
        if (v_nom is not None and i_ch is not None and i_ch > 0)
        else None
    )
    max_dis_kw = (
        round(_DISCHARGE_MARGIN * v_nom * i_dis * n_bp_i / 1000.0, 4)
        if (v_nom is not None and i_dis is not None and i_dis > 0)
        else None
    )
    out: dict[str, Any] = {}
    if fields.get("Category"):
        out["category"] = fields["Category"]
    if fields.get("BattTechnol"):
        out["batt_technol"] = fields["BattTechnol"]
    if cap is not None:
        out["cap_nom_ah"] = cap
    if v_cell is not None:
        out["v_nom_cell"] = v_cell
    v_max_ch_cell = _parse_float(fields.get("VMax_Charge"))
    if v_max_ch_cell is not None:
        out["v_max_charge_cell"] = v_max_ch_cell
    if n_cs_i is not None:
        out["n_cell_serie"] = n_cs_i
        out["n_block_serie"] = n_bs_i
        out["n_cells_s_total"] = n_cs_i * n_bs_i
    out["n_cell_parall"] = n_cp_i
    out["n_block_parall"] = n_bp_i
    soc_ld = _parse_float(fields.get("SOCLD"))
    soc_lg = _parse_float(fields.get("SOCLG"))
    if soc_ld is not None:
        out["soc_ld"] = soc_ld
    if soc_lg is not None:
        out["soc_lg"] = soc_lg
    if v_nom is not None:
        out["v_nom_v"] = v_nom
        out["module_voltage_v"] = v_nom
    if energy_kwh is not None:
        out["energy_kwh"] = energy_kwh
        out["nominal_energy_kwh"] = energy_kwh
        if soc_ld is not None and soc_lg is not None and 0.0 <= soc_ld < soc_lg <= 1.0:
            dod = soc_lg - soc_ld
        else:
            bt = (fields.get("BattTechnol") or "").casefold()
            dod = 0.85 if "li" in bt else 0.50
        out["usable_energy_kwh"] = round(energy_kwh * dod, 3)
    if i_ch is not None:
        out["i_max_charge_a"] = i_ch
    if i_dis is not None:
        out["i_max_discharge_a"] = i_dis
    if max_ch_kw is not None:
        out["max_charge_kw_per_module"] = max_ch_kw
    if max_dis_kw is not None:
        out["max_discharge_kw_per_module"] = max_dis_kw
    out["power_limit_verified"] = bool(max_ch_kw is not None or max_dis_kw is not None)
    return out


def resolve_btr_electrical(workspace: Path, filename: str, *, library: str = "workspace", builtin_root: Path | None = None) -> dict[str, Any] | None:
    """Resolve battery electrical metadata from workspace/DataRO .BTR file or curated builtin catalog."""
    if not isinstance(filename, str) or not filename or any(c in filename for c in ("/", "\\", "..")):
        return None
    # PVsystCLI resolves workspace ComposPV/Batteries/<name> before DataRO builtin regardless of library label.
    candidates: list[Path] = [workspace / "ComposPV" / "Batteries" / filename]
    if builtin_root is not None:
        # ComponentStore.builtin points to DataRO/.../ComposPV, so Batteries/ is a direct child;
        # also accept a workspace-shaped root containing ComposPV/Batteries/.
        candidates.append(builtin_root / "Batteries" / filename)
        candidates.append(builtin_root / "ComposPV" / "Batteries" / filename)
    max_bytes = 2 * 1024 * 1024
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
            if path.stat().st_size > max_bytes:
                continue
            text = path.read_bytes().decode("utf-8-sig")
            if "PVObject_=pvBattery" in text:
                return parse_btr_electrical(text)
        except (OSError, UnicodeDecodeError):
            continue
    if library == "builtin" or not (workspace / "ComposPV" / "Batteries" / filename).is_file():
        return lookup_builtin_btr(filename)
    return None


def check_battery_power_limits(
    btr_info: dict[str, Any] | None,
    *,
    battery_name: str,
    series_count: int,
    parallel_count: int,
    max_charge_ac_kw: float | None,
    max_discharge_ac_kw: float | None,
) -> dict[str, Any] | None:
    """Preflight check matching PVsystCLI 8.1.7 battery bank charge/discharge current ceilings."""
    if not isinstance(btr_info, dict) or not btr_info.get("power_limit_verified"):
        return None
    scale = series_count * parallel_count
    ch_per_mod = btr_info.get("max_charge_kw_per_module")
    dis_per_mod = btr_info.get("max_discharge_kw_per_module")
    pack_ch_kw = round(float(ch_per_mod) * scale, 2) if ch_per_mod is not None else None
    pack_dis_kw = round(float(dis_per_mod) * scale, 2) if dis_per_mod is not None else None
    if max_charge_ac_kw is not None and pack_ch_kw is not None and max_charge_ac_kw > pack_ch_kw + _POWER_TOL_KW:
        raise ValueError(
            f"max_charge_ac_kw ({max_charge_ac_kw:.2f} kW) exceeds battery current limitation "
            f"({pack_ch_kw:.1f} kW for {battery_name} {series_count}Sx{parallel_count}P). "
            f"Reduce max_charge_ac_kw to <= {pack_ch_kw:.1f} kW or increase battery series/parallel count."
        )
    if max_discharge_ac_kw is not None and pack_dis_kw is not None and max_discharge_ac_kw > pack_dis_kw + _POWER_TOL_KW:
        raise ValueError(
            f"max_discharge_ac_kw ({max_discharge_ac_kw:.2f} kW) exceeds battery current limitation "
            f"({pack_dis_kw:.1f} kW for {battery_name} {series_count}Sx{parallel_count}P). "
            f"Reduce max_discharge_ac_kw to <= {pack_dis_kw:.1f} kW or increase battery series/parallel count."
        )
    return {
        "battery_name": battery_name,
        "series_count": series_count,
        "parallel_count": parallel_count,
        "pack_max_charge_kw": pack_ch_kw,
        "pack_max_discharge_kw": pack_dis_kw,
    }


def compute_battery_bank_summary(
    btr_info: dict[str, Any] | None,
    *,
    file_name: str,
    series_count: int,
    parallel_count: int,
    soc_min: float | None = None,
    soc_max: float | None = None,
) -> dict[str, Any]:
    """Compute explicit pack voltage, nominal kWh, and usable kWh for a configured NBattSerie x NBattParall bank."""
    info = btr_info if isinstance(btr_info, dict) else {}
    v_mod = info.get("module_voltage_v") if info.get("module_voltage_v") is not None else info.get("v_nom_v")
    e_mod = info.get("nominal_energy_kwh") if info.get("nominal_energy_kwh") is not None else info.get("energy_kwh")
    cap_mod = info.get("cap_nom_ah")
    total_mods = int(series_count) * int(parallel_count)
    pack_v = round(float(v_mod) * int(series_count), 2) if v_mod is not None else None
    nom_kwh = round(float(e_mod) * total_mods, 3) if e_mod is not None else None
    if soc_min is not None and soc_max is not None and 0.0 <= float(soc_min) < float(soc_max) <= 1.0:
        dod = float(soc_max) - float(soc_min)
        soc_win = [round(float(soc_min), 4), round(float(soc_max), 4)]
    else:
        dod = (float(info["usable_energy_kwh"]) / float(e_mod)) if (info.get("usable_energy_kwh") and e_mod) else 0.85
        soc_win = None
    usable_kwh = round(nom_kwh * dod, 3) if nom_kwh is not None else None
    out: dict[str, Any] = {
        "file_name": file_name,
        "series_count": int(series_count),
        "parallel_count": int(parallel_count),
        "total_modules": total_mods,
        "module_voltage_v": round(float(v_mod), 3) if v_mod is not None else None,
        "pack_voltage_v": pack_v,
        "module_energy_kwh": round(float(e_mod), 3) if e_mod is not None else None,
        "nominal_energy_kwh": nom_kwh,
        "usable_energy_kwh": usable_kwh,
    }
    if cap_mod is not None:
        out["pack_capacity_ah"] = round(float(cap_mod) * int(parallel_count), 2)
    if soc_win is not None:
        out["soc_window"] = soc_win
    return out


def assess_btr_compatibility(
    btr_info: dict[str, Any] | None,
    *,
    battery_name: str,
    soc_min: float | None = None,
    soc_max: float | None = None,
) -> list[str]:
    """Validate .BTR single-block topology against PVsystCLI 8.1.7 limits and return advisory warnings."""
    if not isinstance(btr_info, dict):
        return []
    warnings: list[str] = []
    cat = str(btr_info.get("category") or "")
    n_cs = btr_info.get("n_cell_serie")
    n_bs = btr_info.get("n_block_serie") or 1
    v_cell = btr_info.get("v_nom_cell")
    if cat == "BatteryModule" and n_cs is not None and v_cell is not None:
        v_block = round(float(n_cs) * float(v_cell), 2)
        v_max_ch = btr_info.get("v_max_charge_cell")
        v_block_max = round(float(n_cs) * float(v_max_ch), 2) if v_max_ch is not None else None
        if int(n_cs) == 1 and int(n_bs) > 1:
            raise ValueError(
                f"{battery_name} uses NCellSerie=1 x NBlockSerie={n_bs}, which PVsystCLI 8.1.7 rejects "
                "('The selected battery is in error'); rebuild with 2 <= NCellSerie <= 21(NMC)/25(LFP) per block."
            )
        if v_block > 80.0 + 1e-6 or (v_block_max is not None and v_block_max > 92.0 + 1e-6) or int(n_cs) > 25:
            max_txt = f", max charge {v_block_max:.1f} V" if v_block_max is not None else ""
            warnings.append(
                f"{battery_name} single-block voltage is {v_block:.1f} V (NCellSerie={n_cs}{max_txt}), outside the "
                "verified conservative PVsystCLI 8.1.7 BatteryModule envelope (<= 80 V nom / <= 92 V max / <= 25S); "
                "rebuild with smaller NCellSerie x NBlockSerie if PVsystCLI reports 'The selected battery is in error'."
            )
    soc_ld = btr_info.get("soc_ld")
    soc_lg = btr_info.get("soc_lg")
    if soc_min is not None and soc_max is not None and soc_ld is not None and soc_lg is not None:
        if float(soc_min) < float(soc_ld) - 1e-6 or float(soc_max) > float(soc_lg) + 1e-6:
            warnings.append(
                f"Variant SOC window [{float(soc_min):.2f}, {float(soc_max):.2f}] extends outside {battery_name} "
                f"declared SOCLD..SOCLG [{float(soc_ld):.2f}, {float(soc_lg):.2f}]; verify manufacturer depth-of-discharge limits."
            )
    return warnings

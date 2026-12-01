"""C&I two-charge-two-discharge TOU + peak-demand BESS dispatch, external 8760 load loader, and dual accounting."""
from __future__ import annotations

import csv
import html
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pvsyst_auto.energy.profiles import load_snapshot
from pvsyst_auto.energy.storage import plan_tou_storage_schedule
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.validation import finite_number as _finite

_LOAD_COL_CANDIDATES = ("E_User", "P_Load", "P Load", "Load_kW", "Load", "Power_kW", "P_kW", "P_use")
_ALLOWED_LOAD_FOLDERS = ("UserHourlyParams", "UserHourly", "LoadProfiles", "Results", "UserData")
_MAX_LOAD_FILE_BYTES = 32 * 1024 * 1024
_LOAD_DATE_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%y %H:%M",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
)


def validate_bess_params(bess_params_raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize BESS parameters once for both Stage 1 and Stage 2."""
    bp_raw = dict(bess_params_raw or {})
    bp = {
        "soc_min": _finite(bp_raw.get("soc_min", 0.10), "bess_params.soc_min", minimum=0.0, maximum=0.9),
        "soc_max": _finite(bp_raw.get("soc_max", 0.95), "bess_params.soc_max", minimum=0.1, maximum=1.0),
        "initial_soc": _finite(bp_raw.get("initial_soc", 0.20), "bess_params.initial_soc", minimum=0.0, maximum=1.0),
        "round_trip_efficiency": _finite(bp_raw.get("round_trip_efficiency", 0.88), "bess_params.round_trip_efficiency", minimum=0.5, maximum=1.0),
        "allow_grid_charging": bool(bp_raw.get("allow_grid_charging", True)),
        "cycles_per_day": int(bp_raw.get("cycles_per_day", 2)),
        "min_spread": _finite(bp_raw.get("min_spread", 0.05), "bess_params.min_spread", minimum=0.0),
        "peak_shaving_limit_kw": (
            _finite(bp_raw["peak_shaving_limit_kw"], "bess_params.peak_shaving_limit_kw", minimum=0.0)
            if bp_raw.get("peak_shaving_limit_kw") is not None else None
        ),
        "demand_reserve_soc": (
            _finite(bp_raw["demand_reserve_soc"], "bess_params.demand_reserve_soc", minimum=0.0, maximum=1.0)
            if bp_raw.get("demand_reserve_soc") is not None else None
        ),
        "max_daily_cycles": (
            _finite(bp_raw["max_daily_cycles"], "bess_params.max_daily_cycles", minimum=0.01, maximum=4.0)
            if bp_raw.get("max_daily_cycles") is not None else None
        ),
        "monthly_charge_hours": bp_raw.get("monthly_charge_hours"),
        "monthly_discharge_hours": bp_raw.get("monthly_discharge_hours"),
        "grid_charge_peak_margin": _finite(bp_raw.get("grid_charge_peak_margin", 0.98), "bess_params.grid_charge_peak_margin", minimum=0.5, maximum=1.0),
    }
    if bp["soc_min"] >= bp["soc_max"]:
        raise ValueError("bess_params.soc_min must be < bess_params.soc_max")
    reserve = bp["demand_reserve_soc"]
    if reserve is not None and not (bp["soc_min"] <= reserve <= bp["soc_max"]):
        raise ValueError(
            f"bess_params.demand_reserve_soc ({reserve}) must lie within "
            f"[soc_min={bp['soc_min']}, soc_max={bp['soc_max']}]"
        )
    return bp


def _parse_load_timestamp(text: str) -> datetime | None:
    raw = text.strip()
    if not raw:
        return None
    for fmt in _LOAD_DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def windows_vary_across_year(windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]]) -> bool:
    """Return True if any month or weekday/weekend pair differs from the uniform annual schedule."""
    return len({windows[(m, dt)] for m in range(1, 13) for dt in ("weekday", "weekend")}) > 1


def _verify_load_alignment(
    stamps: list[datetime],
    values: list[float],
    *,
    expected_len: int,
    pv_stamps: list[datetime] | None,
    source_name: str,
) -> list[float]:
    if len(values) != expected_len:
        raise ValueError(
            f"Hourly load CSV row count ({len(values)}) does not match baseline PV CSV rows ({expected_len})"
        )
    for val in values:
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"Load value must be finite and >= 0 in {source_name}")
    if pv_stamps is not None:
        if len(stamps) != len(pv_stamps):
            raise ValueError(
                f"Hourly load CSV {source_name} timestamp count ({len(stamps)}) does not match baseline PV rows ({len(pv_stamps)})"
            )
        for idx, (s_ld, s_pv) in enumerate(zip(stamps, pv_stamps)):
            if idx > 0 and s_ld - stamps[idx - 1] != timedelta(hours=1):
                raise ValueError(
                    f"Hourly load CSV {source_name} has irregular interval at row {idx + 1}: "
                    f"{stamps[idx - 1]:%Y-%m-%d %H:%M} -> {s_ld:%Y-%m-%d %H:%M}"
                )
            if s_ld != s_pv:
                raise ValueError(
                    f"Hourly load CSV {source_name} timestamp mismatch at row {idx + 1}: "
                    f"load has {s_ld:%Y-%m-%d %H:%M}, PV baseline has {s_pv:%Y-%m-%d %H:%M}"
                )
    return values


def resolve_hourly_csv_load(
    workspace: Path | None,
    load_profile: dict[str, Any],
    expected_len: int,
    *,
    pv_stamps: list[datetime] | None = None,
) -> list[float]:
    """Load an external 8760/8784 hourly load CSV or load manifest aligned by timestamp to PV rows."""
    if workspace is None:
        raise ValueError("workspace is required when load_profile.mode='hourly_csv'")
    csv_path: Path | None = None
    manifest_name = load_profile.get("load_manifest_name")
    csv_name = load_profile.get("csv_name")

    if manifest_name:
        if csv_name:
            raise ValueError("Specify either load_profile.load_manifest_name or csv_name, not both")
        m_name = safe_filename(str(manifest_name), ".json")
        m_path = workspace_file(workspace, "Results", m_name, ".json")
        if not m_path.is_file():
            raise FileNotFoundError(f"Load manifest not found in Results/: {m_path.name}")
        if m_path.stat().st_size > _MAX_LOAD_FILE_BYTES:
            raise ValueError(f"Load manifest exceeds 32MB read limit: {m_path.name}")
        manifest = json.loads(m_path.read_text(encoding="utf-8-sig"))
        if not isinstance(manifest, dict):
            raise ValueError(f"Load manifest {m_path.name} must contain a JSON object")
        if manifest.get("load_record_version") is not None:
            _, profile, pairs = load_snapshot(workspace, m_name)
            stamps = [st for st, _ in pairs]
            values = [float(kw) for _, kw in pairs]
            return _verify_load_alignment(stamps, values, expected_len=expected_len, pv_stamps=pv_stamps, source_name=profile.name)
        if manifest.get("status") is not None and manifest.get("status") != "prepared":
            raise ValueError(f"Load manifest {m_path.name} has non-prepared status: {manifest.get('status')!r}")
        ref = (
            manifest.get("normalized_csv")
            or manifest.get("prepared_csv")
            or manifest.get("csv_path")
            or manifest.get("csv_name")
            or ((manifest.get("artifacts") or {}).get("csv") if isinstance(manifest.get("artifacts"), dict) else None)
        )
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"Load manifest {m_path.name} lacks a CSV reference")
        ref_path = Path(ref)
        if ref_path.is_absolute():
            resolved = ref_path.resolve()
            if resolved.suffix.lower() != ".csv":
                raise ValueError(f"Load manifest CSV must have .csv extension: {resolved.name}")
            allowed_dirs = {(workspace / folder).resolve() for folder in _ALLOWED_LOAD_FOLDERS}
            if resolved.parent not in allowed_dirs:
                raise ValueError("Load manifest CSV must reside in an allowed workspace load directory")
            if not resolved.is_file():
                raise FileNotFoundError(f"Load manifest CSV not found: {resolved}")
            csv_path = resolved
        else:
            csv_name = safe_filename(ref_path.name, ".csv")

    if csv_path is None:
        if not isinstance(csv_name, str) or not csv_name.strip():
            raise ValueError("load_profile.mode='hourly_csv' requires csv_name or load_manifest_name")
        safe = safe_filename(csv_name, ".csv")
        for folder in _ALLOWED_LOAD_FOLDERS:
            cand = workspace_file(workspace, folder, safe, ".csv")
            if cand.is_file():
                csv_path = cand
                break
        if csv_path is None:
            raise FileNotFoundError(f"Hourly load CSV not found in UserHourlyParams/UserHourly/LoadProfiles/Results/UserData: {safe}")

    if csv_path.stat().st_size > _MAX_LOAD_FILE_BYTES:
        raise ValueError(f"Hourly load CSV exceeds 32MB read limit: {csv_path.name}")

    raw_lines = [
        ln for ln in csv_path.read_text(encoding="utf-8-sig").splitlines()
        if ln.strip() and not ln.lstrip().startswith(("#", "*"))
    ]
    if not raw_lines:
        raise ValueError(f"Hourly load CSV is empty: {csv_path.name}")
    delim = ";" if raw_lines[0].count(";") > raw_lines[0].count(",") else ","
    rows = list(csv.reader(raw_lines, delimiter=delim))
    header = [c.strip() for c in rows[0]]
    col_idx: int | None = None
    date_idx: int | None = None
    data_start = 1
    for i, h in enumerate(header):
        if h.casefold() in ("date", "date/time", "datetime", "timestamp", "time"):
            date_idx = i
            break
    for cand in _LOAD_COL_CANDIDATES:
        for i, h in enumerate(header):
            if h.casefold() == cand.casefold():
                col_idx = i
                break
        if col_idx is not None:
            break
    if col_idx is None:
        try:
            float(header[-1])
            col_idx = len(header) - 1
            data_start = 0
        except ValueError:
            if len(header) >= 2:
                col_idx = 1
            elif len(header) == 1:
                col_idx = 0
            else:
                raise ValueError(f"Could not detect load column in {csv_path.name}")
    if date_idx is None and col_idx != 0 and len(header) >= 2:
        date_idx = 0

    hdr_lower = header[col_idx].casefold()
    unit_scale = 0.001 if (data_start == 1 and ("[w]" in hdr_lower or "(w)" in hdr_lower)) else (
        1000.0 if (data_start == 1 and ("[mw]" in hdr_lower or "(mw)" in hdr_lower)) else 1.0
    )
    values: list[float] = []
    stamps: list[datetime] = []
    for row_idx, row in enumerate(rows[data_start:], start=data_start + 1):
        if not row or col_idx >= len(row):
            continue
        txt = row[col_idx].strip()
        if not txt:
            continue
        unit_tok = txt.lower().strip("[]()")
        if txt.startswith("[") or unit_tok in ("kw", "w", "kwh", "wh", "mw", "mwh"):
            if not values:
                if unit_tok in ("w", "wh"):
                    unit_scale = 0.001
                elif unit_tok in ("mw", "mwh"):
                    unit_scale = 1000.0
                elif unit_tok in ("kw", "kwh"):
                    unit_scale = 1.0
            continue
        if pv_stamps is not None:
            if date_idx is None or date_idx >= len(row):
                raise ValueError(f"Hourly load CSV {csv_path.name} lacks a timestamp column required for PV alignment")
            ts = _parse_load_timestamp(row[date_idx])
            if ts is None:
                raise ValueError(f"Invalid timestamp at row {row_idx} in {csv_path.name}: {row[date_idx]!r}")
            stamps.append(ts)
        try:
            val = float(txt) * unit_scale
        except ValueError as exc:
            raise ValueError(f"Invalid numeric load at row {row_idx} in {csv_path.name}: {txt!r}") from exc
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"Load value must be finite and >= 0 at row {row_idx} in {csv_path.name}")
        values.append(val)

    return _verify_load_alignment(stamps, values, expected_len=expected_len, pv_stamps=pv_stamps, source_name=csv_path.name)


def _parse_hour_list(raw: Any, label: str) -> frozenset[int]:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of hours in 0..23")
    out: set[int] = set()
    for item in raw:
        if type(item) is not int or not 0 <= item <= 23:
            raise ValueError(f"{label} entries must be integers in 0..23")
        out.add(item)
    return frozenset(out)


def resolve_monthly_tou_windows(
    *,
    tariff: dict,
    tar_cfg: dict,
    bess_params: dict[str, Any],
    max_pcs: float,
) -> tuple[dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]], dict[str, Any] | None]:
    """Build per-(month, day_type) (charge_hours, discharge_hours) lookup covering two-cycle & seasonal TOU."""
    explicit_ch = bess_params.get("monthly_charge_hours")
    explicit_dis = bess_params.get("monthly_discharge_hours")
    windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]] = {}
    rep_plan: dict[str, Any] | None = None

    if tar_cfg["mode"] == "tou" and tariff.get("tou_schedule"):
        cache: dict[tuple[Any, ...], tuple[frozenset[int], frozenset[int], dict[str, Any]]] = {}
        for m in range(1, 13):
            for dt_key in ("weekday", "weekend"):
                sig = tuple(
                    (
                        p["name"],
                        tuple(sorted(p["hours"])),
                        p["import_rate"],
                    )
                    for p in tar_cfg["tou_schedule"]
                    if (p["months"] is None or m in p["months"])
                    and (p["day_type"] == "all" or p["day_type"] == dt_key)
                )
                if sig not in cache:
                    plan = plan_tou_storage_schedule(
                        tou_schedule=tariff["tou_schedule"],
                        charge_power_kw=max_pcs,
                        discharge_power_kw=max_pcs,
                        cycles_per_day=bess_params["cycles_per_day"],
                        round_trip_efficiency=bess_params["round_trip_efficiency"],
                        min_spread=bess_params["min_spread"],
                        month=m,
                        day_type=dt_key,
                        default_import_rate=tar_cfg["import_tariff"],
                        default_export_rate=tar_cfg["feed_in_tariff"],
                    )
                    ch_h = frozenset(h for cyc in plan["cycles"] for h in cyc["charge_hours"])
                    dis_h = frozenset(h for cyc in plan["cycles"] for h in cyc["discharge_hours"])
                    cache[sig] = (ch_h, dis_h, plan)
                    if rep_plan is None or (rep_plan.get("planned_cycles_count", 0) == 0 and plan.get("planned_cycles_count", 0) > 0):
                        rep_plan = plan
                ch_h, dis_h, _ = cache[sig]
                windows[(m, dt_key)] = (ch_h, dis_h)
    else:
        for m in range(1, 13):
            for dt_key in ("weekday", "weekend"):
                windows[(m, dt_key)] = (frozenset(), frozenset())

    if explicit_ch is not None or explicit_dis is not None:
        for m in range(1, 13):
            cur_ch_w, cur_dis_w = windows[(m, "weekday")]
            cur_ch_e, cur_dis_e = windows[(m, "weekend")]
            if isinstance(explicit_ch, dict):
                raw_c = explicit_ch.get(str(m), explicit_ch.get(m, explicit_ch.get("all")))
                if raw_c is not None:
                    cur_ch_w = cur_ch_e = _parse_hour_list(raw_c, f"monthly_charge_hours[{m}]")
            if isinstance(explicit_dis, dict):
                raw_d = explicit_dis.get(str(m), explicit_dis.get(m, explicit_dis.get("all")))
                if raw_d is not None:
                    cur_dis_w = cur_dis_e = _parse_hour_list(raw_d, f"monthly_discharge_hours[{m}]")
            windows[(m, "weekday")] = (cur_ch_w, cur_dis_w)
            windows[(m, "weekend")] = (cur_ch_e, cur_dis_e)

        eff_ch, eff_dis = windows[(1, "weekday")]
        ch_48 = [max_pcs if (slot // 2) in eff_ch else 0.0 for slot in range(48)]
        dis_48 = [max_pcs if (slot // 2) in eff_dis else 0.0 for slot in range(48)]
        rep_plan = {
            **(rep_plan or {}),
            "cycles": [],
            "charging_schedule_48": ch_48,
            "discharging_schedule_48": dis_48,
            "planned_cycles_count": 1 if (eff_ch and eff_dis) else 0,
            "overridden_from_monthly_hours": True,
        }

    return windows, rep_plan


def simulate_tou_peak_shaving(
    *,
    series: dict[str, Any],
    bess_kwh: float,
    pcs_kw: float,
    tariff: dict,
    bess_params: dict[str, Any],
    windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]],
    allow_grid_override: bool | None = None,
) -> dict[str, Any]:
    """C&I combined two-charge-two-discharge TOU + demand peak-shaving dispatch model."""
    dt = series["dt_hours"]
    months = series["months"]
    hours = series["hours"]
    day_keys = series["day_keys"]
    weekends = series["weekends"]
    pv_list = series["pv_kw"]
    ld_list = series["load_kw"]
    imp_list = series["imp_rates"]
    exp_list = series["exp_rates"]
    has_load = series["has_load"]

    soc_min_f = bess_params["soc_min"]
    soc_max_f = bess_params["soc_max"]
    soc_init_f = bess_params["initial_soc"]
    reserve_f = bess_params.get("demand_reserve_soc")
    reserve_f = soc_min_f if reserve_f is None else float(reserve_f)
    if not (soc_min_f <= reserve_f <= soc_max_f):
        raise ValueError(f"bess_params.demand_reserve_soc ({reserve_f}) must lie within [soc_min={soc_min_f}, soc_max={soc_max_f}]")
    rte = bess_params["round_trip_efficiency"]
    allow_grid_ch = bess_params["allow_grid_charging"] if allow_grid_override is None else allow_grid_override
    peak_limit_cfg = bess_params.get("peak_shaving_limit_kw")
    max_daily_cycles = bess_params.get("max_daily_cycles")
    margin = float(bess_params.get("grid_charge_peak_margin", 0.98))

    eta_ch = math.sqrt(rte)
    eta_dis = math.sqrt(rte)
    e_min = bess_kwh * soc_min_f
    e_max = bess_kwh * soc_max_f
    e_reserve = bess_kwh * reserve_f
    usable_kwh = max(0.0, e_max - e_min)
    soc_kwh = min(e_max, max(e_min, bess_kwh * soc_init_f)) if bess_kwh > 0 else 0.0
    daily_cap_kwh = (float(max_daily_cycles) * usable_kwh) if (max_daily_cycles is not None and usable_kwh > 0) else math.inf

    max_load = max(ld_list) if ld_list else 0.0
    peak_limit = peak_limit_cfg if peak_limit_cfg is not None else max(0.0, max_load - 0.85 * pcs_kw)

    dc_cfg = tariff.get("demand_charge")
    base_month_peaks = [0.0] * 13
    for m, l_kw in zip(months, ld_list):
        if l_kw > base_month_peaks[m]:
            base_month_peaks[m] = l_kw
    act_month_peaks = [0.0] * 13

    eff_pcs = pcs_kw if bess_kwh > 0 else 0.0
    cur_day = None
    day_dis_kwh = 0.0
    max_day_cycles_obs = 0.0

    pv_export_kwh = 0.0
    grid_import_kwh = 0.0
    load_kwh = 0.0
    self_cons_kwh = 0.0
    bat_ch_ac_kwh = 0.0
    bat_dis_ac_kwh = 0.0
    bat_dis_dc_kwh = 0.0
    pv_to_bat_kwh = 0.0
    grid_to_bat_kwh = 0.0
    grid_charge_cost = 0.0
    export_rev = 0.0
    baseline_bill = 0.0
    actual_bill = 0.0

    for dkey, is_wknd, m, h, p_kw, l_kw, imp_r, exp_r in zip(
        day_keys, weekends, months, hours, pv_list, ld_list, imp_list, exp_list
    ):
        if dkey != cur_day:
            cur_day = dkey
            day_dis_kwh = 0.0

        dt_key = "weekend" if is_wknd else "weekday"
        ch_hours, dis_hours = windows[(m, dt_key)]

        direct_pv = min(p_kw, l_kw) if has_load else 0.0
        excess_pv = max(0.0, p_kw - direct_pv)
        net_load = max(0.0, l_kw - direct_pv) if has_load else 0.0

        ch_ac_kw = 0.0
        dis_ac_kw = 0.0

        if eff_pcs > 0.0 and usable_kwh > 0.0:
            max_ch_soc = max(0.0, (e_max - soc_kwh) / (eta_ch * dt))
            max_dis_soc = max(0.0, (soc_kwh - e_min) * eta_dis / dt)
            max_tou_dis_soc = max(0.0, (soc_kwh - e_reserve) * eta_dis / dt)
            max_dis_day = max(0.0, (daily_cap_kwh - day_dis_kwh) * eta_dis / dt) if math.isfinite(daily_cap_kwh) else math.inf

            # Priority 1: Demand peak shaving whenever net_load exceeds peak_limit (can draw down to soc_min)
            if has_load and net_load > peak_limit:
                need_shave = net_load - peak_limit
                dis_ac_kw = min(need_shave, eff_pcs, max_dis_soc, max_dis_day)
            # Priority 2: Discretionary TOU peak discharge down to demand_reserve_soc
            elif has_load and h in dis_hours and net_load > 0.0:
                dis_ac_kw = min(net_load, eff_pcs, max_tou_dis_soc, max_dis_day)
            # Priority 3: Valley charge (PV excess + anti-spike grid charging capped by monthly peak ceiling)
            elif h in ch_hours:
                if allow_grid_ch and has_load:
                    if dc_cfg is not None:
                        base_ceil = base_month_peaks[m] * margin
                        eff_ceil = min(peak_limit, base_ceil) if peak_limit_cfg is not None else base_ceil
                    elif peak_limit_cfg is not None:
                        eff_ceil = peak_limit
                    else:
                        eff_ceil = math.inf
                    grid_cap = max(0.0, eff_ceil - net_load) if math.isfinite(eff_ceil) else eff_pcs
                    desired_ch = min(eff_pcs, excess_pv + grid_cap)
                    ch_ac_kw = min(desired_ch, eff_pcs, max_ch_soc)
                elif excess_pv > 0.0:
                    ch_ac_kw = min(excess_pv, eff_pcs, max_ch_soc)
            elif excess_pv > 0.0:
                ch_ac_kw = min(excess_pv, eff_pcs, max_ch_soc)

            soc_kwh += (ch_ac_kw * eta_ch - dis_ac_kw / eta_dis) * dt
            soc_kwh = min(e_max, max(e_min, soc_kwh))
            if dis_ac_kw > 0.0:
                dis_bat_kwh = dis_ac_kw * dt / eta_dis
                day_dis_kwh += dis_bat_kwh
                bat_dis_dc_kwh += dis_bat_kwh
                max_day_cycles_obs = max(max_day_cycles_obs, day_dis_kwh / usable_kwh)

        pv_to_bat = min(excess_pv, ch_ac_kw)
        grid_to_bat = max(0.0, ch_ac_kw - pv_to_bat)
        export_kw = max(0.0, excess_pv - pv_to_bat)
        import_kw = max(0.0, net_load - dis_ac_kw) + grid_to_bat

        if import_kw > act_month_peaks[m]:
            act_month_peaks[m] = import_kw

        e_exp = export_kw * dt
        e_imp = import_kw * dt
        e_ld = l_kw * dt
        if has_load:
            e_sc = (direct_pv + pv_to_bat) * dt
            b_bill = e_ld * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r
        else:
            sc_ratio = (
                tariff["self_consumption_ratio"]
                if (tariff["mode"] != "feed_in" and tariff["self_consumption_ratio"] is not None)
                else 0.0
            )
            e_sc = e_exp * sc_ratio
            e_exp = e_exp - e_sc
            b_bill = e_sc * imp_r
            a_bill = e_imp * imp_r
            e_rev = e_exp * exp_r

        pv_export_kwh += e_exp
        grid_import_kwh += e_imp
        load_kwh += e_ld
        self_cons_kwh += e_sc
        bat_ch_ac_kwh += ch_ac_kw * dt
        bat_dis_ac_kwh += dis_ac_kw * dt
        pv_to_bat_kwh += pv_to_bat * dt
        grid_to_bat_kwh += grid_to_bat * dt
        grid_charge_cost += grid_to_bat * dt * imp_r
        baseline_bill += b_bill
        actual_bill += a_bill
        export_rev += e_rev

    y1_demand_savings, avg_peak_red = compute_demand_charge_savings(
        dc_cfg, has_load, base_month_peaks, act_month_peaks,
    )

    y1_energy_kwh = sum(pv_list) * dt
    y1_energy_benefit = export_rev + (baseline_bill - actual_bill)
    y1_gross_benefit = y1_energy_benefit + y1_demand_savings
    eq_cycles = (bat_dis_dc_kwh / usable_kwh) if usable_kwh > 0 else 0.0
    sc_rate_pct = (self_cons_kwh / y1_energy_kwh * 100.0) if y1_energy_kwh > 0 else 0.0

    return {
        "year1_energy_kwh": y1_energy_kwh,
        "year1_energy_benefit": y1_energy_benefit,
        "year1_demand_savings": y1_demand_savings,
        "year1_gross_benefit": y1_gross_benefit,
        "pv_export_kwh": round(pv_export_kwh, 2),
        "grid_import_kwh": round(grid_import_kwh, 2),
        "self_consumed_kwh": round(self_cons_kwh, 2),
        "self_consumption_pct": round(sc_rate_pct, 2),
        "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
        "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
        "pv_to_bat_kwh": round(pv_to_bat_kwh, 2),
        "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
        "grid_charge_cost": round(grid_charge_cost, 2),
        "equivalent_full_cycles": round(eq_cycles, 1),
        "max_daily_cycles_observed": round(max_day_cycles_obs, 3),
        "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
        "max_monthly_peak_increase_kw": round(
            max((act_month_peaks[m] - base_month_peaks[m] for m in range(1, 13)), default=0.0), 4
        ),
    }


def format_bess_accounting_html(bess_optimization: dict[str, Any], *, language: str, currency: str) -> str:
    """Render a compact HTML table comparing PVsyst native PV-only vs extended grid-charge delta."""
    best = bess_optimization.get("best") or {}
    acct = best.get("accounting_breakdown")
    if not isinstance(acct, dict):
        return ""
    pv_only = acct.get("pvsyst_native_pv_only") or {}
    delta = acct.get("extended_grid_charge_delta") or {}
    note = acct.get("native_boundary_note") or ""
    if language == "zh":
        hdr = ("口径拆分项", "首年收益", "净现值 NPV", "等效循环(次)", "电网充电(kWh)")
        r1 = "PVsyst 原生纯光充基准口径"
        r2 = "扩展谷电电网充电套利增量"
        r3 = "合计联合调度口径（两充两放+削峰）"
    else:
        hdr = ("Accounting Scope", "Year-1 Benefit", "NPV", "Eq. Cycles", "Grid Charge (kWh)")
        r1 = "PVsyst Native PV-Only Baseline"
        r2 = "Extended Grid-Charge Arbitrage Delta"
        r3 = "Combined Two-Cycle Dispatch Total"
    fmt = lambda v, d=0: "—" if v is None else f"{float(v):,.{d}f}"
    sfmt = lambda v, d=0: "—" if v is None else f"{float(v):+,.{d}f}"
    return (
        "<div style='margin-top:14px'>"
        "<table><thead><tr>"
        + "".join(f"<th>{html.escape(h)}</th>" for h in hdr)
        + "</tr></thead><tbody>"
        + f"<tr><td>{html.escape(r1)}</td><td>{fmt(pv_only.get('year1_gross_benefit'), 0)} {html.escape(currency)}</td>"
        + f"<td>{fmt(pv_only.get('npv'), 0)}</td><td>{fmt(pv_only.get('equivalent_full_cycles'), 1)}</td><td>0</td></tr>"
        + f"<tr><td>{html.escape(r2)}</td><td>{sfmt(delta.get('incremental_year1_benefit'), 0)} {html.escape(currency)}</td>"
        + f"<td>{sfmt(delta.get('incremental_npv'), 0)}</td><td>{sfmt(delta.get('incremental_cycles'), 1)}</td><td>{fmt(delta.get('grid_to_bat_kwh'), 1)}</td></tr>"
        + f"<tr><td><strong>{html.escape(r3)}</strong></td><td><strong>{fmt(best.get('year1_gross_benefit'), 0)} {html.escape(currency)}</strong></td>"
        + f"<td><strong>{fmt(best.get('npv'), 0)}</strong></td><td><strong>{fmt(best.get('equivalent_full_cycles'), 1)}</strong></td><td><strong>{fmt(delta.get('grid_to_bat_kwh'), 1)}</strong></td></tr>"
        + "</tbody></table>"
        + f"<p style='font-size:12px;color:#64748b;margin-top:8px'>{html.escape(note)}</p></div>"
    )


def compute_demand_charge_savings(
    dc_cfg: dict[str, Any] | None,
    has_load: bool,
    base_month_peaks: list[float],
    act_month_peaks: list[float],
) -> tuple[float, float]:
    """Compute annual demand-charge savings and average monthly peak reduction across active billing months."""
    if dc_cfg is None or not has_load:
        return 0.0, 0.0
    rate = dc_cfg["demand_rate_per_kw_month"]
    active_months = dc_cfg["months"]
    base_dc = sum(base_month_peaks[m] * rate for m in active_months)
    act_dc = sum(act_month_peaks[m] * rate for m in active_months)
    avg_peak_red = sum(base_month_peaks[m] - act_month_peaks[m] for m in active_months) / max(1, len(active_months))
    if dc_cfg["billing_mode"] == "demand":
        return base_dc - act_dc, avg_peak_red
    if dc_cfg["billing_mode"] == "capacity":
        return 0.0, avg_peak_red
    cap_charge = len(active_months) * dc_cfg["contract_capacity_kva"] * dc_cfg["capacity_rate_per_kva_month"]
    return min(base_dc, cap_charge) - min(act_dc, cap_charge), avg_peak_red


def compute_pareto_frontier(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Non-dominated Pareto frontier minimizing CAPEX and maximizing NPV."""
    ordered = sorted(candidates, key=lambda c: (c["capex_total"], -c["npv"]))
    frontier: list[dict[str, Any]] = []
    best_npv = -math.inf
    for item in ordered:
        if item["npv"] > best_npv + 1e-6:
            best_npv = item["npv"]
            frontier.append({
                "label": item["label"],
                "strategy": item["strategy"],
                "bess_kwh": item["bess_kwh"],
                "pcs_kw": item["pcs_kw"],
                "capex_total": item["capex_total"],
                "npv": item["npv"],
                "irr_pct": item["irr_pct"],
                "simple_payback_years": item["simple_payback_years"],
            })
    return frontier


def _simulate_candidate_fast(
    *,
    series: dict[str, Any],
    bess_kwh: float,
    pcs_kw: float,
    strategy: str,
    tariff: dict,
    bess_params: dict[str, Any],
    charge_hours: frozenset[int],
    discharge_hours: frozenset[int],
    allow_grid_override: bool | None = None,
) -> dict[str, Any]:
    """Deterministic hourly/sub-hourly AC-coupled BESS dispatch model with cycle-cap and demand-charge tracking."""
    dt = series["dt_hours"]
    day_keys = series.get("day_keys") or list(range(len(series["hours"])))
    months = series["months"]
    hours = series["hours"]
    pv_list = series["pv_kw"]
    ld_list = series["load_kw"]
    imp_list = series["imp_rates"]
    exp_list = series["exp_rates"]
    has_load = series["has_load"]

    soc_min_f = bess_params["soc_min"]
    soc_max_f = bess_params["soc_max"]
    soc_init_f = bess_params["initial_soc"]
    rte = bess_params["round_trip_efficiency"]
    allow_grid_ch = bess_params["allow_grid_charging"] if allow_grid_override is None else allow_grid_override
    peak_limit_cfg = bess_params.get("peak_shaving_limit_kw")
    max_daily_cycles = bess_params.get("max_daily_cycles")

    eta_ch = math.sqrt(rte)
    eta_dis = math.sqrt(rte)
    e_min = bess_kwh * soc_min_f
    e_max = bess_kwh * soc_max_f
    usable_kwh = max(0.0, e_max - e_min)
    soc_kwh = min(e_max, max(e_min, bess_kwh * soc_init_f)) if bess_kwh > 0 else 0.0
    daily_cap_kwh = (usable_kwh * max_daily_cycles) if (max_daily_cycles is not None and usable_kwh > 0) else math.inf

    max_load = max(ld_list) if ld_list else 0.0
    peak_limit = peak_limit_cfg if peak_limit_cfg is not None else max(0.0, max_load - 0.85 * pcs_kw)

    dc_cfg = tariff.get("demand_charge")
    base_month_peaks = [0.0] * 13
    for m, l_kw in zip(months, ld_list):
        if l_kw > base_month_peaks[m]:
            base_month_peaks[m] = l_kw
    act_month_peaks = [0.0] * 13

    cur_day = None
    day_dis_kwh = 0.0
    pv_export_kwh = grid_import_kwh = load_kwh = self_cons_kwh = 0.0
    bat_ch_ac_kwh = bat_dis_ac_kwh = bat_dis_dc_kwh = 0.0
    grid_to_bat_kwh = grid_charge_cost = export_rev = baseline_bill = actual_bill = 0.0
    eff_pcs = pcs_kw if bess_kwh > 0 else 0.0

    for dkey, m, h, p_kw, l_kw, imp_r, exp_r in zip(day_keys, months, hours, pv_list, ld_list, imp_list, exp_list):
        if dkey != cur_day:
            cur_day = dkey
            day_dis_kwh = 0.0
        direct_pv = min(p_kw, l_kw) if has_load else 0.0
        excess_pv = max(0.0, p_kw - direct_pv)
        net_load = max(0.0, l_kw - direct_pv) if has_load else 0.0
        ch_ac_kw = dis_ac_kw = 0.0

        if eff_pcs > 0.0 and usable_kwh > 0.0:
            max_ch_by_soc = max(0.0, (e_max - soc_kwh) / (eta_ch * dt))
            max_dis_by_soc = max(0.0, (soc_kwh - e_min) * eta_dis / dt)
            max_dis_day = max(0.0, (daily_cap_kwh - day_dis_kwh) * eta_dis / dt) if math.isfinite(daily_cap_kwh) else math.inf

            if strategy == "self_consumption":
                if excess_pv > 0.0:
                    ch_ac_kw = min(excess_pv, eff_pcs, max_ch_by_soc)
                elif net_load > 0.0:
                    dis_ac_kw = min(net_load, eff_pcs, max_dis_by_soc, max_dis_day)
            elif strategy == "peak_shaving":
                if net_load > peak_limit:
                    dis_ac_kw = min(net_load - peak_limit, eff_pcs, max_dis_by_soc, max_dis_day)
                elif excess_pv > 0.0:
                    ch_ac_kw = min(excess_pv, eff_pcs, max_ch_by_soc)
                elif allow_grid_ch and has_load and net_load < peak_limit * 0.85 and (h in charge_hours or not charge_hours):
                    ch_ac_kw = min(max(0.0, peak_limit - net_load), eff_pcs, max_ch_by_soc)
            else:  # tou_arbitrage
                if h in discharge_hours and net_load > 0.0:
                    dis_ac_kw = min(net_load, eff_pcs, max_dis_by_soc, max_dis_day)
                elif h in charge_hours:
                    if allow_grid_ch and has_load:
                        grid_cap = max(0.0, base_month_peaks[m] * 0.98 - net_load) if dc_cfg is not None else eff_pcs
                        ch_ac_kw = min(min(eff_pcs, excess_pv + grid_cap), eff_pcs, max_ch_by_soc)
                    elif excess_pv > 0.0:
                        ch_ac_kw = min(excess_pv, eff_pcs, max_ch_by_soc)
                elif excess_pv > 0.0:
                    ch_ac_kw = min(excess_pv, eff_pcs, max_ch_by_soc)

            soc_kwh = min(e_max, max(e_min, soc_kwh + (ch_ac_kw * eta_ch - dis_ac_kw / eta_dis) * dt))

        dis_bat_kwh = (dis_ac_kw / eta_dis) * dt
        day_dis_kwh += dis_bat_kwh
        bat_dis_dc_kwh += dis_bat_kwh
        pv_to_bat = min(excess_pv, ch_ac_kw)
        grid_to_bat = max(0.0, ch_ac_kw - pv_to_bat)
        export_kw = max(0.0, excess_pv - pv_to_bat)
        import_kw = max(0.0, net_load - dis_ac_kw) + grid_to_bat
        if import_kw > act_month_peaks[m]:
            act_month_peaks[m] = import_kw

        e_exp, e_imp, e_ld = export_kw * dt, import_kw * dt, l_kw * dt
        if has_load:
            e_sc, b_bill, a_bill, e_rev = (direct_pv + pv_to_bat) * dt, e_ld * imp_r, e_imp * imp_r, e_exp * exp_r
        else:
            sc_ratio = tariff["self_consumption_ratio"] if (tariff["mode"] != "feed_in" and tariff["self_consumption_ratio"] is not None) else 0.0
            e_sc = e_exp * sc_ratio
            e_exp -= e_sc
            b_bill, a_bill, e_rev = e_sc * imp_r, e_imp * imp_r, e_exp * exp_r

        pv_export_kwh += e_exp
        grid_import_kwh += e_imp
        load_kwh += e_ld
        self_cons_kwh += e_sc
        bat_ch_ac_kwh += ch_ac_kw * dt
        bat_dis_ac_kwh += dis_ac_kw * dt
        grid_to_bat_kwh += grid_to_bat * dt
        grid_charge_cost += grid_to_bat * dt * imp_r
        baseline_bill += b_bill
        actual_bill += a_bill
        export_rev += e_rev

    y1_demand_savings, avg_peak_red = compute_demand_charge_savings(dc_cfg, has_load, base_month_peaks, act_month_peaks)
    y1_energy_kwh = sum(pv_list) * dt
    y1_energy_benefit = export_rev + (baseline_bill - actual_bill)
    eq_cycles = (bat_dis_dc_kwh / usable_kwh) if usable_kwh > 0 else 0.0
    sc_rate_pct = (self_cons_kwh / y1_energy_kwh * 100.0) if y1_energy_kwh > 0 else 0.0

    return {
        "year1_energy_kwh": y1_energy_kwh,
        "year1_energy_benefit": y1_energy_benefit,
        "year1_demand_savings": y1_demand_savings,
        "year1_gross_benefit": y1_energy_benefit + y1_demand_savings,
        "pv_export_kwh": round(pv_export_kwh, 2),
        "grid_import_kwh": round(grid_import_kwh, 2),
        "self_consumed_kwh": round(self_cons_kwh, 2),
        "self_consumption_pct": round(sc_rate_pct, 2),
        "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
        "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
        "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
        "grid_charge_cost": round(grid_charge_cost, 2),
        "equivalent_full_cycles": round(eq_cycles, 1),
        "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
    }


def build_accounting_breakdown(
    sim: dict[str, Any],
    fin_m: dict[str, Any],
    sim_pv: dict[str, Any],
    fin_pv: dict[str, Any],
) -> dict[str, Any]:
    """Build dual accounting payload separating PVsyst PV-only baseline vs grid-charge delta."""
    return {
        "pvsyst_native_pv_only": {
            "year1_energy_kwh": round(sim_pv["year1_energy_kwh"], 2),
            "year1_gross_benefit": fin_pv["year1_gross_benefit"],
            "year1_demand_savings": fin_pv["year1_demand_savings"],
            "npv": fin_pv["npv"],
            "irr_pct": fin_pv["irr_pct"],
            "equivalent_full_cycles": sim_pv["equivalent_full_cycles"],
            "battery_charge_kwh": sim_pv["battery_charge_kwh"],
            "battery_discharge_kwh": sim_pv["battery_discharge_kwh"],
        },
        "extended_grid_charge_delta": {
            "grid_to_bat_kwh": sim.get("grid_to_bat_kwh", 0.0),
            "grid_charge_cost": sim.get("grid_charge_cost", 0.0),
            "incremental_year1_benefit": round(fin_m["year1_gross_benefit"] - fin_pv["year1_gross_benefit"], 2),
            "incremental_year1_demand_savings": round(fin_m["year1_demand_savings"] - fin_pv["year1_demand_savings"], 2),
            "incremental_npv": round(fin_m["npv"] - fin_pv["npv"], 2),
            "incremental_cycles": round(sim["equivalent_full_cycles"] - sim_pv["equivalent_full_cycles"], 1),
        },
        "native_boundary_note": (
            "PVsyst 8.1.7 native PowerShift only supports PV-charged storage; "
            "grid-valley charging arbitrage (extended_grid_charge_delta) is modeled by Stage 1 Python dispatch."
        ),
    }

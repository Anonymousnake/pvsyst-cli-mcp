"""Fast columnar TOU rate table, calendar indexing, and Year-1 settlement helpers."""
from __future__ import annotations

from array import array
from datetime import datetime, timedelta
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_EPOCH_ORDINAL = 719163  # datetime(1970, 1, 1).toordinal()


def compile_tou_rate_table(tariff: dict) -> tuple[tuple[str, float, float], ...]:
    """Compile a 624-slot O(1) lookup table indexed by ``month * 48 + (24 if weekend else 0) + hour``."""
    mode = tariff["mode"]
    imp_def = tariff["import_tariff"]
    exp_def = tariff["feed_in_tariff"]
    if mode == "feed_in":
        entry = ("flat_export", imp_def, exp_def)
        return (entry,) * 624
    if mode == "self_consumption_flat":
        entry = ("flat", imp_def, exp_def)
        return (entry,) * 624
    if mode == "spot":
        entry = ("spot", imp_def, exp_def)
        return (entry,) * 624
    schedule = tariff["tou_schedule"]
    table: list[tuple[str, float, float]] = [("default", imp_def, exp_def)] * 624
    for m in range(1, 13):
        base_m = m * 48
        for is_wknd in (0, 1):
            base_d = base_m + (24 if is_wknd else 0)
            for h in range(24):
                for period in schedule:
                    p_months = period["months"]
                    if p_months is not None and m not in p_months:
                        continue
                    dt_mode = period["day_type"]
                    if (dt_mode == "weekday" and is_wknd) or (dt_mode == "weekend" and not is_wknd):
                        continue
                    if h in period["hours"]:
                        table[base_d + h] = (period["name"], period["import_rate"], period["export_rate"])
                        break
    return tuple(table)


def build_regular_calendar(
    start_sec: int,
    step_sec: int,
    n_rows: int,
) -> tuple[array, array, array, array]:
    """Build compact ``(months, hours, weekends, day_keys)`` arrays for regular-cadence timestamps.

    Computes calendar fields via pure integer day-stepping (converting ordinal -> Y/M/D/weekday
    only once per calendar day instead of once per timestep).
    """
    months = array("B")
    hours = array("B")
    weekends = array("B")
    day_keys = array("I")
    if n_rows <= 0:
        return months, hours, weekends, day_keys

    from_ord = datetime.fromordinal
    cur_sec = start_sec
    last_day_ord = -1
    cur_month = 1
    cur_wknd = 0

    m_app = months.append
    h_app = hours.append
    w_app = weekends.append
    d_app = day_keys.append

    for _ in range(n_rows):
        day_offset, rem = divmod(cur_sec, 86400)
        day_ord = _EPOCH_ORDINAL + day_offset
        if day_ord != last_day_ord:
            last_day_ord = day_ord
            dt_day = from_ord(day_ord)
            cur_month = dt_day.month
            cur_wknd = 1 if dt_day.weekday() >= 5 else 0
        m_app(cur_month)
        h_app(rem // 3600)
        w_app(cur_wknd)
        d_app(day_ord)
        cur_sec += step_sec
    return months, hours, weekends, day_keys


def settle_columnar_year1(
    readers: list[Any],
    tables: list[Any],
    weights: list[float],
    dt_hours: float,
    tariff: dict,
) -> dict[str, Any]:
    """Columnar fast-path Year-1 settlement equivalent to streaming ``_settle_multi_csv_year1``."""
    n_rows = tables[0].n_rows
    start_sec0 = tables[0].start_sec
    step_sec0 = tables[0].regular_step_sec if tables[0].regular_step_sec is not None else 3600

    for k in range(1, len(tables)):
        tk = tables[k]
        if tk.n_rows != n_rows:
            raise ValueError(
                "Merged result CSVs have different row counts; all portfolio CSVs must span identical timestamps"
            )
        step_k = tk.regular_step_sec if tk.regular_step_sec is not None else 3600
        if tk.start_sec != start_sec0 or (n_rows > 1 and step_k != step_sec0):
            # Locate the first mismatched row index to preserve the exact diagnostic error message.
            for row_idx in range(n_rows):
                s0 = start_sec0 + row_idx * step_sec0
                sk = tk.start_sec + row_idx * step_k
                if s0 != sk or abs((step_k / 3600.0) - dt_hours) > 1e-6:
                    dt0 = datetime(1970, 1, 1) + timedelta(seconds=s0)
                    dtk = datetime(1970, 1, 1) + timedelta(seconds=sk)
                    raise ValueError(
                        f"Merged result CSV {readers[k].csv_path.name} timestamp mismatch at row {row_idx + 1}: "
                        f"expected {dt0.isoformat()} (dt={dt_hours:g}h), got {dtk.isoformat()} (dt={step_k / 3600.0:g}h)"
                    )

    rate_table = compile_tou_rate_table(tariff)
    months, hours, weekends, _ = build_regular_calendar(start_sec0, step_sec0, n_rows)

    _isfinite = math.isfinite
    tar_mode = tariff["mode"]
    tar_sc_ratio = tariff["self_consumption_ratio"] if (tar_mode != "feed_in" and tariff["self_consumption_ratio"]) else 0.0

    # Pre-resolve column arrays and scales per reader.
    per_reader: list[dict[str, Any]] = []
    has_load_any = False
    has_storage_any = False
    has_bdis_any = False
    has_storage_missing_bdis = False
    any_uninferable_load = False
    for r, tbl, w in zip(readers, tables, weights):
        idx = r.idx
        export_col = "EToGrid" if "EToGrid" in idx else "E_Grid"
        has_load = "E_User" in idx
        has_import = "EFrGrid" in idx
        has_solar = "E_Solar" in idx
        has_signed_net = "E_Grid" in idx
        has_bch = "EBatCh" in idx
        has_bdis = "EBatDis" in idx
        has_storage = has_bch or has_bdis
        if has_load:
            has_load_any = True
        if has_storage:
            has_storage_any = True
            if not has_bdis:
                has_storage_missing_bdis = True
        if has_bdis:
            has_bdis_any = True
        if has_load and not has_import and not has_solar and not has_signed_net:
            any_uninferable_load = True

        exp_scale = r.col_kwh_scale(export_col, dt_hours)
        imp_scale = r.col_kwh_scale("EFrGrid", dt_hours) if has_import else 0.0
        egrid_scale = exp_scale if export_col == "E_Grid" else (r.col_kwh_scale("E_Grid", dt_hours) if has_signed_net else 0.0)
        user_scale = r.col_kwh_scale("E_User", dt_hours) if has_load else 0.0
        # Only eagerly require E_Solar unit if it will definitely be read (has_load and not has_import).
        solar_scale = r.col_kwh_scale("E_Solar", dt_hours) if (has_load and has_solar and not has_import) else None
        bch_scale = r.col_kwh_scale("EBatCh", dt_hours) if has_bch else 0.0
        bdis_scale = r.col_kwh_scale("EBatDis", dt_hours) if has_bdis else 0.0

        per_reader.append({
            "reader": r,
            "w": w,
            "export_col": export_col,
            "same_exp_egrid": export_col == "E_Grid",
            "has_load": has_load,
            "has_import": has_import,
            "has_solar": has_solar,
            "has_signed_net": has_signed_net,
            "has_storage": has_storage,
            "has_bch": has_bch,
            "has_bdis": has_bdis,
            "exp_arr": tbl.column(export_col),
            "exp_scale": exp_scale,
            "imp_arr": tbl.column("EFrGrid") if has_import else None,
            "imp_scale": imp_scale,
            "egrid_arr": tbl.column("E_Grid") if has_signed_net else None,
            "egrid_scale": egrid_scale,
            "user_arr": tbl.column("E_User") if has_load else None,
            "user_scale": user_scale,
            "solar_arr": tbl.column("E_Solar") if has_solar else None,
            "solar_scale": solar_scale,
            "bch_arr": tbl.column("EBatCh") if has_bch else None,
            "bch_scale": bch_scale,
            "bdis_arr": tbl.column("EBatDis") if has_bdis else None,
            "bdis_scale": bdis_scale,
        })

    # Flat per-month (1..12) and per-hour (0..23) accumulators to avoid nested dict lookups.
    m_e_grid = [0.0] * 13
    m_e_user = [0.0] * 13
    m_e_from_grid = [0.0] * 13
    m_e_bat_ch = [0.0] * 13
    m_e_bat_dis = [0.0] * 13
    m_export_rev = [0.0] * 13
    m_baseline_bill = [0.0] * 13
    m_import_cost = [0.0] * 13
    m_self_cons = [0.0] * 13
    m_base_peak = [0.0] * 13
    m_act_peak = [0.0] * 13
    m_uninferable = [False] * 13
    m_verified_load = [False] * 13

    h_count = [0] * 24
    h_e_grid = [0.0] * 24
    h_e_user = [0.0] * 24
    h_e_from_grid = [0.0] * 24
    h_e_bat_ch = [0.0] * 24
    h_e_bat_dis = [0.0] * 24
    h_imp_rate_sum = [0.0] * 24
    h_exp_rate_sum = [0.0] * 24

    tou_breakdown: dict[str, list[float]] = {}
    # [import_rate, export_rate, hours, export_kwh, import_kwh, self_consumed_kwh, bat_ch, bat_dis, export_rev, avoided]

    tot_pv_exp = tot_gross_exp = tot_net_grid = tot_night_aux = 0.0
    tot_grid_imp = tot_load = tot_self_cons = tot_bat_ch = tot_bat_dis = 0.0
    tot_export_rev = tot_base_bill = tot_act_bill = tot_avoided = 0.0
    missing_data_cells: dict[str, int] = {}

    inv_dt = (1.0 / dt_hours) if dt_hours > 0 else 0.0
    n_readers = len(per_reader)

    # Single-reader fast specialization (handles 98% of calls without inner list loop).
    if n_readers == 1:
        pr = per_reader[0]
        rust_mod = get_rust_core()
        if rust_mod is not None and hasattr(rust_mod, "settle_columnar_single_rs"):
            period_key_to_id: dict[tuple[str, float, float], int] = {}
            period_meta: list[tuple[str, float, float]] = []
            rate_period_ids: list[int] = []
            for p_name, imp_r, exp_r in rate_table:
                key = (p_name, imp_r, exp_r)
                pid = period_key_to_id.get(key)
                if pid is None:
                    pid = len(period_meta)
                    period_key_to_id[key] = pid
                    period_meta.append(key)
                rate_period_ids.append(pid)

            def _to_f64_bytes(arr_obj: Any) -> bytes | None:
                if arr_obj is None:
                    return None
                return arr_obj.tobytes() if hasattr(arr_obj, "tobytes") else memoryview(arr_obj).tobytes()

            rs_out = rust_mod.settle_columnar_single_rs(
                n_rows,
                start_sec0,
                step_sec0,
                dt_hours,
                float(pr["w"]),
                float(tar_sc_ratio),
                rate_period_ids,
                [m_rec[1] for m_rec in period_meta],
                [m_rec[2] for m_rec in period_meta],
                _to_f64_bytes(pr["exp_arr"]),
                float(pr["exp_scale"]),
                bool(pr["same_exp_egrid"]),
                _to_f64_bytes(pr["imp_arr"]),
                float(pr["imp_scale"]),
                _to_f64_bytes(pr["egrid_arr"]),
                float(pr["egrid_scale"]),
                _to_f64_bytes(pr["user_arr"]),
                float(pr["user_scale"]),
                _to_f64_bytes(pr["solar_arr"]),
                float(pr["solar_scale"]) if pr["solar_scale"] is not None else None,
                _to_f64_bytes(pr["bch_arr"]),
                float(pr["bch_scale"]),
                _to_f64_bytes(pr["bdis_arr"]),
                float(pr["bdis_scale"]),
                bool(pr["has_storage"]),
            )
            if rs_out is not None:
                tou_dict_rs: dict[str, dict[str, float]] = {}
                for pid, acc in rs_out["period_rows"]:
                    p_name, imp_r, exp_r = period_meta[pid]
                    existing = tou_dict_rs.get(p_name)
                    if existing is None:
                        tou_dict_rs[p_name] = {
                            "import_rate": imp_r,
                            "export_rate": exp_r,
                            "hours": acc[0],
                            "export_kwh": acc[1],
                            "import_kwh": acc[2],
                            "self_consumed_kwh": acc[3],
                            "battery_charge_kwh": acc[4],
                            "battery_discharge_kwh": acc[5],
                            "export_revenue": acc[6],
                            "avoided_import_savings": acc[7],
                        }
                    else:
                        existing["hours"] += acc[0]
                        existing["export_kwh"] += acc[1]
                        existing["import_kwh"] += acc[2]
                        existing["self_consumed_kwh"] += acc[3]
                        existing["battery_charge_kwh"] += acc[4]
                        existing["battery_discharge_kwh"] += acc[5]
                        existing["export_revenue"] += acc[6]
                        existing["avoided_import_savings"] += acc[7]

                miss_c = rs_out["missing_counts"]
                miss_dict: dict[str, int] = {}
                for col_label, cnt in (
                    (pr["export_col"], miss_c[0]),
                    ("EFrGrid", miss_c[1]),
                    ("E_Grid", miss_c[2]),
                    ("E_User", miss_c[3]),
                    ("E_Solar", miss_c[4]),
                    ("EBatCh", miss_c[5]),
                    ("EBatDis", miss_c[6]),
                ):
                    if cnt > 0:
                        miss_dict[col_label] = int(cnt)

                tots = rs_out["totals"]
                return {
                    "monthly": {
                        m: {
                            "e_grid": rs_out["m_e_grid"][m],
                            "e_user": rs_out["m_e_user"][m],
                            "e_from_grid": rs_out["m_e_from_grid"][m],
                            "e_bat_ch": rs_out["m_e_bat_ch"][m],
                            "e_bat_dis": rs_out["m_e_bat_dis"][m],
                            "export_rev": rs_out["m_export_rev"][m],
                            "baseline_bill": rs_out["m_baseline_bill"][m],
                            "import_cost": rs_out["m_import_cost"][m],
                            "self_cons": rs_out["m_self_cons"][m],
                            "baseline_peak_kw": rs_out["m_base_peak"][m],
                            "actual_peak_kw": rs_out["m_act_peak"][m],
                        }
                        for m in range(1, 13)
                    },
                    "hourly_prof": {
                        h: {
                            "count": int(rs_out["h_count"][h]),
                            "e_grid": rs_out["h_e_grid"][h],
                            "e_user": rs_out["h_e_user"][h],
                            "e_from_grid": rs_out["h_e_from_grid"][h],
                            "e_bat_ch": rs_out["h_e_bat_ch"][h],
                            "e_bat_dis": rs_out["h_e_bat_dis"][h],
                            "import_rate_sum": rs_out["h_imp_rate_sum"][h],
                            "export_rate_sum": rs_out["h_exp_rate_sum"][h],
                        }
                        for h in range(24)
                    },
                    "tou_breakdown": tou_dict_rs,
                    "totals": {
                        "pv_export_kwh": tots[0],
                        "gross_export_kwh": tots[1],
                        "net_grid_energy_kwh": tots[2],
                        "night_auxiliary_import_kwh": tots[3],
                        "grid_import_kwh": tots[4],
                        "load_kwh": tots[5],
                        "self_consumed_kwh": tots[6],
                        "battery_charge_kwh": tots[7],
                        "battery_discharge_kwh": tots[8],
                        "export_revenue": tots[9],
                        "baseline_grid_bill": tots[10],
                        "actual_grid_bill": tots[11],
                        "avoided_import_savings": tots[12],
                    },
                    "has_load": has_load_any,
                    "has_storage": has_storage_any,
                    "has_battery_discharge": has_bdis_any and not has_storage_missing_bdis,
                    "any_uninferable_load": bool(rs_out["any_uninferable_load"]),
                    "month_uninferable": {m: bool(rs_out["m_uninferable"][m]) for m in range(1, 13)},
                    "month_verified_load": {m: bool(rs_out["m_verified_load"][m]) for m in range(1, 13)},
                    "missing_data_cells": miss_dict,
                }

        w = pr["w"]
        export_col = pr["export_col"]
        same_exp_egrid = pr["same_exp_egrid"]
        has_load = pr["has_load"]
        has_import = pr["has_import"]
        has_solar = pr["has_solar"]
        has_signed_net = pr["has_signed_net"]
        has_storage = pr["has_storage"]
        has_bch = pr["has_bch"]
        has_bdis = pr["has_bdis"]
        exp_arr = pr["exp_arr"]
        exp_scale = pr["exp_scale"]
        imp_arr = pr["imp_arr"]
        imp_scale = pr["imp_scale"]
        egrid_arr = pr["egrid_arr"]
        egrid_scale = pr["egrid_scale"]
        user_arr = pr["user_arr"]
        user_scale = pr["user_scale"]
        solar_arr = pr["solar_arr"]
        solar_scale = pr["solar_scale"]
        bch_arr = pr["bch_arr"]
        bch_scale = pr["bch_scale"]
        bdis_arr = pr["bdis_arr"]
        bdis_scale = pr["bdis_scale"]
        reader_0 = pr["reader"]

        for i in range(n_rows):
            m = months[i]
            h = hours[i]
            p_name, imp_rate, exp_rate = rate_table[m * 48 + (24 if weekends[i] else 0) + h]

            raw_v = exp_arr[i]
            if _isfinite(raw_v):
                raw_eg = raw_v * exp_scale
            else:
                missing_data_cells[export_col] = missing_data_cells.get(export_col, 0) + 1
                raw_eg = 0.0

            if has_import:
                v_imp = imp_arr[i]
                if _isfinite(v_imp):
                    imp_opt = v_imp * imp_scale
                    e_fr_k = imp_opt if imp_opt > 0.0 else 0.0
                else:
                    missing_data_cells["EFrGrid"] = missing_data_cells.get("EFrGrid", 0) + 1
                    imp_opt = None
                    e_fr_k = 0.0
            else:
                imp_opt = None
                e_fr_k = 0.0

            if same_exp_egrid:
                egrid_opt = raw_eg if _isfinite(raw_v) else None
                e_grid_k = raw_eg
            elif has_signed_net:
                v_eg = egrid_arr[i]
                if _isfinite(v_eg):
                    egrid_opt = v_eg * egrid_scale
                    e_grid_k = egrid_opt
                else:
                    missing_data_cells["E_Grid"] = missing_data_cells.get("E_Grid", 0) + 1
                    egrid_opt = None
                    e_grid_k = 0.0
            else:
                egrid_opt = None
                e_grid_k = raw_eg

            pos_raw_eg = raw_eg if raw_eg > 0.0 else 0.0
            if has_import and (e_fr_k > 0.0 or not has_signed_net):
                signed_eg = pos_raw_eg - e_fr_k
            elif has_signed_net:
                signed_eg = e_grid_k
            else:
                signed_eg = raw_eg

            e_exp = w * pos_raw_eg
            gross_exp = e_exp
            net_grid = w * signed_eg
            night_aux = 0.0
            self_cons = 0.0
            inferred_self_cons = 0.0
            billable_load = 0.0
            e_imp = 0.0

            if has_load:
                v_u = user_arr[i]
                if _isfinite(v_u):
                    eu = v_u * user_scale
                    e_user_k = eu if eu > 0.0 else 0.0
                else:
                    missing_data_cells["E_User"] = missing_data_cells.get("E_User", 0) + 1
                    e_user_k = 0.0
                e_user = w * e_user_k

                if has_solar and not has_import:
                    v_sol = solar_arr[i]
                    if not _isfinite(v_sol):
                        missing_data_cells["E_Solar"] = missing_data_cells.get("E_Solar", 0) + 1
                        sol_opt = None
                    else:
                        sol_opt = v_sol * solar_scale
                else:
                    sol_opt = None

                if has_import and imp_opt is not None:
                    e_imp_k = imp_opt if imp_opt > 0.0 else 0.0
                    sc_diff = e_user_k - e_imp_k
                    e_sc_k = sc_diff if sc_diff > 0.0 else 0.0
                    step_ok = True
                elif has_solar:
                    if has_import:
                        if solar_scale is None:
                            solar_scale = reader_0.col_kwh_scale("E_Solar", dt_hours)
                        v_sol = solar_arr[i]
                        sol_opt = (v_sol * solar_scale) if _isfinite(v_sol) else None
                    if sol_opt is not None:
                        s_pos = sol_opt if sol_opt > 0.0 else 0.0
                        imp_diff = e_user_k - s_pos
                        e_imp_k = imp_diff if imp_diff > 0.0 else 0.0
                        sc_diff = e_user_k - e_imp_k
                        e_sc_k = sc_diff if sc_diff > 0.0 else 0.0
                        step_ok = True
                    elif has_signed_net and egrid_opt is not None:
                        e_imp_k = -egrid_opt if egrid_opt < 0.0 else 0.0
                        sc_diff = e_user_k - e_imp_k
                        e_sc_k = sc_diff if sc_diff > 0.0 else 0.0
                        step_ok = True
                    else:
                        e_imp_k = e_sc_k = 0.0
                        step_ok = False
                elif has_signed_net and egrid_opt is not None:
                    e_imp_k = -egrid_opt if egrid_opt < 0.0 else 0.0
                    sc_diff = e_user_k - e_imp_k
                    e_sc_k = sc_diff if sc_diff > 0.0 else 0.0
                    step_ok = True
                else:
                    e_imp_k = e_sc_k = 0.0
                    step_ok = False

                if step_ok:
                    self_cons = w * e_sc_k
                    e_imp = w * e_imp_k
                    billable_load = e_user
                    m_verified_load[m] = True
                else:
                    any_uninferable_load = True
                    m_uninferable[m] = True
            else:
                e_user = 0.0
                aux_k = e_fr_k if has_import else (-signed_eg if signed_eg < 0.0 else 0.0)
                e_imp = w * aux_k
                if not has_storage and ((has_signed_net and signed_eg < 0.0) or (has_import and raw_eg <= 0.0)):
                    night_aux = e_imp
                if tar_sc_ratio:
                    inferred = e_exp * tar_sc_ratio
                    inferred_self_cons = inferred
                    self_cons = inferred
                    e_exp -= inferred

            if has_bch:
                v_bc = bch_arr[i]
                if _isfinite(v_bc):
                    bc = v_bc * bch_scale
                    e_bat_ch = w * (bc if bc > 0.0 else 0.0)
                else:
                    missing_data_cells["EBatCh"] = missing_data_cells.get("EBatCh", 0) + 1
                    e_bat_ch = 0.0
            else:
                e_bat_ch = 0.0

            if has_bdis:
                v_bd = bdis_arr[i]
                if _isfinite(v_bd):
                    bd = v_bd * bdis_scale
                    e_bat_dis = w * (bd if bd > 0.0 else 0.0)
                else:
                    missing_data_cells["EBatDis"] = missing_data_cells.get("EBatDis", 0) + 1
                    e_bat_dis = 0.0
            else:
                e_bat_dis = 0.0

            baseline_bill = (billable_load + inferred_self_cons) * imp_rate
            import_cost = e_imp * imp_rate
            export_rev = e_exp * exp_rate
            avoided = baseline_bill - import_cost

            tot_pv_exp += e_exp
            tot_gross_exp += gross_exp
            tot_net_grid += net_grid
            tot_night_aux += night_aux
            tot_grid_imp += e_imp
            tot_load += e_user
            tot_self_cons += self_cons
            tot_bat_ch += e_bat_ch
            tot_bat_dis += e_bat_dis
            tot_export_rev += export_rev
            tot_base_bill += baseline_bill
            tot_act_bill += import_cost
            tot_avoided += avoided

            tb = tou_breakdown.get(p_name)
            if tb is None:
                tou_breakdown[p_name] = [
                    imp_rate, exp_rate, dt_hours, e_exp, e_imp, self_cons, e_bat_ch, e_bat_dis, export_rev, avoided,
                ]
            else:
                tb[2] += dt_hours
                tb[3] += e_exp
                tb[4] += e_imp
                tb[5] += self_cons
                tb[6] += e_bat_ch
                tb[7] += e_bat_dis
                tb[8] += export_rev
                tb[9] += avoided

            pv_util = e_exp + self_cons
            m_e_grid[m] += pv_util
            m_e_user[m] += e_user
            m_e_from_grid[m] += e_imp
            m_e_bat_ch[m] += e_bat_ch
            m_e_bat_dis[m] += e_bat_dis
            m_export_rev[m] += export_rev
            m_baseline_bill[m] += baseline_bill
            m_import_cost[m] += import_cost
            m_self_cons[m] += self_cons
            if inv_dt > 0.0:
                u_kw = e_user * inv_dt
                i_kw = e_imp * inv_dt
                if u_kw > m_base_peak[m]:
                    m_base_peak[m] = u_kw
                if i_kw > m_act_peak[m]:
                    m_act_peak[m] = i_kw

            h_count[h] += 1
            h_e_grid[h] += pv_util * inv_dt
            h_e_user[h] += e_user * inv_dt
            h_e_from_grid[h] += e_imp * inv_dt
            h_e_bat_ch[h] += e_bat_ch * inv_dt
            h_e_bat_dis[h] += e_bat_dis * inv_dt
            h_imp_rate_sum[h] += imp_rate
            h_exp_rate_sum[h] += exp_rate
    else:
        for i in range(n_rows):
            m = months[i]
            h = hours[i]
            p_name, imp_rate, exp_rate = rate_table[m * 48 + (24 if weekends[i] else 0) + h]
            self_cons = inferred_self_cons = e_exp = gross_exp = net_grid = night_aux = 0.0
            e_user = billable_load = e_imp = e_bat_ch = e_bat_dis = 0.0
            for pr in per_reader:
                w = pr["w"]
                export_col = pr["export_col"]
                raw_v = pr["exp_arr"][i]
                if _isfinite(raw_v):
                    raw_eg = raw_v * pr["exp_scale"]
                else:
                    missing_data_cells[export_col] = missing_data_cells.get(export_col, 0) + 1
                    raw_eg = 0.0
                if pr["has_import"]:
                    v_imp = pr["imp_arr"][i]
                    if _isfinite(v_imp):
                        imp_opt = v_imp * pr["imp_scale"]
                        e_fr_k = imp_opt if imp_opt > 0.0 else 0.0
                    else:
                        missing_data_cells["EFrGrid"] = missing_data_cells.get("EFrGrid", 0) + 1
                        imp_opt = None
                        e_fr_k = 0.0
                else:
                    imp_opt = None
                    e_fr_k = 0.0
                if pr["same_exp_egrid"]:
                    egrid_opt = raw_eg if _isfinite(raw_v) else None
                    e_grid_k = raw_eg
                elif pr["has_signed_net"]:
                    v_eg = pr["egrid_arr"][i]
                    if _isfinite(v_eg):
                        egrid_opt = v_eg * pr["egrid_scale"]
                        e_grid_k = egrid_opt
                    else:
                        missing_data_cells["E_Grid"] = missing_data_cells.get("E_Grid", 0) + 1
                        egrid_opt = None
                        e_grid_k = 0.0
                else:
                    egrid_opt = None
                    e_grid_k = raw_eg
                pos_raw_eg = raw_eg if raw_eg > 0.0 else 0.0
                if pr["has_import"] and (e_fr_k > 0.0 or not pr["has_signed_net"]):
                    signed_eg = pos_raw_eg - e_fr_k
                elif pr["has_signed_net"]:
                    signed_eg = e_grid_k
                else:
                    signed_eg = raw_eg
                e_exp += w * pos_raw_eg
                gross_exp += w * pos_raw_eg
                net_grid += w * signed_eg
                if pr["has_load"]:
                    v_u = pr["user_arr"][i]
                    if _isfinite(v_u):
                        eu = v_u * pr["user_scale"]
                        e_user_k = eu if eu > 0.0 else 0.0
                    else:
                        missing_data_cells["E_User"] = missing_data_cells.get("E_User", 0) + 1
                        e_user_k = 0.0
                    e_user += w * e_user_k
                    sol_opt = None
                    if pr["has_solar"] and not pr["has_import"]:
                        v_sol = pr["solar_arr"][i]
                        if not _isfinite(v_sol):
                            missing_data_cells["E_Solar"] = missing_data_cells.get("E_Solar", 0) + 1
                        else:
                            sol_opt = v_sol * pr["solar_scale"]
                    if pr["has_import"] and imp_opt is not None:
                        e_imp_k = imp_opt if imp_opt > 0.0 else 0.0
                        e_sc_k = max(0.0, e_user_k - e_imp_k)
                        step_ok = True
                    elif pr["has_solar"]:
                        if pr["has_import"]:
                            if pr["solar_scale"] is None:
                                pr["solar_scale"] = pr["reader"].col_kwh_scale("E_Solar", dt_hours)
                            v_sol = pr["solar_arr"][i]
                            sol_opt = (v_sol * pr["solar_scale"]) if _isfinite(v_sol) else None
                        if sol_opt is not None:
                            e_imp_k = max(0.0, e_user_k - max(0.0, sol_opt))
                            e_sc_k = max(0.0, e_user_k - e_imp_k)
                            step_ok = True
                        elif pr["has_signed_net"] and egrid_opt is not None:
                            e_imp_k = max(0.0, -egrid_opt)
                            e_sc_k = max(0.0, e_user_k - e_imp_k)
                            step_ok = True
                        else:
                            e_imp_k = e_sc_k = 0.0
                            step_ok = False
                    elif pr["has_signed_net"] and egrid_opt is not None:
                        e_imp_k = max(0.0, -egrid_opt)
                        e_sc_k = max(0.0, e_user_k - e_imp_k)
                        step_ok = True
                    else:
                        e_imp_k = e_sc_k = 0.0
                        step_ok = False
                    if step_ok:
                        self_cons += w * e_sc_k
                        e_imp += w * e_imp_k
                        billable_load += w * e_user_k
                        m_verified_load[m] = True
                    else:
                        any_uninferable_load = True
                        m_uninferable[m] = True
                else:
                    aux_k = e_fr_k if pr["has_import"] else (-signed_eg if signed_eg < 0.0 else 0.0)
                    e_imp += w * aux_k
                    if not pr["has_storage"] and ((pr["has_signed_net"] and signed_eg < 0.0) or (pr["has_import"] and raw_eg <= 0.0)):
                        night_aux += w * aux_k
                    if tar_sc_ratio:
                        inferred = w * pos_raw_eg * tar_sc_ratio
                        inferred_self_cons += inferred
                        self_cons += inferred
                        e_exp -= inferred
                if pr["has_bch"]:
                    v_bc = pr["bch_arr"][i]
                    if _isfinite(v_bc):
                        e_bat_ch += w * max(0.0, v_bc * pr["bch_scale"])
                    else:
                        missing_data_cells["EBatCh"] = missing_data_cells.get("EBatCh", 0) + 1
                if pr["has_bdis"]:
                    v_bd = pr["bdis_arr"][i]
                    if _isfinite(v_bd):
                        e_bat_dis += w * max(0.0, v_bd * pr["bdis_scale"])
                    else:
                        missing_data_cells["EBatDis"] = missing_data_cells.get("EBatDis", 0) + 1

            baseline_bill = (billable_load + inferred_self_cons) * imp_rate
            import_cost = e_imp * imp_rate
            export_rev = e_exp * exp_rate
            avoided = baseline_bill - import_cost

            tot_pv_exp += e_exp
            tot_gross_exp += gross_exp
            tot_net_grid += net_grid
            tot_night_aux += night_aux
            tot_grid_imp += e_imp
            tot_load += e_user
            tot_self_cons += self_cons
            tot_bat_ch += e_bat_ch
            tot_bat_dis += e_bat_dis
            tot_export_rev += export_rev
            tot_base_bill += baseline_bill
            tot_act_bill += import_cost
            tot_avoided += avoided

            tb = tou_breakdown.get(p_name)
            if tb is None:
                tou_breakdown[p_name] = [
                    imp_rate, exp_rate, dt_hours, e_exp, e_imp, self_cons, e_bat_ch, e_bat_dis, export_rev, avoided,
                ]
            else:
                tb[2] += dt_hours
                tb[3] += e_exp
                tb[4] += e_imp
                tb[5] += self_cons
                tb[6] += e_bat_ch
                tb[7] += e_bat_dis
                tb[8] += export_rev
                tb[9] += avoided

            pv_util = e_exp + self_cons
            m_e_grid[m] += pv_util
            m_e_user[m] += e_user
            m_e_from_grid[m] += e_imp
            m_e_bat_ch[m] += e_bat_ch
            m_e_bat_dis[m] += e_bat_dis
            m_export_rev[m] += export_rev
            m_baseline_bill[m] += baseline_bill
            m_import_cost[m] += import_cost
            m_self_cons[m] += self_cons
            if inv_dt > 0.0:
                u_kw = e_user * inv_dt
                i_kw = e_imp * inv_dt
                if u_kw > m_base_peak[m]:
                    m_base_peak[m] = u_kw
                if i_kw > m_act_peak[m]:
                    m_act_peak[m] = i_kw

            h_count[h] += 1
            h_e_grid[h] += pv_util * inv_dt
            h_e_user[h] += e_user * inv_dt
            h_e_from_grid[h] += e_imp * inv_dt
            h_e_bat_ch[h] += e_bat_ch * inv_dt
            h_e_bat_dis[h] += e_bat_dis * inv_dt
            h_imp_rate_sum[h] += imp_rate
            h_exp_rate_sum[h] += exp_rate

    monthly = {
        m: {
            "e_grid": m_e_grid[m],
            "e_user": m_e_user[m],
            "e_from_grid": m_e_from_grid[m],
            "e_bat_ch": m_e_bat_ch[m],
            "e_bat_dis": m_e_bat_dis[m],
            "export_rev": m_export_rev[m],
            "baseline_bill": m_baseline_bill[m],
            "import_cost": m_import_cost[m],
            "self_cons": m_self_cons[m],
            "baseline_peak_kw": m_base_peak[m],
            "actual_peak_kw": m_act_peak[m],
        }
        for m in range(1, 13)
    }
    hourly_prof = {
        h: {
            "count": h_count[h],
            "e_grid": h_e_grid[h],
            "e_user": h_e_user[h],
            "e_from_grid": h_e_from_grid[h],
            "e_bat_ch": h_e_bat_ch[h],
            "e_bat_dis": h_e_bat_dis[h],
            "import_rate_sum": h_imp_rate_sum[h],
            "export_rate_sum": h_exp_rate_sum[h],
        }
        for h in range(24)
    }
    tou_dict = {
        name: {
            "import_rate": rec[0],
            "export_rate": rec[1],
            "hours": rec[2],
            "export_kwh": rec[3],
            "import_kwh": rec[4],
            "self_consumed_kwh": rec[5],
            "battery_charge_kwh": rec[6],
            "battery_discharge_kwh": rec[7],
            "export_revenue": rec[8],
            "avoided_import_savings": rec[9],
        }
        for name, rec in tou_breakdown.items()
    }
    totals = {
        "pv_export_kwh": tot_pv_exp,
        "gross_export_kwh": tot_gross_exp,
        "net_grid_energy_kwh": tot_net_grid,
        "night_auxiliary_import_kwh": tot_night_aux,
        "grid_import_kwh": tot_grid_imp,
        "load_kwh": tot_load,
        "self_consumed_kwh": tot_self_cons,
        "battery_charge_kwh": tot_bat_ch,
        "battery_discharge_kwh": tot_bat_dis,
        "export_revenue": tot_export_rev,
        "baseline_grid_bill": tot_base_bill,
        "actual_grid_bill": tot_act_bill,
        "avoided_import_savings": tot_avoided,
    }
    return {
        "monthly": monthly,
        "hourly_prof": hourly_prof,
        "tou_breakdown": tou_dict,
        "totals": totals,
        "has_load": has_load_any,
        "has_storage": has_storage_any,
        "has_battery_discharge": has_bdis_any and not has_storage_missing_bdis,
        "any_uninferable_load": any_uninferable_load,
        "month_uninferable": {m: m_uninferable[m] for m in range(1, 13)},
        "month_verified_load": {m: m_verified_load[m] for m in range(1, 13)},
        "missing_data_cells": missing_data_cells,
    }

"""Advanced Pareto multi-objective optimization & bankable TMY synthesis hooks for feasibility studies (v0.41.0)."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto.results import IRRAD_UNIT_KIND, RegularResultCsv
from pvsyst_auto.weather._tmy_stow import synthesize_bankable_tmy
from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto

_ALLOWED_TMY_KEYS = frozenset({
    "years", "months", "days", "hours", "ghi", "dhi", "tamb", "wind_vel",
    "weights", "smooth_hours", "smooth_wind", "air_density_kg_m3", "include_series",
})

_ALLOWED_PARETO_KEYS = frozenset({
    "enabled", "candidates", "architectures", "tilt_deg", "azimuth_deg",
    "gcr_values", "dc_ac_ratios", "bess_hours_values", "bess_power_ratio",
    "latitude_deg", "longitude_deg", "time_zone_hours", "usable_site_area_m2",
    "allow_clear_sky_fallback",
    "ghi", "dhi", "tamb", "wind_vel", "tariff_hourly", "flat_tariff_per_kwh",
    "module_eff", "bifaciality", "albedo", "dc_loss_frac", "inv_eff", "gamma_p_per_c",
    "max_dc_kw", "grid_export_limit_kw", "v_stow_enter_ms", "v_stow_exit_ms",
    "bess_capex_per_kwh", "bess_capex_per_kw", "bess_opex_per_kwh_yr", "bess_rte",
    "bess_augment_year", "bess_augment_frac", "fixed_capex", "project_life_years",
    "discount_rate_pct", "deg_y1_pct", "deg_annual_pct", "opex_escalation_pct",
    "cit_rate_pct", "top_k",
})


def _resample_subhourly_to_hourly(vals: list[float], dt_h: float) -> list[float]:
    if abs(dt_h - 1.0) <= 1e-6:
        return vals
    if dt_h <= 0.0 or dt_h > 1.0:
        raise ValueError(f"Unsupported SFI weather cadence dt_hours={dt_h} for hourly Pareto optimization")
    steps_per_hr = round(1.0 / dt_h)
    if steps_per_hr < 1 or abs(steps_per_hr * dt_h - 1.0) > 1e-4:
        raise ValueError(f"Non-integral sub-hourly SFI cadence dt_hours={dt_h} cannot be resampled cleanly to hourly")
    n_hrs = len(vals) // steps_per_hr
    if n_hrs == 0 or n_hrs * steps_per_hr != len(vals):
        raise ValueError("Sub-hourly SFI weather length is not aligned to whole hours")
    inv_k = 1.0 / steps_per_hr
    return [sum(vals[h * steps_per_hr : (h + 1) * steps_per_hr]) * inv_k for h in range(n_hrs)]


def extract_meteo_from_sfi_csv(csv_path: Path) -> dict[str, list[float]] | None:
    """Extract aligned hourly GHI (W/m2), DHI (W/m2), Tamb (C), and WindVel (m/s) from a PVsyst SFI CSV."""
    if not csv_path.is_file():
        return None
    parsed = RegularResultCsv(csv_path)

    def _to_wm2(v: float, info: tuple[float, bool], dt_h: float) -> float:
        sc, is_p = info
        return max(0.0, v * (sc * 1000.0) / (1.0 if is_p else dt_h))

    col_res = parsed.load_columnar()
    ghi: list[float] = []
    dhi: list[float] = []
    tamb: list[float] = []
    wind: list[float] = []
    cadence_h = 1.0
    if col_res is not None:
        table, dt_h = col_res
        cadence_h = dt_h
        cols = set(parsed.idx)
        ghi_c = next((c for c in ("GlobHor", "GHI") if c in cols), None)
        dhi_c = next((c for c in ("DiffHor", "DHI") if c in cols), None)
        tamb_c = next((c for c in ("T_Amb", "Tamb", "TAmb") if c in cols), None)
        wind_c = next((c for c in ("WindVel", "WVel") if c in cols), None)
        if not (ghi_c and dhi_c and tamb_c):
            return None
        ghi_info = IRRAD_UNIT_KIND.get(parsed.units.get(ghi_c, "W/m2"))
        dhi_info = IRRAD_UNIT_KIND.get(parsed.units.get(dhi_c, "W/m2"))
        if ghi_info is None or dhi_info is None:
            return None
        gv_col, dv_col, tv_col = table.column(ghi_c), table.column(dhi_c), table.column(tamb_c)
        wv_col = table.column(wind_c) if wind_c else None
        if gv_col is None or dv_col is None or tv_col is None:
            return None
        for i in range(table.n_rows):
            gv, dv, tv = gv_col[i], dv_col[i], tv_col[i]
            wv = wv_col[i] if wv_col is not None else None
            ghi.append(_to_wm2(float(gv), ghi_info, dt_h) if (gv is not None and math.isfinite(float(gv))) else 0.0)
            dhi.append(_to_wm2(float(dv), dhi_info, dt_h) if (dv is not None and math.isfinite(float(dv))) else 0.0)
            tamb.append(float(tv) if (tv is not None and math.isfinite(float(tv))) else 20.0)
            wind.append(max(0.0, float(wv)) if (wv is not None and math.isfinite(float(wv))) else 3.5)
    else:
        ghi_c = dhi_c = tamb_c = wind_c = None
        ghi_info = dhi_info = None
        for _stamp, row, dt_h in parsed.iter_rows():
            if ghi_c is None:
                cadence_h = dt_h
                cols = set(parsed.idx)
                ghi_c = next((c for c in ("GlobHor", "GHI") if c in cols), None)
                dhi_c = next((c for c in ("DiffHor", "DHI") if c in cols), None)
                tamb_c = next((c for c in ("T_Amb", "Tamb", "TAmb") if c in cols), None)
                wind_c = next((c for c in ("WindVel", "WVel") if c in cols), None)
                if not (ghi_c and dhi_c and tamb_c):
                    return None
                ghi_info = IRRAD_UNIT_KIND.get(parsed.units.get(ghi_c, "W/m2"))
                dhi_info = IRRAD_UNIT_KIND.get(parsed.units.get(dhi_c, "W/m2"))
                if ghi_info is None or dhi_info is None:
                    return None
            gv, dv, tv = row[parsed.idx[ghi_c]], row[parsed.idx[dhi_c]], row[parsed.idx[tamb_c]]
            wv = row[parsed.idx[wind_c]] if wind_c is not None else None
            ghi.append(_to_wm2(float(gv), ghi_info, dt_h) if (isinstance(gv, (int, float)) and math.isfinite(gv)) else 0.0)
            dhi.append(_to_wm2(float(dv), dhi_info, dt_h) if (isinstance(dv, (int, float)) and math.isfinite(dv)) else 0.0)
            tamb.append(float(tv) if (isinstance(tv, (int, float)) and math.isfinite(tv)) else 20.0)
            wind.append(max(0.0, float(wv)) if (isinstance(wv, (int, float)) and math.isfinite(wv)) else 3.5)
    if not ghi:
        return None
    return {
        "ghi": _resample_subhourly_to_hourly(ghi, cadence_h),
        "dhi": _resample_subhourly_to_hourly(dhi, cadence_h),
        "tamb": _resample_subhourly_to_hourly(tamb, cadence_h),
        "wind_vel": _resample_subhourly_to_hourly(wind, cadence_h),
    }


_ARCH_ALIAS: dict[str, str] = {
    "fixed": "fixed_sheds",
    "tracker": "single_axis_tracker",
    "sat": "single_axis_tracker",
    "dome": "east_west_dome",
}


def _build_candidates_from_cfg(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    explicit = cfg.get("candidates")
    if explicit is not None:
        if not isinstance(explicit, list) or not explicit:
            raise ValueError("pareto.candidates must be a non-empty list of candidate dicts")
        return [
            {**c, "architecture": _ARCH_ALIAS.get(str(c.get("architecture", "fixed_sheds")).strip().lower(), str(c.get("architecture", "fixed_sheds")).strip().lower())}
            for c in explicit
        ]
    archs = cfg.get("architectures") or ["fixed_sheds", "single_axis_tracker"]
    gcrs = cfg.get("gcr_values") or [0.35, 0.45]
    dc_acs = cfg.get("dc_ac_ratios") or [1.15, 1.30]
    bess_hrs = cfg.get("bess_hours_values") or [0.0, 2.0]
    tilt = float(cfg.get("tilt_deg", 20.0))
    az = float(cfg.get("azimuth_deg", 0.0))
    bpr = float(cfg.get("bess_power_ratio", 0.25))
    cands: list[dict[str, Any]] = []
    for arch in archs:
        arch_norm = _ARCH_ALIAS.get(str(arch).strip().lower(), str(arch).strip().lower())
        for gcr in gcrs:
            for dc_ac in dc_acs:
                for bh in bess_hrs:
                    cands.append({
                        "architecture": arch_norm,
                        "tilt_deg": tilt,
                        "azimuth_deg": az,
                        "gcr": float(gcr),
                        "dc_ac_ratio": float(dc_ac),
                        "bess_hours": float(bh),
                        "bess_power_ratio": bpr if float(bh) > 0.0 else 0.0,
                    })
    if not cands:
        raise ValueError("pareto grid produced zero candidates")
    return cands


def run_feasibility_pareto_and_tmy(
    ws: Path,
    spec: dict[str, Any],
    *,
    baseline_csv_path: Path | None,
    installed_dc_kw: float | None,
    dry_run: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Run optional bankable TMY synthesis and/or full-stack Pareto pre-design optimization."""
    _ = ws
    extra_stages: list[dict[str, Any]] = []
    tmy_cfg = spec.get("tmy_synthesis")
    pareto_cfg = spec.get("pareto")

    tmy_result: dict[str, Any] | None = None
    tmy_series: dict[str, list[float]] | None = None
    if tmy_cfg is not None:
        if not isinstance(tmy_cfg, dict):
            raise ValueError("spec.tmy_synthesis must be an object")
        unknown = sorted(set(tmy_cfg) - _ALLOWED_TMY_KEYS)
        if unknown:
            raise ValueError("Unknown tmy_synthesis parameter(s): " + ", ".join(unknown))
        req = ("years", "months", "days", "hours", "ghi", "dhi", "tamb", "wind_vel")
        missing = [k for k in req if k not in tmy_cfg]
        if missing:
            raise ValueError("tmy_synthesis missing required column(s): " + ", ".join(missing))
        if dry_run:
            n_rows = len(tmy_cfg["years"])
            tmy_result = {"status": "planned", "input_rows": n_rows}
            extra_stages.append({"stage": "tmy_synthesis", "status": "planned", "input_rows": n_rows})
        else:
            raw_tmy = synthesize_bankable_tmy(
                years=tmy_cfg["years"], months=tmy_cfg["months"], days=tmy_cfg["days"], hours=tmy_cfg["hours"],
                ghi=tmy_cfg["ghi"], dhi=tmy_cfg["dhi"], tamb=tmy_cfg["tamb"], wind_vel=tmy_cfg["wind_vel"],
                weights=tuple(tmy_cfg["weights"]) if "weights" in tmy_cfg else (0.50, 0.25, 0.15, 0.10),
                smooth_hours=int(tmy_cfg.get("smooth_hours", 6)),
                smooth_wind=bool(tmy_cfg.get("smooth_wind", False)),
                air_density_kg_m3=float(tmy_cfg.get("air_density_kg_m3", 1.225)),
            )
            tmy_series = {
                "ghi": raw_tmy["series"]["ghi_w_m2"],
                "dhi": raw_tmy["series"]["dhi_w_m2"],
                "tamb": raw_tmy["series"]["tamb_c"],
                "wind_vel": raw_tmy["series"]["wind_vel_ms"],
            }
            tmy_result = raw_tmy if tmy_cfg.get("include_series", False) else {k: v for k, v in raw_tmy.items() if k != "series"}
            extra_stages.append({
                "stage": "tmy_synthesis", "status": "ok", "backend": raw_tmy["backend"],
                "tmy_annual_ghi_kwh_m2": raw_tmy["tmy_annual_ghi_kwh_m2"],
            })

    pareto_result: dict[str, Any] | None = None
    if pareto_cfg is not None:
        if not isinstance(pareto_cfg, dict):
            raise ValueError("spec.pareto must be an object")
        unknown = sorted(set(pareto_cfg) - _ALLOWED_PARETO_KEYS)
        if unknown:
            raise ValueError("Unknown pareto parameter(s): " + ", ".join(unknown))
        if pareto_cfg.get("enabled", True) is False:
            return tmy_result, None, extra_stages

        cands = _build_candidates_from_cfg(pareto_cfg)
        design_cfg = spec.get("design") or {}
        fin_cfg = spec.get("financial") or {}
        tar_cfg = spec.get("tariff") or {}
        lat = (
            pareto_cfg.get("latitude_deg")
            if pareto_cfg.get("latitude_deg") is not None
            else (
                (design_cfg.get("weather") or {}).get("latitude")
                if (design_cfg.get("weather") or {}).get("latitude") is not None
                else (design_cfg.get("location") or {}).get("latitude_deg")
            )
        )
        if lat is None:
            raise ValueError("pareto.latitude_deg is required when site latitude is not provided in design.weather.latitude")
        area_m2 = pareto_cfg.get("usable_site_area_m2")
        if area_m2 is None:
            dc_ref = installed_dc_kw if (installed_dc_kw and installed_dc_kw > 0.0) else 1000.0
            area_m2 = max(1000.0, dc_ref / 0.085)

        if dry_run:
            pareto_result = {
                "status": "planned",
                "candidate_count": len(cands),
                "latitude_deg": float(lat),
                "usable_site_area_m2": round(float(area_m2), 1),
            }
            extra_stages.append({"stage": "pareto_optimization", "status": "planned", "candidate_count": len(cands)})
        else:
            ghi = pareto_cfg.get("ghi")
            dhi = pareto_cfg.get("dhi")
            tamb = pareto_cfg.get("tamb")
            wind_vel = pareto_cfg.get("wind_vel")
            weather_source = "explicit_series"
            if ghi is None and tmy_series is not None:
                ghi, dhi, tamb, wind_vel = tmy_series["ghi"], tmy_series["dhi"], tmy_series["tamb"], tmy_series["wind_vel"]
                weather_source = "tmy_synthesis"
            elif ghi is None and baseline_csv_path is not None:
                sfi_met = extract_meteo_from_sfi_csv(baseline_csv_path)
                if sfi_met is not None:
                    ghi, dhi, tamb, wind_vel = sfi_met["ghi"], sfi_met["dhi"], sfi_met["tamb"], sfi_met["wind_vel"]
                    weather_source = "baseline_sfi_csv"
            if ghi is None:
                if pareto_cfg.get("allow_clear_sky_fallback") is True:
                    weather_source = "clear_sky_synthetic"
                else:
                    raise ValueError(
                        "Pareto requires hourly weather (pareto.ghi/dhi/tamb, tmy_synthesis, or SFI CSV with GlobHor/DiffHor/T_Amb); "
                        "set pareto.allow_clear_sky_fallback=true to opt into clear-sky screening."
                    )

            tariff_hourly = pareto_cfg.get("tariff_hourly")
            flat_tariff: float | None = pareto_cfg.get("flat_tariff_per_kwh")
            if tariff_hourly is None and flat_tariff is None:
                t_mode = str(tar_cfg.get("mode") or "").strip().lower()
                if t_mode == "feed_in" and tar_cfg.get("feed_in_tariff") is not None:
                    flat_tariff = float(tar_cfg["feed_in_tariff"])
                elif t_mode == "self_consumption_flat":
                    imp_r = tar_cfg.get("import_tariff")
                    exp_r = tar_cfg.get("feed_in_tariff", tar_cfg.get("export_tariff"))
                    if imp_r is not None and (exp_r is None or abs(float(imp_r) - float(exp_r)) <= 1e-9):
                        flat_tariff = float(imp_r)
                    else:
                        raise ValueError(
                            "Study self_consumption_flat tariff has distinct import/export rates; "
                            "specify pareto.flat_tariff_per_kwh or pareto.tariff_hourly explicitly."
                        )
                elif t_mode == "tou" and isinstance(tar_cfg.get("tou_schedule"), dict):
                    n_h = len(ghi) if ghi is not None else 8760
                    sched = tar_cfg["tou_schedule"]
                    h_rates = sched.get("export_rates_24h") or sched.get("import_rates_24h") or sched.get("hourly_rates_24h")
                    if isinstance(h_rates, list) and len(h_rates) == 24:
                        tariff_hourly = [float(h_rates[h % 24]) for h in range(n_h)]
                    else:
                        raise ValueError(
                            "Study TOU tariff cannot be losslessly flattened for Pareto; pass pareto.tariff_hourly or pareto.flat_tariff_per_kwh."
                        )
                elif t_mode:
                    raise ValueError(
                        f"Study tariff mode {t_mode!r} cannot be mapped automatically; pass pareto.tariff_hourly or pareto.flat_tariff_per_kwh."
                    )
                else:
                    flat_tariff = 0.08
            if flat_tariff is None:
                flat_tariff = 0.08

            life_yrs = pareto_cfg.get("project_life_years")
            if life_yrs is None:
                life_yrs = fin_cfg.get("project_life_years", fin_cfg.get("analysis_years", 25))
            passthrough = {
                k: v for k, v in pareto_cfg.items()
                if k in (
                    "longitude_deg", "time_zone_hours", "module_eff", "bifaciality",
                    "albedo", "dc_loss_frac", "inv_eff", "gamma_p_per_c", "max_dc_kw", "grid_export_limit_kw",
                    "v_stow_enter_ms", "v_stow_exit_ms", "bess_capex_per_kwh", "bess_capex_per_kw",
                    "bess_opex_per_kwh_yr", "bess_rte", "bess_augment_year", "bess_augment_frac",
                    "fixed_capex", "opex_escalation_pct", "top_k",
                )
            }
            pareto_result = optimize_predesign_pareto(
                candidates=cands,
                latitude_deg=float(lat),
                usable_site_area_m2=float(area_m2),
                ghi=ghi,
                dhi=dhi,
                tamb=tamb,
                wind_vel=wind_vel,
                tariff_hourly=tariff_hourly,
                flat_tariff_per_kwh=float(flat_tariff),
                project_life_years=int(life_yrs),
                discount_rate_pct=float(pareto_cfg.get("discount_rate_pct", fin_cfg.get("discount_rate_pct", 7.0))),
                deg_y1_pct=float(pareto_cfg.get("deg_y1_pct", fin_cfg.get("first_year_degradation_pct", 1.0))),
                deg_annual_pct=float(pareto_cfg.get("deg_annual_pct", fin_cfg.get("annual_degradation_pct", 0.4))),
                cit_rate_pct=float(pareto_cfg.get("cit_rate_pct", fin_cfg.get("tax_rate_pct", 25.0))),
                **passthrough,
            )
            pareto_result["weather_source"] = weather_source
            extra_stages.append({
                "stage": "pareto_optimization",
                "status": "ok",
                "backend": pareto_result["backend"],
                "weather_source": weather_source,
                "evaluated_count": pareto_result["evaluated_count"],
                "pareto_front_count": pareto_result["pareto_front_count"],
            })

    return tmy_result, pareto_result, extra_stages


def preflight_feasibility_analytics_preview(workspace: Path, report_cfg: dict[str, Any]) -> Path | None:
    """Validate optional report.interactive_3d_name destination before any study report writes."""
    raw_name = report_cfg.get("interactive_3d_name")
    if not raw_name:
        return None
    from pvsyst_auto.project.paths import safe_filename, workspace_file

    out_path = workspace_file(workspace, "Results", safe_filename(str(raw_name), ".html"), ".html")
    if out_path.exists() and not report_cfg.get("overwrite", False):
        raise FileExistsError(
            f"Interactive 3D preview already exists: {out_path.name}; choose a new interactive_3d_name or set overwrite=true"
        )
    return out_path


def publish_feasibility_analytics_preview(
    workspace: Path,
    *,
    report_cfg: dict[str, Any],
    report_result: dict[str, Any],
    title: str,
    csv_path: Path | None,
    bess_result: dict[str, Any] | None,
    pareto_result: dict[str, Any] | None,
    gate_blocked: bool,
) -> None:
    """Publish standalone workspace interactive preview HTML with Pareto/Spot/8760h analytics for MCP App."""
    raw_name = report_cfg.get("interactive_3d_name")
    if not raw_name:
        return
    from pvsyst_auto.project.paths import safe_filename, workspace_file
    from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html

    out_path = workspace_file(workspace, "Results", safe_filename(str(raw_name), ".html"), ".html")
    res = generate_interactive_preview_html(
        output_path=out_path,
        workspace=workspace,
        title=f"{title} — Interactive Analytics Preview",
        csv_path=csv_path,
        spot_dispatch=(bess_result.get("spot_dispatch_telemetry") if isinstance(bess_result, dict) else None),
        pareto_opt=pareto_result,
        language=str(report_cfg.get("language", "zh")),
        gate_blocked=bool(gate_blocked),
        overwrite=bool(report_cfg.get("overwrite", True)),
    )
    uri = f"ui://pvsyst/preview/{res['preview_html_name']}"
    report_result.update({
        "has_interactive_3d_preview": True,
        "interactive_3d_preview_path": res["preview_html_path"],
        "interactive_3d_preview_name": res["preview_html_name"],
        "interactive_3d_preview_bytes": res["bytes"],
        "has_pareto_panel": res["has_pareto_panel"],
        "mcp_app_resource_uri": uri,
        "_meta": {"ui": {"resourceUri": uri}},
    })

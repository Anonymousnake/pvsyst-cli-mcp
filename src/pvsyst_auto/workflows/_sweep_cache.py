"""Cross-run simulation sweep cache (under PVSYST_STATE_DIR/sweep_cache) & two-stage surrogate coarse screening.

Zero external dependencies:
- Canonical SHA-256 cache keys over normalized .VCi content + referenced weather/component files + scenario overrides.
- Atomic JSON writes (temp file + os.replace) with deterministic LRU eviction (max entries & max total bytes).
- Pure-Python RBF/ridge surrogate screening for large parametric sweeps (anchor CLI runs -> fit -> rank -> Top-K CLI).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from pvsyst_auto.project.paths import get_sweep_cache_dir
from pvsyst_auto._accel import EXPECTED_RUST_CORE_VERSION

_CACHE_SUBDIR = "sweep_cache"
_MAX_CACHE_ENTRIES = 5000
_MAX_CACHE_BYTES = 64 * 1024 * 1024  # 64 MiB
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")


def _valid_fingerprint(fingerprint: Any) -> bool:
    return isinstance(fingerprint, str) and bool(_FINGERPRINT_RE.fullmatch(fingerprint))


def compute_scenario_fingerprint(
    *,
    variant_bytes: bytes,
    scenario_params: dict[str, Any],
    result_variables: list[str] | tuple[str, ...],
    weather_hashes: dict[str, str] | None = None,
    cli_version: str = "",
    log_level: int | None = 3,
    project: str = "",
    variant: str = "",
    formatted: dict[str, str] | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for one parametric PVsystCLI scenario."""
    norm_vc = b"\n".join(line.rstrip(b"\r") for line in variant_bytes.splitlines())
    payload = {
        "schema": 6, "solver": EXPECTED_RUST_CORE_VERSION,
        "project": project, "variant": variant, "formatted": formatted,
        "cli_version": str(cli_version or ""),
        "log_level": log_level,
        "vc_sha256": hashlib.sha256(norm_vc).hexdigest(),
        "params": {str(k): scenario_params[k] for k in sorted(scenario_params)},
        "vars": [str(v) for v in result_variables],
        "weather": {str(k): str(v) for k, v in sorted((weather_hashes or {}).items())},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_cached_scenario(workspace: Path, fingerprint: str) -> dict[str, Any] | None:
    """Read a cached scenario KPI record if present and valid; touches mtime for LRU."""
    if not _valid_fingerprint(fingerprint):
        return None
    cache_path = get_sweep_cache_dir(workspace) / f"{fingerprint}.json"
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema") != 1
                or data.get("fingerprint") != fingerprint or "metrics" not in data):
            return None
        try:
            os.utime(cache_path, None)
        except OSError:
            pass
        return data
    except (OSError, ValueError, RecursionError):
        return None


def invalidate_sweep_cache(workspace: Path, fingerprints: list[str]) -> None:
    """Retire prior readings when a fresh batch could not confirm them."""
    cache_dir = get_sweep_cache_dir(workspace)
    for fingerprint in set(fingerprints):
        if _valid_fingerprint(fingerprint):
            (cache_dir / f"{fingerprint}.json").unlink(missing_ok=True)


def _evict_cache_if_needed(cache_dir: Path, *, max_entries: int = _MAX_CACHE_ENTRIES, max_bytes: int = _MAX_CACHE_BYTES) -> None:
    try:
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for p in cache_dir.iterdir():
            if p.is_file() and p.suffix == ".json":
                st = p.stat()
                entries.append((st.st_mtime, st.st_size, p))
                total_bytes += st.st_size
        if len(entries) <= max_entries and total_bytes <= max_bytes:
            return
        entries.sort(key=lambda item: item[0])  # oldest first
        n_cur = len(entries)
        for _mt, sz, p in entries:
            if n_cur <= max_entries and total_bytes <= max_bytes:
                break
            try:
                p.unlink(missing_ok=True)
                n_cur -= 1
                total_bytes -= sz
            except OSError:
                pass
    except OSError:
        pass


def store_cached_scenario(
    workspace: Path,
    *,
    fingerprint: str,
    metrics: dict[str, Any],
    scenario_params: dict[str, Any],
    units: dict[str, str] | None = None,
    max_entries: int = _MAX_CACHE_ENTRIES,
    max_bytes: int = _MAX_CACHE_BYTES,
) -> Path:
    """Atomically store one scenario's KPI metrics into PVSYST_STATE_DIR/sweep_cache."""
    if not _valid_fingerprint(fingerprint):
        raise ValueError("fingerprint must be a 64-character lowercase SHA-256 hex digest")
    cache_dir = get_sweep_cache_dir(workspace)
    target = cache_dir / f"{fingerprint}.json"
    record = {
        "schema": 1,
        "fingerprint": fingerprint,
        "cached_at_epoch": round(time.time(), 3),
        "params": scenario_params,
        "units": units or {},
        "metrics": metrics,
    }
    raw = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache_dir, prefix=".swp_", suffix=".tmp", delete=False) as fh:
            fh.write(raw)
            tmp_path = Path(fh.name)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    _evict_cache_if_needed(cache_dir, max_entries=max_entries, max_bytes=max_bytes)
    return target


def _numeric_feature_matrix(scenarios: list[dict[str, Any]]) -> tuple[list[str], list[list[float]]]:
    """Extract normalized [0, 1] numeric parameter vectors for surrogate modeling."""
    keys = sorted({
        k for sc in scenarios for k, v in sc.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    })
    if not keys:
        return [], [[] for _ in scenarios]
    mins = {k: min(float(sc.get(k, 0.0)) for sc in scenarios) for k in keys}
    maxs = {k: max(float(sc.get(k, 0.0)) for sc in scenarios) for k in keys}
    mat: list[list[float]] = []
    for sc in scenarios:
        row = []
        for k in keys:
            span = maxs[k] - mins[k]
            row.append(((float(sc.get(k, mins[k])) - mins[k]) / span) if span > 1e-12 else 0.0)
        mat.append(row)
    return keys, mat


def select_surrogate_anchor_indices(scenarios: list[dict[str, Any]], *, n_anchors: int) -> list[int]:
    """Select well-spread space-filling anchor scenario indices via Rust deterministic farthest-point sampling."""
    n = len(scenarios)
    if n_anchors >= n:
        return list(range(n))
    _, mat = _numeric_feature_matrix(scenarios)
    if not mat or not mat[0]:
        step = max(1, n // max(1, n_anchors))
        return sorted(set([0, n - 1, *range(0, n, step)]))[:n_anchors]

    from pvsyst_auto._accel import require_rust_core
    rs = require_rust_core()
    return [int(i) for i in rs.select_maximin_anchors_rs(mat, int(n_anchors))]


def fit_and_rank_surrogate(
    scenarios: list[dict[str, Any]],
    *,
    observed_values: dict[int, float],
    descending: bool = True,
    length_scale: float = 0.65,
    ridge: float = 1e-3,
) -> list[dict[str, Any]]:
    """Fit a Gaussian RBF + linear-mean ridge surrogate on observed anchors via Rust and rank all scenarios."""
    if not observed_values:
        raise ValueError("fit_and_rank_surrogate requires at least one observed anchor")
    _, mat = _numeric_feature_matrix(scenarios)
    obs_idx = sorted(observed_values)
    y_obs = [float(observed_values[i]) for i in obs_idx]
    if mat and mat[0]:
        from pvsyst_auto._accel import require_rust_core
        rs = require_rust_core()
        raw_r = rs.fit_rbf_and_rank_rs(mat, obs_idx, y_obs, bool(descending), float(length_scale), float(ridge))
        return [{"scenario_index": int(i), "predicted_score": float(s), "observed": bool(o)} for i, s, o in raw_r]

    mean_y = sum(y_obs) / len(y_obs)
    ranked = [
        {
            "scenario_index": i,
            "predicted_score": round(float(observed_values.get(i, mean_y)), 6),
            "observed": i in observed_values,
        }
        for i in range(len(scenarios))
    ]
    ranked.sort(key=lambda item: (-item["predicted_score"] if descending else item["predicted_score"], item["scenario_index"]))
    return ranked


def _variant_fingerprint_context(cli: Any, proj: str, var: str) -> tuple[bytes, dict[str, str], str]:
    """Resolve native file references. A missing input must never produce a reusable key."""
    from pvsyst_auto.workflows.progress import _collect_input_hashes, _is_contained_file
    ws = Path(cli.workspace)
    files = (ws / "Projects" / proj, ws / "Projects" / f"{Path(proj).stem}.{var}")
    if not all(_is_contained_file(ws, path) for path in files):
        raise ValueError("Unresolved native project or variant")
    blobs = [path.read_bytes() for path in files]
    refs = []
    for blob in blobs:
        for line in blob.decode("utf-8-sig").splitlines():
            field, _, value = line.partition("=")
            name = value.strip()
            if name:
                if field.strip().casefold() in ("shdfile", "ombragefile", "shadingfile") and Path(name).suffix.lower() != ".shd":
                    raise ValueError("Unresolved native shading file")
                refs.append(name)
    deps = _collect_input_hashes(ws, refs)
    try:
        version = str(cli.version() or "")
    except Exception:
        version = ""
    return b"\n---VC---\n".join(blobs), deps, version


def sweep_fingerprints(cli, proj, var, expanded, res_vars, *, log_level: int | None = 3):
    from pvsyst_auto.workflows.progress import _collect_input_hashes
    try:
        native, deps, version = _variant_fingerprint_context(cli, proj, var)
        if not re.search(r"rev\.?\s*\d+", version, re.I):
            return []
        params = [sc.get("parameters") or sc.get("params") or {} for sc in expanded]
        deps.update(_collect_input_hashes(Path(cli.workspace), params))
        if not {".met", ".sit", ".pan", ".ond"}.issubset({Path(k).suffix.lower() for k in deps}):
            return []
        return [compute_scenario_fingerprint(
            variant_bytes=native, scenario_params=values, result_variables=res_vars, weather_hashes=deps,
            cli_version=version, log_level=log_level, project=proj, variant=var, formatted=row.get("formatted"),
        ) for row, values in zip(expanded, params)]
    except (ValueError, OSError):
        return []


def try_serve_cached_sweep(
    cli: Any,
    *,
    proj: str,
    var: str,
    expanded: list[dict[str, Any]],
    res_vars: list[str],
    sort_metric: str,
    sort_descending: bool,
    base_result: dict[str, Any],
    preflight_warnings: list[str],
    rank_fn: Any,
    log_level: int | None = 3,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return ``(cached_result, fingerprints)``; cached_result is non-None when 100% of scenarios hit cache."""
    fps = sweep_fingerprints(cli, proj, var, expanded, res_vars, log_level=log_level)
    if not fps:
        return None, []
    parsed_scenarios: list[dict[str, Any]] = []
    units = None
    for sc, fp in zip(expanded, fps):
        hit = load_cached_scenario(Path(cli.workspace), fp)
        if (hit is None or hit.get("params") != sc.get("parameters", sc.get("params", {}))
                or not isinstance(hit.get("units"), dict)
                or any(k not in res_vars or not isinstance(u, str) for k, u in hit["units"].items())
                or (units is not None and hit["units"] != units)
                or not isinstance(hit.get("metrics"), dict)
                or hit["metrics"].keys() != set(res_vars)
                or any(type(value) not in (int, float) or not -sys.float_info.max <= value <= sys.float_info.max
                       for value in hit["metrics"].values())):
            return None, fps
        units = hit["units"]
        sid = str(sc.get("id") or sc.get("sim_id"))
        parsed_scenarios.append({"id": sid, "values": dict(hit["metrics"]), "hourly_file": "", "error": ""})

    if fps != sweep_fingerprints(cli, proj, var, expanded, res_vars, log_level=log_level):
        return None, []
    ranked = rank_fn({"scenarios": parsed_scenarios}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    c_status = (
        "completed" if ranked["ranked_scenarios"] and not ranked["failed_scenarios"]
        else ("needs_review" if ranked["ranked_scenarios"] else "failed")
    )
    res = dict(base_result)
    res.update(
        status=c_status,
        stage="completed",
        results_complete=c_status == "completed",
        recommendation_scope="full" if c_status == "completed" else "none",
        cache_used=True,
        units=units,
        cache_hits=len(parsed_scenarios),
        cache_misses=0,
        cli_invoked=False,
        artifacts={},
        native_consumption_verified=c_status != "failed",
        scenario_count=len(parsed_scenarios),
        ranked_scenarios=ranked["ranked_scenarios"],
        best_scenario=ranked["best_scenario"],
        failed_scenarios=ranked["failed_scenarios"],
        warnings=list(preflight_warnings),
    )
    return res, fps


def persist_sweep_cache(
    workspace: Path,
    *,
    fingerprints: list[str],
    final_result: dict[str, Any],
    expanded: list[dict[str, Any]],
) -> int:
    """Persist completed scenario KPI records atomically into PVSYST_STATE_DIR/sweep_cache."""
    if final_result.get("status") != "completed" or final_result.get("warnings"):
        return 0
    by_id = {str(r.get("id") or r.get("sim_id")): r for r in (final_result.get("ranked_scenarios") or [])}
    stored = 0
    for sc, fp in zip(expanded, fingerprints):
        sid = str(sc.get("id") or sc.get("sim_id"))
        row = by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        if row and isinstance(vals, dict) and vals:
            store_cached_scenario(
                workspace, fingerprint=fp, metrics=vals, units=final_result.get("units"),
                scenario_params=sc.get("parameters") or sc.get("params") or {},
            )
            stored += 1
    return stored


def run_surrogate_batch_sweep(
    *,
    run_subset_fn: Any,
    expanded: list[dict[str, Any]],
    sort_metric: str,
    sort_descending: bool,
    surrogate_top_k: int,
    base_result: dict[str, Any],
    preflight_warnings: list[str],
    rank_fn: Any,
) -> dict[str, Any]:
    """Two-stage surrogate coarse screening: evaluate space-filling anchors -> fit RBF -> verify Top-K."""
    n_total = len(expanded)
    raw_params = [sc.get("parameters") or sc.get("params") or {} for sc in expanded]
    n_anchors = min(n_total, max(4, surrogate_top_k + 2))
    anchor_idx = select_surrogate_anchor_indices(raw_params, n_anchors=n_anchors)
    stage1_rows = run_subset_fn([expanded[i] for i in anchor_idx], "anchor")

    observed_by_idx: dict[int, dict[str, Any]] = {}
    observed_scores: dict[int, float] = {}
    row_by_id = {str(r.get("id") or r.get("sim_id")): r for r in stage1_rows}
    for i in anchor_idx:
        sid = str(expanded[i].get("id") or expanded[i].get("sim_id"))
        row = row_by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        err = str((row or {}).get("error") or "").strip()
        if row and isinstance(vals, dict) and sort_metric in vals and not err.lower().startswith("error"):
            val = vals[sort_metric]
            if isinstance(val, (int, float)) and math.isfinite(float(val)):
                observed_by_idx[i] = {**row, "id": sid, "values": dict(vals), "hourly_file": "", "error": err}
                observed_scores[i] = float(val)

    if not observed_scores:
        res = dict(base_result)
        res.update(status="failed", stage="surrogate_screening", issues=["No valid anchor KPIs returned for surrogate screening"])
        return res

    surrogate_rank = fit_and_rank_surrogate(raw_params, observed_values=observed_scores, descending=sort_descending)
    top_indices = [item["scenario_index"] for item in surrogate_rank[:surrogate_top_k]]
    missing_top = [i for i in top_indices if i not in observed_by_idx]
    rows = run_subset_fn([expanded[index] for index in missing_top], "topk") if missing_top else []
    return _finish_surrogate_sweep(
        expanded, missing_top, rows, sort_metric, sort_descending, rank_fn, base_result, preflight_warnings,
        surrogate_rank, n_total, anchors=len(anchor_idx), observed=observed_by_idx,
    )


def _finish_surrogate_sweep(
    expanded, indices, rows, sort_metric, sort_descending, rank_fn, base_result, preflight_warnings,
    predictions, n_total, *, anchors=0, observed=None, physics=None,
):
    by_id = {str(row.get("id") or row.get("sim_id")): row for row in rows}
    verified_parsed = []
    failed_top: list[dict[str, Any]] = []
    for index in indices:
        scenario = expanded[index]
        sid = str(scenario.get("id") or scenario.get("sim_id"))
        row = by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        err = str((row or {}).get("error") or "").strip()
        val_ok = (isinstance(vals, dict) and sort_metric in vals
                  and isinstance(vals[sort_metric], (int, float)) and math.isfinite(float(vals[sort_metric])))
        if row and val_ok and not err.lower().startswith("error"):
            verified = {**row, "id": sid, "values": dict(vals), "hourly_file": "", "error": err}
            if observed is None:
                verified_parsed.append(verified)
            else:
                observed[index] = verified
        else:
            failed_top.append({
                "id": sid,
                "parameters": dict(scenario.get("parameters") or scenario.get("params") or {}),
                "comment": str(scenario.get("comment") or ""),
                "hourly_file": "",
                "error": err or f"Top-K verification failed or omitted {sort_metric}",
                "values": dict(vals) if isinstance(vals, dict) else {},
            })

    if observed is not None:
        verified_parsed = list(observed.values())
    ranked = rank_fn({"scenarios": verified_parsed}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    all_failed = [*ranked["failed_scenarios"], *failed_top]
    warnings_out = list(preflight_warnings)
    issues_out = list(base_result.get("issues") or [])
    if failed_top:
        label = "Physics BVH" if physics else "Surrogate"
        msg = f"{label} Top-K verification failed for {len(failed_top)} of {len(indices)} candidate(s)"
        warnings_out.append(msg)
        issues_out.append(msg)
        status_out = "failed" if len(failed_top) == len(indices) else "needs_review"
    else:
        status_out = "completed"
    res = dict(base_result)
    res.update(
        status=status_out,
        stage="completed",
        native_consumption_verified=not bool(failed_top),
        issues=issues_out,
        recommendation_scope="verified_subset" if verified_parsed else "none",
        results_complete=not bool(failed_top),
        surrogate_screening={
            "enabled": True,
            **(physics or {}),
            "total_candidates": n_total,
            "anchors_evaluated": anchors,
            "topk_verified_additional": len(indices) - len(failed_top),
            "topk_failed": len(failed_top),
            "total_cli_evaluated": base_result.get("batch_runs", len(verified_parsed)),
            "cli_calls_saved": max(0, n_total - base_result.get("batch_runs", len(verified_parsed))),
            "surrogate_predictions": predictions[:min(20, n_total)],
        },
        scenario_count=len(verified_parsed),
        ranked_scenarios=ranked["ranked_scenarios"],
        best_scenario=ranked["best_scenario"],
        failed_scenarios=all_failed,
        warnings=warnings_out,
    )
    return res

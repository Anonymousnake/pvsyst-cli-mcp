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
from pathlib import Path
import tempfile
import time
from typing import Any

from pvsyst_auto.project.paths import workspace_state_dir

_CACHE_SUBDIR = "sweep_cache"
_MAX_CACHE_ENTRIES = 5000
_MAX_CACHE_BYTES = 64 * 1024 * 1024  # 64 MiB


def get_sweep_cache_dir(workspace: Path) -> Path:
    """Return isolated sweep_cache directory strictly outside the workspace (PVSYST_STATE_DIR or OS local cache)."""
    state_root = workspace_state_dir(workspace, create=True)
    if state_root is None:
        ws_key = hashlib.sha256(str(Path(workspace).resolve()).casefold().encode("utf-8")).hexdigest()[:16]
        base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir())
        state_root = base / "pvsyst-cli-mcp" / "workspaces" / ws_key
    root = state_root / _CACHE_SUBDIR
    root.mkdir(parents=True, exist_ok=True)
    return root


def _sha256_file_if_exists(path: Path | None) -> str:
    if path is None or not path.is_file():
        return "missing"
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def compute_scenario_fingerprint(
    *,
    variant_bytes: bytes,
    scenario_params: dict[str, Any],
    result_variables: list[str] | tuple[str, ...],
    weather_hashes: dict[str, str] | None = None,
    cli_version: str = "",
) -> str:
    """Compute a deterministic SHA-256 fingerprint for one parametric PVsystCLI scenario."""
    norm_vc = b"\n".join(line.rstrip(b"\r") for line in variant_bytes.splitlines())
    payload = {
        "schema": 1,
        "cli_version": str(cli_version or ""),
        "vc_sha256": hashlib.sha256(norm_vc).hexdigest(),
        "params": {str(k): scenario_params[k] for k in sorted(scenario_params)},
        "vars": [str(v) for v in result_variables],
        "weather": {str(k): str(v) for k, v in sorted((weather_hashes or {}).items())},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_cached_scenario(workspace: Path, fingerprint: str) -> dict[str, Any] | None:
    """Read a cached scenario KPI record if present and valid; touches mtime for LRU."""
    if not fingerprint or len(fingerprint) != 64:
        return None
    cache_path = get_sweep_cache_dir(workspace) / f"{fingerprint}.json"
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("fingerprint") != fingerprint or "metrics" not in data:
            return None
        try:
            os.utime(cache_path, None)
        except OSError:
            pass
        return data
    except (OSError, json.JSONDecodeError, ValueError):
        return None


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
    max_entries: int = _MAX_CACHE_ENTRIES,
    max_bytes: int = _MAX_CACHE_BYTES,
) -> Path:
    """Atomically store one scenario's KPI metrics into PVSYST_STATE_DIR/sweep_cache."""
    cache_dir = get_sweep_cache_dir(workspace)
    target = cache_dir / f"{fingerprint}.json"
    record = {
        "schema": 1,
        "fingerprint": fingerprint,
        "cached_at_epoch": round(time.time(), 3),
        "params": scenario_params,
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
    """Select well-spread space-filling anchor scenario indices via deterministic farthest-point sampling."""
    n = len(scenarios)
    if n_anchors >= n:
        return list(range(n))
    _, mat = _numeric_feature_matrix(scenarios)
    if not mat or not mat[0]:
        step = max(1, n // max(1, n_anchors))
        return sorted(set([0, n - 1, *range(0, n, step)]))[:n_anchors]

    from pvsyst_auto._accel import get_rust_core
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "select_maximin_anchors_rs"):
        return [int(i) for i in rs.select_maximin_anchors_rs(mat, int(n_anchors))]

    # Start with point closest to centroid (center anchor) + farthest corner
    dim = len(mat[0])
    centroid = [sum(r[d] for r in mat) / n for d in range(dim)]
    first, best_c_d2 = 0, math.inf
    for i in range(n):
        d2 = sum((mat[i][d] - centroid[d]) ** 2 for d in range(dim))
        if d2 < best_c_d2 - 1e-12:
            best_c_d2, first = d2, i
    chosen = [first]
    chosen_set = {first}
    min_d2 = [math.inf] * n
    while len(chosen) < n_anchors:
        last = chosen[-1]
        best_i, best_d = 0, -1.0
        for i in range(n):
            if i in chosen_set:
                continue
            d2 = sum((mat[i][d] - mat[last][d]) ** 2 for d in range(dim))
            if d2 < min_d2[i]:
                min_d2[i] = d2
            if min_d2[i] > best_d + 1e-12:
                best_d, best_i = min_d2[i], i
        chosen.append(best_i)
        chosen_set.add(best_i)
    return sorted(chosen)


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting for small dense systems."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            continue
        m[col], m[piv] = m[piv], m[col]
        diag = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= diag
        for r in range(n):
            if r != col and abs(m[r][col]) > 1e-15:
                fac = m[r][col]
                for j in range(col, n + 1):
                    m[r][j] -= fac * m[col][j]
    return [m[i][n] for i in range(n)]


def fit_and_rank_surrogate(
    scenarios: list[dict[str, Any]],
    *,
    observed_values: dict[int, float],
    descending: bool = True,
    length_scale: float = 0.65,
    ridge: float = 1e-3,
) -> list[dict[str, Any]]:
    """Fit a Gaussian RBF + linear-mean ridge surrogate on observed anchors and rank all scenarios."""
    if not observed_values:
        raise ValueError("fit_and_rank_surrogate requires at least one observed anchor")
    _, mat = _numeric_feature_matrix(scenarios)
    obs_idx = sorted(observed_values)
    y_obs = [float(observed_values[i]) for i in obs_idx]
    from pvsyst_auto._accel import get_rust_core
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "fit_rbf_and_rank_rs") and mat and mat[0]:
        raw_r = rs.fit_rbf_and_rank_rs(mat, obs_idx, y_obs, bool(descending), float(length_scale), float(ridge))
        return [{"scenario_index": int(i), "predicted_score": float(s), "observed": bool(o)} for i, s, o in raw_r]
    mean_y = sum(y_obs) / len(y_obs)
    k = len(obs_idx)
    if k == 1 or not mat or not mat[0]:
        preds = [observed_values.get(i, mean_y) for i in range(len(scenarios))]
    else:
        inv_2l2 = 1.0 / (2.0 * length_scale * length_scale)

        def kernel(u: list[float], v: list[float]) -> float:
            d2 = sum((a - b) ** 2 for a, b in zip(u, v))
            return math.exp(-d2 * inv_2l2)

        gram = [[kernel(mat[obs_idx[i]], mat[obs_idx[j]]) + (ridge if i == j else 0.0) for j in range(k)] for i in range(k)]
        rhs = [y - mean_y for y in y_obs]
        weights = _solve_linear_system(gram, rhs)
        preds = []
        for idx in range(len(scenarios)):
            if idx in observed_values:
                preds.append(float(observed_values[idx]))
            else:
                val = mean_y + sum(weights[j] * kernel(mat[idx], mat[obs_idx[j]]) for j in range(k))
                preds.append(val)

    ranked = [
        {
            "scenario_index": i,
            "predicted_score": round(preds[i], 6),
            "observed": i in observed_values,
        }
        for i in range(len(scenarios))
    ]
    ranked.sort(key=lambda item: (-item["predicted_score"] if descending else item["predicted_score"], item["scenario_index"]))
    return ranked


def _variant_fingerprint_context(cli: Any, proj: str, var: str) -> tuple[bytes, dict[str, str], str]:
    """Read .PRJ, .VCi, referenced weather (.MET/.SIT), and referenced component (.PAN/.OND/.BTR/.GEN) hashes."""
    ws = Path(cli.workspace)
    prj_path = ws / "Projects" / proj
    vc_path = ws / "Projects" / f"{Path(proj).stem}.{var}"
    prj_bytes = prj_path.read_bytes() if prj_path.is_file() else b""
    vc_bytes = vc_path.read_bytes() if vc_path.is_file() else b""
    combined_bytes = prj_bytes + b"\n---VC---\n" + vc_bytes
    dep_hashes: dict[str, str] = {}
    ref_map = (
        (("MeteoFileName=", "MeteoFile="), "Meteo"),
        (("SiteFile=", "SiteFileName="), "Sites"),
        (("PVModule=",), "ComposPV/PVmodules"),
        (("GInverter=", "PVInverter="), "ComposPV/Inverters"),
        (("Battery=", "BattFile=", "BatteryFile="), "ComposPV/Batteries"),
        (("Generator=", "GenFile=", "GensetFile="), "ComposPV/Gensets"),
    )
    for blob in (prj_bytes, vc_bytes):
        for ln in blob.decode("latin-1", errors="replace").splitlines():
            s = ln.strip()
            if "=" not in s:
                continue
            key, _, val = s.partition("=")
            fn = val.strip()
            if not fn:
                continue
            kp = key.strip() + "="
            for prefixes, folder in ref_map:
                if kp in prefixes:
                    dep_hashes[f"{folder}/{fn}"] = _sha256_file_if_exists(ws / folder / fn)
                    break
            if key.strip() == "NomF":
                low = fn.lower()
                for ext, folder in (
                    (".met", "Meteo"), (".sit", "Sites"), (".pan", "ComposPV/PVmodules"),
                    (".ond", "ComposPV/Inverters"), (".btr", "ComposPV/Batteries"),
                    (".gen", "ComposPV/Gensets"), (".hor", "Horizons"), (".csv", "UserData"),
                ):
                    if low.endswith(ext):
                        dep_hashes[f"{folder}/{fn}"] = _sha256_file_if_exists(ws / folder / fn)
                        break
    try:
        cli_ver = str(cli.version() or "")
    except Exception:
        cli_ver = ""
    return combined_bytes, dep_hashes, cli_ver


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
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return ``(cached_result, fingerprints)``; cached_result is non-None when 100% of scenarios hit cache."""
    vc_bytes, dep_hashes, cli_ver = _variant_fingerprint_context(cli, proj, var)
    fps = [
        compute_scenario_fingerprint(
            variant_bytes=vc_bytes, scenario_params=sc.get("parameters") or sc.get("params") or {},
            result_variables=res_vars, weather_hashes=dep_hashes, cli_version=cli_ver,
        )
        for sc in expanded
    ]
    parsed_scenarios: list[dict[str, Any]] = []
    for sc, fp in zip(expanded, fps):
        hit = load_cached_scenario(Path(cli.workspace), fp)
        if hit is None:
            return None, fps
        sid = str(sc.get("id") or sc.get("sim_id"))
        parsed_scenarios.append({"id": sid, "values": dict(hit["metrics"]), "hourly_file": "", "error": ""})

    ranked = rank_fn({"scenarios": parsed_scenarios}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    c_status = (
        "completed" if ranked["ranked_scenarios"] and not ranked["failed_scenarios"]
        else ("needs_review" if ranked["ranked_scenarios"] else "failed")
    )
    res = dict(base_result)
    res.update(
        status=c_status,
        stage="completed",
        cache_used=True,
        cache_hits=len(parsed_scenarios),
        cache_misses=0,
        cli_invoked=False,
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
    if final_result.get("status") != "completed":
        return 0
    by_id = {str(r.get("id") or r.get("sim_id")): r for r in (final_result.get("ranked_scenarios") or [])}
    stored = 0
    for sc, fp in zip(expanded, fingerprints):
        sid = str(sc.get("id") or sc.get("sim_id"))
        row = by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        if row and isinstance(vals, dict) and vals:
            store_cached_scenario(
                workspace, fingerprint=fp, metrics=vals,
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
                observed_by_idx[i] = {"id": sid, "values": dict(vals), "hourly_file": "", "error": err}
                observed_scores[i] = float(val)

    if not observed_scores:
        res = dict(base_result)
        res.update(status="failed", stage="surrogate_screening", issues=["No valid anchor KPIs returned for surrogate screening"])
        return res

    surrogate_rank = fit_and_rank_surrogate(raw_params, observed_values=observed_scores, descending=sort_descending)
    top_indices = [item["scenario_index"] for item in surrogate_rank[:surrogate_top_k]]
    missing_top = [i for i in top_indices if i not in observed_by_idx]
    failed_top: list[dict[str, Any]] = []
    if missing_top:
        stage2_rows = run_subset_fn([expanded[i] for i in missing_top], "topk")
        s2_by_id = {str(r.get("id") or r.get("sim_id")): r for r in stage2_rows}
        for i in missing_top:
            sid = str(expanded[i].get("id") or expanded[i].get("sim_id"))
            row = s2_by_id.get(sid)
            vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
            err = str((row or {}).get("error") or "").strip()
            val_ok = isinstance(vals, dict) and sort_metric in vals and isinstance(vals[sort_metric], (int, float)) and math.isfinite(float(vals[sort_metric]))
            if row and val_ok and not err.lower().startswith("error"):
                observed_by_idx[i] = {"id": sid, "values": dict(vals), "hourly_file": "", "error": err}
            else:
                failed_top.append({
                    "id": sid,
                    "parameters": dict(expanded[i].get("parameters") or expanded[i].get("params") or {}),
                    "comment": str(expanded[i].get("comment") or ""),
                    "hourly_file": "",
                    "error": err or f"Top-K verification failed or omitted {sort_metric}",
                    "values": dict(vals) if isinstance(vals, dict) else {},
                })

    verified_parsed = list(observed_by_idx.values())
    ranked = rank_fn({"scenarios": verified_parsed}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    all_failed = [*ranked["failed_scenarios"], *failed_top]
    warnings_out = list(preflight_warnings)
    issues_out = list(base_result.get("issues") or [])
    if failed_top:
        msg = f"Surrogate Top-K verification failed for {len(failed_top)} of {len(missing_top)} candidate(s)"
        warnings_out.append(msg)
        issues_out.append(msg)
        status_out = "failed" if len(failed_top) == len(missing_top) else "needs_review"
    else:
        status_out = "completed"
    res = dict(base_result)
    res.update(
        status=status_out,
        stage="completed",
        native_consumption_verified=not bool(failed_top),
        issues=issues_out,
        surrogate_screening={
            "enabled": True,
            "total_candidates": n_total,
            "anchors_evaluated": len(anchor_idx),
            "topk_verified_additional": len(missing_top) - len(failed_top),
            "topk_failed": len(failed_top),
            "total_cli_evaluated": len(verified_parsed),
            "cli_calls_saved": max(0, n_total - len(verified_parsed)),
            "surrogate_predictions": surrogate_rank[:min(20, n_total)],
        },
        scenario_count=len(verified_parsed),
        ranked_scenarios=ranked["ranked_scenarios"],
        best_scenario=ranked["best_scenario"],
        failed_scenarios=all_failed,
        warnings=warnings_out,
    )
    return res

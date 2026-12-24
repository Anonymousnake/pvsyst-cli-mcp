"""Bounded PVGIS v5.3 printhorizon fetcher and PVsyst horizon profile converter."""
from __future__ import annotations

import http.client
import json
import math
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from pvsyst_auto.pvobject import FIELD
from pvsyst_auto.native.load_records import _horizon_body, _horizon_check_name, _horizon_check_points
from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.validation import finite_number

PVGIS_HORIZON_URL = "https://re.jrc.ec.europa.eu/api/v5_3/printhorizon"
ALLOWED_HORIZON_HOSTS = frozenset({"re.jrc.ec.europa.eu"})
REQUEST_TIMEOUT_SECONDS = 30
REQUEST_DEADLINE_SECONDS = 60
MAX_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 16 * 1024
HORIZON_MIN_POINTS = 4
HORIZON_MAX_POINTS = 100
_HORIZON_SPEC_KEYS = frozenset((
    "mode", "points", "profile_name", "latitude", "longitude", "timeout_seconds", "on_error",
    "terrain_points", "n_sectors", "max_radius_m", "earth_curvature", "pvsyst_frame",
))


class HorizonFetchError(RuntimeError):
    """Transport, provider, or payload failure while retrieving a PVGIS horizon profile."""


def _clean_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _q1(value: float) -> float:
    rounded = round(float(value), 1)
    return 0.0 if rounded == 0.0 else rounded


def _num_text(value: float) -> str:
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _read_bounded(response: Any, *, max_bytes: int, deadline: float) -> bytes:
    headers = getattr(response, "headers", None)
    declared = headers.get("Content-Length") if headers is not None else None
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise HorizonFetchError(
                    f"PVGIS horizon response of {declared} bytes exceeds {max_bytes}-byte limit"
                )
        except (ValueError, TypeError):
            pass
    read = response.read1 if isinstance(response, http.client.HTTPResponse) else response.read
    chunks: list[bytes] = []
    total = 0
    while chunk := read(65536):
        total += len(chunk)
        if total > max_bytes:
            raise HorizonFetchError(f"PVGIS horizon response exceeds {max_bytes}-byte limit")
        chunks.append(chunk)
        if time.monotonic() > deadline:
            raise HorizonFetchError("PVGIS horizon response exceeded request deadline")
    return b"".join(chunks)


def _error_reason(error: urllib.error.HTTPError) -> str:
    try:
        body = error.read(MAX_ERROR_BODY_BYTES)
    except Exception:
        return "no readable error body"
    if not body:
        return "empty error body"
    text = body.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        for key in ("message", "reason", "error"):
            if isinstance(payload.get(key), str) and payload[key].strip():
                return payload[key].strip()[:200]
    return text[:200]


def _pvgis_horizon_get(
    url: str,
    params: dict[str, Any],
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[dict[str, Any], str]:
    """GET allow-listed PVGIS horizon endpoint with strict timeout and byte caps."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    if parsed.scheme != "https" or host not in ALLOWED_HORIZON_HOSTS:
        raise HorizonFetchError(f"Refusing to call non-PVGIS host {url!r}")
    request_url = url + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        request_url,
        headers={"User-Agent": "pvsyst-auto-horizon/1.0 (stdlib urllib)"},
    )
    deadline = time.monotonic() + max(float(timeout), REQUEST_DEADLINE_SECONDS)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = _read_bounded(response, max_bytes=max_bytes, deadline=deadline)
    except urllib.error.HTTPError as exc:
        raise HorizonFetchError(f"HTTP {exc.code} from {host}: {_error_reason(exc)}") from None
    except urllib.error.URLError as exc:
        raise HorizonFetchError(f"Transport failure for {host}: {exc.reason}") from None
    except TimeoutError:
        raise HorizonFetchError(f"No response from {host} within {timeout} seconds") from None
    except (http.client.HTTPException, OSError) as exc:
        raise HorizonFetchError(f"Transport failure for {host}: {type(exc).__name__}: {exc}") from None

    try:
        raw_text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HorizonFetchError(f"Invalid UTF-8 from {host} at byte {exc.start}") from None
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HorizonFetchError(f"Invalid JSON from {host}: {exc.msg} at position {exc.pos}") from None
    if not isinstance(payload, dict):
        raise HorizonFetchError(f"Expected a JSON object from {host}")
    if payload.get("error") is True:
        raise HorizonFetchError(f"PVGIS error from {host}: {payload.get('reason', 'unknown error')}")
    return payload, request_url


def pvgis_to_pvsyst_azimuth(az_deg: float, latitude: float) -> float:
    """Convert PVGIS azimuth (0=South, +90=West, -90=East) into PVsyst hemisphere azimuth."""
    az = float(az_deg)
    lat = float(latitude)
    raw = az if lat >= 0.0 else (180.0 - az)
    wrapped = ((raw + 180.0) % 360.0) - 180.0
    if abs(wrapped + 180.0) < 1e-9 and raw > 0.0:
        wrapped = 180.0
    return 0.0 if abs(wrapped) < 1e-9 else wrapped


def _downsample_points(points: list[list[float]], limit: int = HORIZON_MAX_POINTS) -> list[list[float]]:
    n = len(points)
    if n <= limit:
        return points
    keep = {0, n - 1}
    peaks = [
        i for i in range(1, n - 1)
        if points[i][1] >= points[i - 1][1]
        and points[i][1] >= points[i + 1][1]
        and points[i][1] > min(points[i - 1][1], points[i + 1][1])
    ]
    if len(peaks) >= limit - 2:
        ranked = sorted(peaks, key=lambda idx: (-points[idx][1], idx))[: limit - 2]
        keep.update(ranked)
    else:
        keep.update(peaks)
        remaining = [i for i in range(1, n - 1) if i not in keep]
        need = limit - len(keep)
        if need > 0 and remaining:
            if len(remaining) <= need:
                keep.update(remaining)
            else:
                for slot in range(need):
                    pos = int(round(slot * (len(remaining) - 1) / max(1, need - 1)))
                    keep.add(remaining[pos])
    return [points[i] for i in sorted(keep)]


def convert_pvgis_horizon_points(raw_profile: list[dict[str, Any]], *, latitude: float) -> list[list[float]]:
    """Convert PVGIS outputs.horizon_profile entries into monotonic 0.1-deg [azimuth, height] points."""
    if not isinstance(raw_profile, list) or not raw_profile:
        raise HorizonFetchError("PVGIS horizon_profile must be a non-empty list")
    lat = finite_number(latitude, "latitude", minimum=-90.0, maximum=90.0)
    by_az: dict[float, float] = {}
    for idx, item in enumerate(raw_profile):
        if not isinstance(item, dict):
            raise HorizonFetchError(f"PVGIS horizon_profile[{idx}] must be an object")
        raw_az = item.get("A") if "A" in item else item.get("A_hor")
        raw_h = item.get("H_hor")
        if raw_az is None or raw_h is None:
            raise HorizonFetchError(f"PVGIS horizon_profile[{idx}] missing A or H_hor")
        try:
            az_val = finite_number(raw_az, f"horizon_profile[{idx}].A")
            h_val = finite_number(raw_h, f"horizon_profile[{idx}].H_hor", maximum=90.0)
        except ValueError as exc:
            raise HorizonFetchError(str(exc)) from None
        # Small negative elevation values can appear in DEM lookups over sea/valleys; clamp to 0.
        clamped_h = _q1(max(0.0, h_val))
        pvsyst_az = _q1(pvgis_to_pvsyst_azimuth(az_val, lat))
        if pvsyst_az < -180.0:
            pvsyst_az = -180.0
        elif pvsyst_az > 180.0:
            pvsyst_az = 180.0
        prev = by_az.get(pvsyst_az)
        by_az[pvsyst_az] = clamped_h if prev is None else max(prev, clamped_h)

    if -180.0 in by_az and 180.0 not in by_az:
        by_az[180.0] = by_az[-180.0]
    elif 180.0 in by_az and -180.0 not in by_az:
        by_az[-180.0] = by_az[180.0]

    ordered = [[_clean_zero(az), _clean_zero(by_az[az])] for az in sorted(by_az)]
    if len(ordered) < HORIZON_MIN_POINTS:
        raise HorizonFetchError(
            f"PVGIS horizon profile produced {len(ordered)} points; need at least {HORIZON_MIN_POINTS}"
        )
    return _downsample_points(ordered, HORIZON_MAX_POINTS)


def _default_pvgis_profile_name(latitude: float, longitude: float) -> str:
    label = f"PVGIS Horizon ({latitude:.4f}, {longitude:.4f})"
    while len(label.encode("utf-8")) > 80:
        label = label[:-1]
    return label


def _horizon_cache_file(cache_dir: Path | None, latitude: float, longitude: float) -> Path | None:
    if cache_dir is None:
        return None
    return cache_dir / f"pvgis_v53_{latitude:.4f}_{longitude:.4f}.json"


def _is_contained_cache_dir(candidate: Path, boundary: Path) -> bool:
    """Verify ``candidate`` stays inside ``boundary`` with no symlink/junction ancestor."""
    from pvsyst_auto.project.paths import is_reparse_point
    try:
        if boundary.is_symlink() or is_reparse_point(boundary):
            return False
        root_resolved = boundary.resolve()
        cand_resolved = candidate.resolve(strict=False)
        if not cand_resolved.is_relative_to(root_resolved):
            return False
        rel_parts = candidate.relative_to(boundary).parts
        cur = boundary
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink() or is_reparse_point(cur):
                return False
        return True
    except (OSError, ValueError):
        return False


def _resolve_workspace_horizon_cache_with_boundary(workspace: Path) -> tuple[Path | None, Path | None]:
    try:
        from pvsyst_auto.project.paths import workspace_state_dir
        state_dir = workspace_state_dir(workspace, create=True)
        if state_dir is not None:
            cand = state_dir / "horizon-cache"
            if not _is_contained_cache_dir(cand, state_dir):
                raise ValueError("unsafe horizon-cache directory")
            return cand, state_dir
    except (OSError, ValueError, RuntimeError) as exc:
        raise HorizonFetchError(f"Cannot resolve PVGIS horizon cache location: {exc}") from exc
    ud = workspace / "UserData"
    cand = ud / ".horizon_cache"
    if ud.is_dir() and _is_contained_cache_dir(cand, workspace):
        return cand, workspace
    return None, None


def _resolve_workspace_horizon_cache(workspace: Path) -> Path | None:
    return _resolve_workspace_horizon_cache_with_boundary(workspace)[0]


def _safe_cache_read(cache_dir: Path, cache_file: Path, max_bytes: int, *, boundary: Path | None = None) -> dict[str, Any] | None:
    from pvsyst_auto.project.paths import is_reparse_point
    try:
        if boundary is not None and not _is_contained_cache_dir(cache_dir, boundary):
            return None
        if cache_dir.parent.is_symlink() or is_reparse_point(cache_dir.parent):
            return None
        if cache_dir.is_symlink() or is_reparse_point(cache_dir):
            return None
        if not cache_file.is_file() or cache_file.is_symlink() or is_reparse_point(cache_file):
            return None
        if cache_file.resolve().parent != cache_dir.resolve():
            return None
        with cache_file.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        cached = json.loads(raw.decode("utf-8"))
        return cached if isinstance(cached, dict) else None
    except (OSError, ValueError):
        return None


def _safe_cache_write(cache_dir: Path, cache_file: Path, payload: dict[str, Any], *, boundary: Path | None = None) -> None:
    import os
    import tempfile
    from pvsyst_auto.project.paths import is_reparse_point
    tmp_path: Path | None = None
    try:
        if boundary is not None and not _is_contained_cache_dir(cache_dir, boundary):
            return
        if cache_dir.parent.is_symlink() or is_reparse_point(cache_dir.parent):
            return
        if cache_dir.exists() and (cache_dir.is_symlink() or is_reparse_point(cache_dir)):
            return
        cache_dir.mkdir(parents=True, exist_ok=True)
        if boundary is not None and not _is_contained_cache_dir(cache_dir, boundary):
            return
        if cache_dir.is_symlink() or is_reparse_point(cache_dir):
            return
        if (cache_file.exists() or cache_file.is_symlink()) and (cache_file.is_symlink() or is_reparse_point(cache_file)):
            return
        dir_resolved = cache_dir.resolve()
        if cache_file.parent.resolve() != dir_resolved:
            return
        fd, tmp_name = tempfile.mkstemp(prefix=".pvgis_hz_", suffix=".tmp", dir=str(dir_resolved))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        if cache_file.is_symlink() or is_reparse_point(cache_file):
            tmp_path.unlink(missing_ok=True)
            return
        os.replace(tmp_path, dir_resolved / cache_file.name)
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _cache_matches_site(cached: dict[str, Any], latitude: float, longitude: float) -> bool:
    if cached.get("source") != "pvgis_v5_3" or cached.get("mode") not in ("profile", "none"):
        return False
    # Cache keys use four decimal places. Reject stale or transplanted entries.
    for field, requested, limit in (("latitude", latitude, 90), ("longitude", longitude, 180)):
        coord = cached.get(field)
        if type(coord) not in (int, float) or not -limit <= coord <= limit or abs(coord - requested) > 0.00005:
            return False
    if cached["mode"] == "none":
        return cached.get("points") == []
    try:
        _horizon_check_points(cached.get("points"))
    except (TypeError, ValueError):
        return False
    return True



def fetch_pvgis_horizon(
    latitude: float,
    longitude: float,
    *,
    profile_name: str | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
    cache_dir: Path | None = None,
    cache_boundary: Path | None = None,
) -> dict[str, Any]:
    """Fetch far-horizon profile from PVGIS v5.3 printhorizon (with optional local disk cache)."""
    lat = finite_number(latitude, "latitude", minimum=-90.0, maximum=90.0)
    lon = finite_number(longitude, "longitude", minimum=-180.0, maximum=180.0)
    req_timeout = finite_number(timeout, "timeout", minimum=1.0, maximum=60.0)
    if type(max_bytes) is not int or not 1024 <= max_bytes <= 10 * 1024 * 1024:
        raise ValueError("max_bytes must be an integer in 1024..10485760")
    resolved_name = _horizon_check_name(
        profile_name if profile_name is not None else _default_pvgis_profile_name(lat, lon)
    )
    cache_file = _horizon_cache_file(cache_dir, lat, lon)
    if cache_dir is not None and cache_file is not None:
        cached = _safe_cache_read(cache_dir, cache_file, max_bytes, boundary=cache_boundary)
        if isinstance(cached, dict) and _cache_matches_site(cached, lat, lon):
            cached = dict(cached)
            if cached["mode"] == "profile":
                cached["profile_name"] = resolved_name
            cached["cache_hit"] = True
            return cached
    params = {"lat": _num_text(lat), "lon": _num_text(lon), "outputformat": "json"}
    payload, request_url = _pvgis_horizon_get(
        PVGIS_HORIZON_URL, params, timeout=req_timeout, max_bytes=max_bytes,
    )
    outputs = payload.get("outputs")
    if not isinstance(outputs, dict) or "horizon_profile" not in outputs:
        raise HorizonFetchError("PVGIS printhorizon response missing outputs.horizon_profile")
    points = convert_pvgis_horizon_points(outputs["horizon_profile"], latitude=lat)
    heights = [pt[1] for pt in points]
    if not any(h > 0.0 for h in heights):
        res: dict[str, Any] = {
            "mode": "none",
            "is_flat": True,
            "profile_name": None,
            "points": [],
            "point_count": 0,
            "max_elevation_deg": 0.0,
            "mean_elevation_deg": 0.0,
            "source": "pvgis_v5_3",
            "latitude": lat,
            "longitude": lon,
            "request_url": request_url,
            "cache_hit": False,
            "warnings": ["PVGIS returned an all-zero flat horizon; no PVObject_Horizon block was written."],
        }
    else:
        _horizon_check_points(points)
        res = {
            "mode": "profile",
            "is_flat": False,
            "profile_name": resolved_name,
            "points": points,
            "point_count": len(points),
            "max_elevation_deg": round(max(heights), 1),
            "mean_elevation_deg": round(sum(heights) / len(heights), 2),
            "source": "pvgis_v5_3",
            "latitude": lat,
            "longitude": lon,
            "request_url": request_url,
            "cache_hit": False,
            "warnings": [],
        }
    if cache_dir is not None and cache_file is not None:
        _safe_cache_write(cache_dir, cache_file, res, boundary=cache_boundary)
    return res


def read_site_coordinates(site_path: Path) -> tuple[float, float] | None:
    """Safely read (latitude, longitude) from a workspace .SIT file without raising."""
    try:
        if not site_path.is_file():
            return None
        text = site_path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return None
    lat = lon = None
    for line in text.splitlines():
        if m := FIELD.fullmatch(line.strip()):
            if m[1] == "Latitude":
                try:
                    lat = float(m[2])
                except ValueError:
                    return None
            elif m[1] == "Longitude":
                try:
                    lon = float(m[2])
                except ValueError:
                    return None
    if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def normalize_horizon_spec(raw: Any) -> dict[str, Any]:
    """Validate and normalize an explicit horizon request dict without network I/O."""
    if not isinstance(raw, dict):
        raise ValueError("horizon configuration must be an object")
    if extra := sorted(set(raw) - _HORIZON_SPEC_KEYS):
        raise ValueError(f"Unknown horizon field(s): {', '.join(extra)}")
    mode = raw.get("mode", "points")
    if mode not in ("none", "points", "pvgis", "dem_local", "auto"):
        raise ValueError("horizon.mode must be 'none', 'points', 'pvgis', 'dem_local', or 'auto'")
    if mode == "none":
        if set(raw) - {"mode"}:
            raise ValueError("horizon.mode='none' accepts no additional fields")
        return {"mode": "none", "source": "none", "profile_name": None, "points": []}
    if mode == "points":
        for bad in ("latitude", "longitude", "timeout_seconds", "on_error", "terrain_points", "n_sectors", "max_radius_m"):
            if bad in raw:
                raise ValueError(f"horizon.{bad} is not valid for mode='points'")
        raw_points = raw.get("points")
        if raw_points is None:
            raise ValueError("horizon.mode='points' requires points")
        checked = _horizon_check_points(raw_points)
        name = _horizon_check_name(raw.get("profile_name", "Custom Horizon"))
        return {
            "mode": "profile",
            "source": "explicit_points",
            "profile_name": name,
            "points": [[x, y] for x, y in checked],
        }
    if "points" in raw:
        raise ValueError("horizon.points is only valid for mode='points'")
    if mode in ("dem_local", "auto"):
        raw_tpts = raw.get("terrain_points")
        tpts_norm = None
        if raw_tpts is not None:
            if not isinstance(raw_tpts, (list, tuple)) or len(raw_tpts) < 3:
                raise ValueError("horizon.terrain_points must contain at least 3 [x, y, z] points")
            tpts_norm = []
            for index, point in enumerate(raw_tpts):
                if not isinstance(point, (list, tuple)) or len(point) != 3:
                    raise ValueError(f"horizon.terrain_points[{index}] must be an [x, y, z] triple")
                tpts_norm.append([finite_number(v, f"terrain_points[{index}].{axis}")
                                  for axis, v in zip("xyz", point)])
        n_sec = int(raw.get("n_sectors", 36))
        if not 4 <= n_sec <= 96:
            raise ValueError("horizon.n_sectors must be in 4..96")
        max_r = finite_number(raw.get("max_radius_m", 50_000.0), "horizon.max_radius_m", minimum=10.0, maximum=200_000.0)
        profile_name = _horizon_check_name(raw["profile_name"]) if raw.get("profile_name") is not None else None
        has_lat, has_lon = "latitude" in raw, "longitude" in raw
        if has_lat != has_lon:
            raise ValueError("horizon.latitude and horizon.longitude must be supplied together")
        lat = finite_number(raw["latitude"], "horizon.latitude", minimum=-90.0, maximum=90.0) if has_lat else None
        lon = finite_number(raw["longitude"], "horizon.longitude", minimum=-180.0, maximum=180.0) if has_lon else None
        timeout = (
            finite_number(raw["timeout_seconds"], "horizon.timeout_seconds", minimum=1.0, maximum=60.0)
            if raw.get("timeout_seconds") is not None else float(REQUEST_TIMEOUT_SECONDS)
        )
        on_error = raw.get("on_error")
        if on_error is not None and on_error not in ("fail", "warn_flat"):
            raise ValueError("horizon.on_error must be 'fail' or 'warn_flat'")
        return {
            "mode": mode,
            "source": "dem_local" if mode == "dem_local" else "auto_dem_first",
            "terrain_points": tpts_norm,
            "n_sectors": n_sec,
            "max_radius_m": max_r,
            "earth_curvature": bool(raw.get("earth_curvature", True)),
            "pvsyst_frame": bool(raw.get("pvsyst_frame", False)),
            "latitude": lat,
            "longitude": lon,
            "profile_name": profile_name,
            "timeout_seconds": timeout,
            "on_error": on_error or "fail",
        }
    has_lat, has_lon = "latitude" in raw, "longitude" in raw
    if has_lat != has_lon:
        raise ValueError("horizon.latitude and horizon.longitude must be supplied together")
    lat = finite_number(raw["latitude"], "horizon.latitude", minimum=-90.0, maximum=90.0) if has_lat else None
    lon = finite_number(raw["longitude"], "horizon.longitude", minimum=-180.0, maximum=180.0) if has_lon else None
    profile_name = _horizon_check_name(raw["profile_name"]) if raw.get("profile_name") is not None else None
    timeout = (
        finite_number(raw["timeout_seconds"], "horizon.timeout_seconds", minimum=1.0, maximum=60.0)
        if raw.get("timeout_seconds") is not None else float(REQUEST_TIMEOUT_SECONDS)
    )
    on_error = raw.get("on_error")
    if on_error is not None and on_error not in ("fail", "warn_flat"):
        raise ValueError("horizon.on_error must be 'fail' or 'warn_flat'")
    return {
        "mode": "pvgis",
        "source": "pvgis_v5_3",
        "latitude": lat,
        "longitude": lon,
        "profile_name": profile_name,
        "timeout_seconds": timeout,
        "on_error": on_error or "fail",
    }


def build_pvgis_horizon_plan(
    latitude: float | None,
    longitude: float | None,
    *,
    profile_name: str | None = None,
    coordinate_source: str = "explicit",
) -> dict[str, Any]:
    """Build a zero-network dry-run preview plan for PVGIS printhorizon acquisition."""
    request_url = None
    if latitude is not None and longitude is not None:
        params = {"lat": _num_text(latitude), "lon": _num_text(longitude), "outputformat": "json"}
        request_url = PVGIS_HORIZON_URL + "?" + urllib.parse.urlencode(params)
    return {
        "mode": "pvgis",
        "source": "pvgis_v5_3",
        "endpoint": PVGIS_HORIZON_URL,
        "coordinate_source": coordinate_source,
        "latitude": latitude,
        "longitude": longitude,
        "profile_name": profile_name or (
            _default_pvgis_profile_name(latitude, longitude)
            if latitude is not None and longitude is not None else None
        ),
        "request_url": request_url,
    }


def resolve_design_horizon(
    *,
    workspace: Path,
    horizon_spec: dict[str, Any] | None,
    weather_spec: dict[str, Any],
    sit_name: str,
    acquired_location: dict[str, Any] | None = None,
    dry_run: bool = True,
    terrain_points: list[list[float]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve optional horizon config for design flows; zero network calls unless opt-in and live."""
    fetch_flag = bool(weather_spec.get("fetch_horizon"))
    norm = normalize_horizon_spec(horizon_spec) if horizon_spec is not None else None
    if norm is None and not fetch_flag:
        return None, None
    if norm is not None and norm["mode"] == "none":
        return norm, norm
    if norm is not None and norm["mode"] == "profile":
        return norm, norm
    if norm is not None and norm["mode"] in ("dem_local", "auto"):
        dem_pts = norm.get("terrain_points") or terrain_points
        if dem_pts and len(dem_pts) >= 3:
            from pvsyst_auto.weather._horizon_dem import extract_dem_horizon_360
            dem_res = extract_dem_horizon_360(
                dem_pts,
                n_sectors=int(norm.get("n_sectors", 36)),
                max_radius_m=float(norm.get("max_radius_m", 50_000.0)),
                earth_curvature=bool(norm.get("earth_curvature", True)),
                pvsyst_frame=bool(norm.get("pvsyst_frame", False)),
                profile_name=str(norm.get("profile_name") or "Local DEM Horizon"),
            )
            if dem_res.get("usable_samples", 0) > 0:
                return (dem_res if dem_res["mode"] == "profile" else {"mode": "none"}), dem_res
            if norm["mode"] == "dem_local":
                raise HorizonFetchError("horizon.mode='dem_local' found zero far-field DEM points within [min_radius_m, max_radius_m]")
        if norm["mode"] == "dem_local":
            raise HorizonFetchError("horizon.mode='dem_local' requires horizon.terrain_points or ground_layout terrain points")

    lat = lon = None
    coord_source = "unresolved"
    if norm is not None and norm.get("latitude") is not None:
        lat, lon, coord_source = float(norm["latitude"]), float(norm["longitude"]), "horizon"
    elif isinstance(acquired_location, dict) and acquired_location.get("latitude") is not None and acquired_location.get("longitude") is not None:
        lat, lon, coord_source = float(acquired_location["latitude"]), float(acquired_location["longitude"]), "weather_acquisition"
    elif weather_spec.get("latitude") is not None and weather_spec.get("longitude") is not None:
        lat, lon, coord_source = float(weather_spec["latitude"]), float(weather_spec["longitude"]), "weather"
    elif sit_name:
        if (coords := read_site_coordinates(workspace_file(workspace, "Sites", sit_name, ".SIT"))) is not None:
            lat, lon, coord_source = coords[0], coords[1], "site_file"

    profile_name = norm.get("profile_name") if norm is not None else None
    timeout = float(norm.get("timeout_seconds") or REQUEST_TIMEOUT_SECONDS) if norm is not None else float(REQUEST_TIMEOUT_SECONDS)
    on_error = (norm.get("on_error") or "fail") if norm is not None else "warn_flat"
    if (lat is None or lon is None) and (not dry_run or weather_spec.get("mode", "existing") in ("existing", "synthetic_from_site")):
        raise HorizonFetchError("Could not resolve site latitude/longitude for PVGIS horizon fetch")
    if dry_run:
        return None, build_pvgis_horizon_plan(lat, lon, profile_name=profile_name, coordinate_source=coord_source)
    cache_dir, cache_boundary = _resolve_workspace_horizon_cache_with_boundary(workspace)
    try:
        fetched = fetch_pvgis_horizon(lat, lon, profile_name=profile_name, timeout=timeout, cache_dir=cache_dir, cache_boundary=cache_boundary)
    except HorizonFetchError as exc:
        if on_error != "warn_flat":
            raise
        fallback = {
            "mode": "none",
            "is_flat": True,
            "fallback_used": True,
            "profile_name": None,
            "points": [],
            "point_count": 0,
            "source": "pvgis_v5_3_fallback_flat",
            "latitude": lat,
            "longitude": lon,
            "warnings": [
                f"PVGIS horizon fetch failed ({exc}); degraded gracefully to flat horizon (no PVObject_Horizon written)."
            ],
        }
        return {"mode": "none"}, fallback
    return (fetched if fetched["mode"] == "profile" else {"mode": "none"}), fetched


def render_horizon_lines(horizon: dict[str, Any], *, indent: str = "  ") -> list[str]:
    """Render PVObject_Horizon=pvHorizon lines (without trailing EOLs) for synthesize.py."""
    if not isinstance(horizon, dict):
        raise ValueError("horizon must be an object")
    if horizon.get("mode") == "points":
        norm = normalize_horizon_spec(horizon)
        name, pts = norm["profile_name"], norm["points"]
    elif horizon.get("mode") == "profile":
        pts = _horizon_check_points(horizon.get("points"))
        name = _horizon_check_name(horizon.get("profile_name") or "Custom Horizon")
        pts = [[x, y] for x, y in pts]
    else:
        raise ValueError("render_horizon_lines requires horizon mode 'profile' or 'points'")
    raw = _horizon_body(indent, name, pts, "\n")
    return [ln.rstrip("\n") for ln in raw]

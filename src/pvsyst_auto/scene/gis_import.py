"""Zero-dependency KML/KMZ/GeoJSON site redline + exclusion parser and zero-key Open-Meteo Auto-DEM fetcher."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zipfile

from pvsyst_auto.project.paths import is_reparse_point, workspace_file
from pvsyst_auto.scene.exclusions import polygon_area, validate_exclusion_zones
from pvsyst_auto.scene.terrain import project_lonlat_to_enu

_EARTH_R_M = 6371000.0
_MAX_GIS_BYTES = 20 * 1024 * 1024  # 20 MB safety ceiling
_MAX_KMZ_ENTRIES = 100
_MAX_KMZ_RATIO = 50.0
_MAX_XML_DEPTH = 64
_DEFAULT_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "excl", "exclude", "exclusion", "setback", "buffer", "no-build", "nobuild", "keepout",
    "road", "highway", "river", "stream", "pond", "lake", "water", "wetland", "building", "house",
    "obstacle", "tree", "substation", "tower", "pylon",
    "禁建", "避让", "退让", "障碍", "水体", "池塘", "河流", "道路", "建筑", "房屋", "树木", "不可用",
)
_OPEN_METEO_ELEV_URL = "https://api.open-meteo.com/v1/elevation"


def _signed_area_2d(poly: list[tuple[float, float]]) -> float:
    acc = 0.0
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def _shoelace_centroid_lonlat(ring: list[tuple[float, float, float, bool]]) -> tuple[float, float]:
    """Compute area-weighted centroid of a WGS84 ring (wrapping dlon smoothly across the antimeridian)."""
    lon0 = ring[0][0]
    unwrapped = [((((p[0] - lon0 + 180.0) % 360.0) - 180.0) + lon0, p[1]) for p in ring]
    n = len(unwrapped)
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x1, y1 = unwrapped[i]
        x2, y2 = unwrapped[(i + 1) % n]
        cross = x1 * y2 - x2 * y1
        area2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(area2) > 1e-14:
        c_lon = cx / (3.0 * area2)
        c_lat = cy / (3.0 * area2)
    else:
        c_lon = sum(p[0] for p in unwrapped) / n
        c_lat = sum(p[1] for p in unwrapped) / n
    c_lon = ((c_lon + 180.0) % 360.0) - 180.0
    return c_lon, c_lat


def _clean_ring_lonlatz(raw_coords: list[tuple[float, float, float, bool]]) -> list[tuple[float, float, float, bool]]:
    """Deduplicate consecutive vertices and drop closing duplicate while validating WGS84 bounds."""
    out: list[tuple[float, float, float, bool]] = []
    for lon, lat, z, has_z in raw_coords:
        if not (math.isfinite(lon) and math.isfinite(lat) and math.isfinite(z)):
            raise ValueError("GIS coordinates must be finite numbers")
        if not (-180.0 <= lon <= 180.0 and -85.0 <= lat <= 85.0):
            raise ValueError(f"GIS coordinate out of WGS84 bounds: lon={lon}, lat={lat}")
        if out and abs(out[-1][0] - lon) < 1e-10 and abs(out[-1][1] - lat) < 1e-10:
            continue
        out.append((lon, lat, z, has_z))
    if len(out) >= 2 and abs(out[0][0] - out[-1][0]) < 1e-10 and abs(out[0][1] - out[-1][1]) < 1e-10:
        out.pop()
    return out


def _is_exclusion_name(label: str, keywords: tuple[str, ...]) -> bool:
    low = label.strip().lower()
    if not low:
        return False
    return any(kw in low for kw in keywords)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _reject_xml_dtd_and_entities(xml_bytes: bytes) -> None:
    """Reject any XML DOCTYPE/ENTITY declaration regardless of encoding (UTF-8/UTF-16) or preamble length."""
    parser = expat.ParserCreate()

    def _forbid(*_args: Any) -> None:
        raise ValueError("KML files containing XML DOCTYPE/ENTITY declarations are rejected for security")

    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    try:
        parser.Parse(xml_bytes, True)
    except ValueError:
        raise
    except expat.ExpatError as exc:
        raise ValueError(f"Malformed KML XML: {exc}") from exc


def _parse_kml_coord_text(text: str) -> list[tuple[float, float, float, bool]]:
    pts: list[tuple[float, float, float, bool]] = []
    for tok in re.split(r"\s+", text.strip()):
        if not tok:
            continue
        parts = tok.split(",")
        if len(parts) < 2:
            raise ValueError(f"Invalid KML coordinate tuple: {tok!r}")
        lon = float(parts[0])
        lat = float(parts[1])
        has_z = len(parts) >= 3 and bool(parts[2].strip())
        alt = float(parts[2]) if has_z else 0.0
        pts.append((lon, lat, alt, has_z))
    return _clean_ring_lonlatz(pts)


def _extract_kml_polygons(kml_bytes: bytes, keywords: tuple[str, ...]) -> tuple[list[dict[str, Any]], list[tuple[float, float, float, bool]]]:
    if len(kml_bytes) > _MAX_GIS_BYTES:
        raise ValueError(f"KML payload exceeds {_MAX_GIS_BYTES // (1024 * 1024)} MB safety limit")
    _reject_xml_dtd_and_entities(kml_bytes)
    try:
        root = ET.fromstring(kml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed KML XML: {exc}") from exc

    polygons: list[dict[str, Any]] = []
    extra_points_3d: list[tuple[float, float, float, bool]] = []

    def _walk(elem: ET.Element, ancestry: list[str], depth: int = 0) -> None:
        if depth > _MAX_XML_DEPTH:
            raise ValueError(f"KML XML nesting depth exceeds {_MAX_XML_DEPTH}")
        tag = _strip_ns(elem.tag)
        cur_ancestry = ancestry
        if tag in ("Document", "Folder", "Placemark"):
            nm_el = next((c for c in elem if _strip_ns(c.tag) == "name"), None)
            nm = (nm_el.text or "").strip() if nm_el is not None else ""
            if nm:
                cur_ancestry = [*ancestry, nm]
        if tag == "Polygon":
            label = " / ".join(cur_ancestry)
            alt_mode_el = next((c for c in elem if _strip_ns(c.tag) == "altitudeMode"), None)
            alt_mode = (alt_mode_el.text or "clampToGround").strip() if alt_mode_el is not None else "clampToGround"
            outer_ring: list[tuple[float, float, float, bool]] | None = None
            inner_rings: list[list[tuple[float, float, float, bool]]] = []
            for child in elem:
                ctag = _strip_ns(child.tag)
                if ctag == "outerBoundaryIs":
                    for sub in child.iter():
                        if _strip_ns(sub.tag) == "coordinates" and sub.text:
                            ring = _parse_kml_coord_text(sub.text)
                            if len(ring) >= 3:
                                outer_ring = ring
                elif ctag == "innerBoundaryIs":
                    for sub in child.iter():
                        if _strip_ns(sub.tag) == "coordinates" and sub.text:
                            ring = _parse_kml_coord_text(sub.text)
                            if len(ring) >= 3:
                                inner_rings.append(ring)
            if outer_ring is not None:
                polygons.append({
                    "label": label,
                    "altitude_mode": alt_mode,
                    "is_exclusion": _is_exclusion_name(label, keywords),
                    "outer": outer_ring,
                    "inners": inner_rings,
                })
            return
        if tag == "Point":
            alt_mode_el = next((c for c in elem if _strip_ns(c.tag) == "altitudeMode"), None)
            alt_mode = (alt_mode_el.text or "clampToGround").strip() if alt_mode_el is not None else "clampToGround"
            if alt_mode.lower() in ("relativetoground", "relativetoseafloor"):
                return
            for sub in elem.iter():
                if _strip_ns(sub.tag) == "coordinates" and sub.text:
                    for pt in _parse_kml_coord_text(sub.text):
                        if pt[3] and (alt_mode.lower() != "clamptoground" or abs(pt[2]) > 1e-6):
                            extra_points_3d.append(pt)
            return
        for child in elem:
            _walk(child, cur_ancestry, depth + 1)

    _walk(root, [], 0)
    return polygons, extra_points_3d


def _read_kmz_kml_bytes(kmz_path: Path) -> bytes:
    try:
        zf_ctx = zipfile.ZipFile(kmz_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupt or invalid KMZ archive: {exc}") from exc
    with zf_ctx as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_KMZ_ENTRIES:
            raise ValueError(f"KMZ archive has too many entries ({len(infos)} > {_MAX_KMZ_ENTRIES})")
        kml_infos: list[zipfile.ZipInfo] = []
        total_uncomp = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts or ":" in name:
                raise ValueError(f"Unsafe path inside KMZ archive: {info.filename!r}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Symlink entry rejected inside KMZ archive: {info.filename!r}")
            total_uncomp += info.file_size
            if total_uncomp > _MAX_GIS_BYTES:
                raise ValueError(f"KMZ uncompressed size exceeds {_MAX_GIS_BYTES // (1024 * 1024)} MB safety limit")
            if info.compress_size > 0 and (info.file_size / info.compress_size) > _MAX_KMZ_RATIO and info.file_size > 1_000_000:
                raise ValueError("Suspicious KMZ compression ratio rejected (zip-bomb guard)")
            if not info.is_dir() and name.lower().endswith(".kml"):
                kml_infos.append(info)
        if not kml_infos:
            raise ValueError("KMZ archive does not contain a .kml file")
        chosen = next((i for i in kml_infos if Path(i.filename).name.lower() == "doc.kml"), kml_infos[0])
        try:
            return zf.read(chosen)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Corrupt KMZ member {chosen.filename!r}: {exc}") from exc


def _extract_geojson_polygons(raw_bytes: bytes, keywords: tuple[str, ...]) -> tuple[list[dict[str, Any]], list[tuple[float, float, float, bool]]]:
    if len(raw_bytes) > _MAX_GIS_BYTES:
        raise ValueError(f"GeoJSON payload exceeds {_MAX_GIS_BYTES // (1024 * 1024)} MB safety limit")
    try:
        doc = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid GeoJSON file: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("type"), str):
        raise ValueError("GeoJSON root must be an object with a 'type' field")

    polygons: list[dict[str, Any]] = []
    extra_points_3d: list[tuple[float, float, float, bool]] = []

    def _to_ring(raw_ring: Any) -> list[tuple[float, float, float, bool]]:
        if not isinstance(raw_ring, list):
            raise ValueError("GeoJSON ring must be a coordinate list")
        pts: list[tuple[float, float, float, bool]] = []
        for c in raw_ring:
            if not isinstance(c, (list, tuple)) or len(c) < 2:
                raise ValueError("GeoJSON coordinate must have at least [lon, lat]")
            if any(isinstance(v, bool) for v in c[:3]):
                raise ValueError("GeoJSON coordinates must be numeric, not bool")
            lon, lat = float(c[0]), float(c[1])
            has_z = len(c) >= 3 and c[2] is not None
            alt = float(c[2]) if has_z else 0.0
            pts.append((lon, lat, alt, has_z))
        return _clean_ring_lonlatz(pts)

    def _handle_geom(geom: dict[str, Any] | None, label: str, is_excl: bool, depth: int = 0) -> None:
        if depth > 16 or not isinstance(geom, dict):
            return
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "Polygon" and isinstance(coords, list) and coords:
            outer = _to_ring(coords[0])
            inners = [r for raw_r in coords[1:] if len(r := _to_ring(raw_r)) >= 3]
            if len(outer) >= 3:
                polygons.append({"label": label, "is_exclusion": is_excl, "outer": outer, "inners": inners})
        elif gtype == "MultiPolygon" and isinstance(coords, list):
            for poly_coords in coords:
                if isinstance(poly_coords, list) and poly_coords:
                    outer = _to_ring(poly_coords[0])
                    inners = [r for raw_r in poly_coords[1:] if len(r := _to_ring(raw_r)) >= 3]
                    if len(outer) >= 3:
                        polygons.append({"label": label, "is_exclusion": is_excl, "outer": outer, "inners": inners})
        elif gtype == "Point" and isinstance(coords, list) and len(coords) >= 3 and coords[2] is not None:
            pt = _to_ring([coords])[0]
            if pt[3]:
                extra_points_3d.append(pt)
        elif gtype == "GeometryCollection" and isinstance(geom.get("geometries"), list):
            for sub in geom["geometries"]:
                _handle_geom(sub, label, is_excl, depth + 1)

    def _feature_label_and_excl(props: dict[str, Any] | None) -> tuple[str, bool]:
        if not isinstance(props, dict):
            return "", False
        if props.get("exclusion") is True or props.get("is_exclusion") is True:
            return str(props.get("name") or props.get("layer") or "exclusion"), True
        parts = [str(props.get(k) or "").strip() for k in ("name", "role", "layer", "type", "category") if props.get(k)]
        lbl = " / ".join(parts)
        return lbl, _is_exclusion_name(lbl, keywords)

    rtype = doc["type"]
    if rtype == "FeatureCollection":
        feats = doc.get("features")
        if not isinstance(feats, list):
            raise ValueError("GeoJSON FeatureCollection requires a 'features' list")
        for feat in feats:
            if isinstance(feat, dict):
                lbl, is_excl = _feature_label_and_excl(feat.get("properties"))
                _handle_geom(feat.get("geometry"), lbl, is_excl)
    elif rtype == "Feature":
        lbl, is_excl = _feature_label_and_excl(doc.get("properties"))
        _handle_geom(doc.get("geometry"), lbl, is_excl)
    else:
        _handle_geom(doc, "", False)

    return polygons, extra_points_3d


def _enu_to_lonlat(x_m: float, y_m: float, origin_lon: float, origin_lat: float) -> tuple[float, float]:
    cos_lat0 = max(1e-6, math.cos(math.radians(origin_lat)))
    lat = origin_lat + math.degrees(y_m / _EARTH_R_M)
    lon = origin_lon + math.degrees(x_m / (_EARTH_R_M * cos_lat0))
    lon = ((lon + 180.0) % 360.0) - 180.0
    return lon, lat


def _dem_cache_path(coords_latlon: list[tuple[float, float]], state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        base_root = Path(state_dir)
    else:
        raw_env = os.environ.get("PVSYST_STATE_DIR", "").strip()
        if raw_env:
            env_path = Path(raw_env).expanduser()
            if is_reparse_point(env_path):
                raise ValueError("PVSYST_STATE_DIR must not be a symlink or reparse point")
            base_root = env_path.resolve(strict=False)
        else:
            base_root = Path(tempfile.gettempdir()) / "pvsyst_cli_mcp_state"
    base = base_root / "dem_cache"
    sig_str = ";".join(f"{lat:.6f},{lon:.6f}" for lat, lon in coords_latlon)
    digest = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()[:24]
    return base / f"om_elev_{digest}.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_dem_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def fetch_open_meteo_dem_grid(
    *,
    origin_lon: float,
    origin_lat: float,
    min_x_m: float,
    max_x_m: float,
    min_y_m: float,
    max_y_m: float,
    grid_dim: int = 9,
    offline: bool = False,
    state_dir: Path | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Fetch (or read from disk cache) a zero-key Open-Meteo Elevation DEM grid in local ENU meters."""
    if not (-180.0 <= origin_lon <= 180.0 and -85.0 <= origin_lat <= 85.0):
        raise ValueError(f"Auto-DEM origin out of bounds: lon={origin_lon}, lat={origin_lat}")
    if isinstance(grid_dim, bool) or not isinstance(grid_dim, int) or not 3 <= grid_dim <= 15:
        raise ValueError("dem_grid_dim must be an integer in [3, 15]")
    if type(offline) is not bool:
        raise ValueError("offline must be a boolean")

    span_x = max(10.0, max_x_m - min_x_m)
    span_y = max(10.0, max_y_m - min_y_m)
    pad_x = 0.10 * span_x
    pad_y = 0.10 * span_y
    x0, x1 = min_x_m - pad_x, max_x_m + pad_x
    y0, y1 = min_y_m - pad_y, max_y_m + pad_y

    enu_xy: list[tuple[float, float]] = []
    latlon: list[tuple[float, float]] = []
    for iy in range(grid_dim):
        y = y0 + (y1 - y0) * (iy / (grid_dim - 1))
        for ix in range(grid_dim):
            x = x0 + (x1 - x0) * (ix / (grid_dim - 1))
            lon, lat = _enu_to_lonlat(x, y, origin_lon, origin_lat)
            enu_xy.append((round(x, 3), round(y, 3)))
            latlon.append((round(lat, 6), round(lon, 6)))

    cache_file = _dem_cache_path(latlon, state_dir=state_dir)
    cached_hit = False
    elevs: list[float] | None = None
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            raw_e = cached.get("elevation") if isinstance(cached, dict) else None
            if (
                isinstance(raw_e, list)
                and len(raw_e) == len(latlon)
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in raw_e)
            ):
                elevs = [float(v) for v in raw_e]
                cached_hit = True
        except (OSError, ValueError, TypeError, AttributeError):
            elevs = None

    if elevs is None:
        if offline:
            return {
                "ok": False,
                "source": "offline_cache_miss",
                "cached": False,
                "points": [],
                "cache_path": str(cache_file),
                "warning": "Auto-DEM offline/dry_run and no cached elevation grid found; skipped remote Open-Meteo fetch.",
            }
        elevs = []
        batch_size = 90
        for start in range(0, len(latlon), batch_size):
            chunk = latlon[start : start + batch_size]
            params = urllib.parse.urlencode({
                "latitude": ",".join(f"{pt[0]:.6f}" for pt in chunk),
                "longitude": ",".join(f"{pt[1]:.6f}" for pt in chunk),
            })
            req = urllib.request.Request(
                f"{_OPEN_METEO_ELEV_URL}?{params}",
                headers={"User-Agent": "pvsyst-cli-mcp/0.42.0 (auto-dem)"},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
                return {
                    "ok": False,
                    "source": "open_meteo_error",
                    "cached": False,
                    "points": [],
                    "cache_path": str(cache_file),
                    "warning": f"Open-Meteo Elevation API request failed: {exc}",
                }
            chunk_e = payload.get("elevation") if isinstance(payload, dict) else None
            if not isinstance(chunk_e, list) or len(chunk_e) != len(chunk):
                return {
                    "ok": False,
                    "source": "open_meteo_error",
                    "cached": False,
                    "points": [],
                    "cache_path": str(cache_file),
                    "warning": "Open-Meteo Elevation API returned unexpected elevation payload",
                }
            for val in chunk_e:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    return {
                        "ok": False,
                        "source": "open_meteo_error",
                        "cached": False,
                        "points": [],
                        "cache_path": str(cache_file),
                        "warning": "Open-Meteo Elevation API returned non-finite elevation",
                    }
                elevs.append(float(val))
        try:
            _atomic_write_json(cache_file, {
                "source": "open_meteo_elevation",
                "origin_lon": origin_lon,
                "origin_lat": origin_lat,
                "grid_dim": grid_dim,
                "elevation": elevs,
            })
        except OSError:
            pass

    z_min = min(elevs)
    z_max = max(elevs)
    pts = [[x, y, round(z - z_min, 3)] for (x, y), z in zip(enu_xy, elevs)]
    return {
        "ok": True,
        "source": "open_meteo_elevation_cache" if cached_hit else "open_meteo_elevation",
        "cached": cached_hit,
        "points": pts,
        "point_count": len(pts),
        "grid_dim": grid_dim,
        "min_elevation_m": round(z_min, 2),
        "max_elevation_m": round(z_max, 2),
        "relief_m": round(z_max - z_min, 2),
        "cache_path": str(cache_file),
    }


def parse_gis_site(
    workspace: Path | None,
    gis_name: str,
    *,
    exclusion_keywords: list[str] | tuple[str, ...] | None = None,
    auto_dem: bool = False,
    dem_grid_dim: int = 9,
    offline: bool = False,
    state_dir: Path | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Parse a workspace `.kml`, `.kmz`, or `.geojson` site redline into local ENU polygon, exclusions, and optional Auto-DEM."""
    if not isinstance(gis_name, str) or not gis_name.strip():
        raise ValueError("gis_name must be a non-empty filename (.kml, .kmz, or .geojson)")
    suffix = Path(gis_name).suffix.lower()
    if suffix not in (".kml", ".kmz", ".geojson", ".json"):
        raise ValueError("gis_name must have extension .kml, .kmz, .geojson, or .json")
    if workspace is not None:
        gis_path = workspace_file(workspace, "UserData", gis_name, suffix)
    else:
        gis_path = Path(gis_name).expanduser().resolve()
    if not gis_path.is_file():
        raise FileNotFoundError(f"GIS file not found: {gis_path.name}")
    if gis_path.stat().st_size > _MAX_GIS_BYTES:
        raise ValueError(f"GIS file exceeds {_MAX_GIS_BYTES // (1024 * 1024)} MB safety limit")

    kw = tuple(str(k).strip().lower() for k in (exclusion_keywords if exclusion_keywords is not None else _DEFAULT_EXCLUSION_KEYWORDS) if str(k).strip())

    if suffix == ".kmz":
        kml_bytes = _read_kmz_kml_bytes(gis_path)
        raw_polys, extra_3d = _extract_kml_polygons(kml_bytes, kw)
        fmt = "kmz"
    elif suffix == ".kml":
        raw_polys, extra_3d = _extract_kml_polygons(gis_path.read_bytes(), kw)
        fmt = "kml"
    else:
        raw_polys, extra_3d = _extract_geojson_polygons(gis_path.read_bytes(), kw)
        fmt = "geojson"

    if not raw_polys:
        raise ValueError(f"No valid Polygon geometry found in GIS file: {gis_path.name}")

    # Never promote an exclusion zone into the buildable site parcel.
    site_candidates = [p for p in raw_polys if not p["is_exclusion"]]
    if not site_candidates:
        raise ValueError(
            f"No buildable (non-exclusion) site polygon found in GIS file {gis_path.name}; "
            "all polygons matched exclusion keywords or exclusion flags"
        )

    def _poly_area_m2(ring: list[tuple[float, float, float, bool]]) -> float:
        c_lon, c_lat = _shoelace_centroid_lonlat(ring)
        enu = project_lonlat_to_enu([(p[0], p[1], p[2]) for p in ring], origin_lon=c_lon, origin_lat=c_lat)
        return abs(_signed_area_2d([(x, y) for x, y, _ in enu]))

    primary = max(site_candidates, key=lambda p: _poly_area_m2(p["outer"]))
    origin_lon, origin_lat = _shoelace_centroid_lonlat(primary["outer"])

    primary_enu_3d = project_lonlat_to_enu([(p[0], p[1], p[2]) for p in primary["outer"]], origin_lon=origin_lon, origin_lat=origin_lat)
    site_poly_2d = [[round(x, 3), round(y, 3)] for x, y, _ in primary_enu_3d]
    if _signed_area_2d([(p[0], p[1]) for p in site_poly_2d]) < 0.0:
        site_poly_2d.reverse()
    area_m2 = round(polygon_area([(p[0], p[1]) for p in site_poly_2d]), 2)
    if area_m2 < 1.0:
        raise ValueError("GIS primary site polygon area is too small (< 1 m2)")

    warnings: list[str] = []
    dropped_parcels = len(site_candidates) - 1
    if dropped_parcels > 0:
        warnings.append(
            f"GIS file contains {len(site_candidates)} non-exclusion polygons; selected largest parcel ({area_m2:.1f} m2) "
            f"and skipped {dropped_parcels} secondary parcel(s)."
        )

    raw_exclusions: list[list[list[float]]] = []
    for ring in primary["inners"]:
        enu_in = project_lonlat_to_enu([(p[0], p[1], p[2]) for p in ring], origin_lon=origin_lon, origin_lat=origin_lat)
        raw_exclusions.append([[round(x, 3), round(y, 3)] for x, y, _ in enu_in])
    for poly in raw_polys:
        if poly is primary:
            continue
        if poly["is_exclusion"]:
            enu_ex = project_lonlat_to_enu([(p[0], p[1], p[2]) for p in poly["outer"]], origin_lon=origin_lon, origin_lat=origin_lat)
            raw_exclusions.append([[round(x, 3), round(y, 3)] for x, y, _ in enu_ex])

    excl_norm = [[[round(x, 3), round(y, 3)] for x, y in p] for p in validate_exclusion_zones(raw_exclusions)] if raw_exclusions else []
    excl_area_sum = sum(polygon_area([(pt[0], pt[1]) for pt in ex]) for ex in excl_norm)
    usable_area_m2 = round(max(0.0, area_m2 - excl_area_sum), 2)

    # Collect embedded 3D coordinates while filtering out zero-only clampToGround placeholder rings
    # (Google Earth commonly writes 0 m on inner holes/exclusion polygons alongside elevated outer rings).
    ring_candidates: list[list[tuple[float, float, float]]] = []
    for p in raw_polys:
        alt_mode_low = str(p.get("altitude_mode") or "").lower()
        if alt_mode_low in ("relativetoground", "relativetoseafloor"):
            continue
        for ring in (p["outer"], *p["inners"]):
            pts_z = [(pt[0], pt[1], pt[2]) for pt in ring if pt[3]]
            if not pts_z:
                continue
            all_zero = all(abs(pt[2]) <= 1e-6 for pt in pts_z)
            if all_zero and (alt_mode_low in ("", "clamptoground")):
                continue
            ring_candidates.append(pts_z)
    embedded_pts_lonlat = [pt for rc in ring_candidates for pt in rc] + [(pt[0], pt[1], pt[2]) for pt in extra_3d if pt[3]]
    embedded_terrain: list[list[float]] = []
    if len(embedded_pts_lonlat) >= 3:
        emb_enu = project_lonlat_to_enu(embedded_pts_lonlat, origin_lon=origin_lon, origin_lat=origin_lat)
        zs = [p[2] for p in emb_enu]
        z_min_emb = min(zs)
        if max(zs) - z_min_emb > 0.05:
            embedded_terrain = [[round(x, 3), round(y, 3), round(z - z_min_emb, 3)] for x, y, z in emb_enu]

    xs = [p[0] for p in site_poly_2d]
    ys = [p[1] for p in site_poly_2d]
    terrain_points: list[list[float]] = []
    dem_meta: dict[str, Any] | None = None

    if auto_dem:
        dem = fetch_open_meteo_dem_grid(
            origin_lon=origin_lon,
            origin_lat=origin_lat,
            min_x_m=min(xs),
            max_x_m=max(xs),
            min_y_m=min(ys),
            max_y_m=max(ys),
            grid_dim=dem_grid_dim,
            offline=offline,
            state_dir=state_dir,
            timeout_s=timeout_s,
        )
        dem_meta = {k: v for k, v in dem.items() if k != "points"}
        if dem["ok"]:
            terrain_points = dem["points"]
        else:
            if dem.get("warning"):
                warnings.append(str(dem["warning"]))
            if embedded_terrain:
                terrain_points = embedded_terrain
                dem_meta["fallback_source"] = f"{fmt}_embedded_altitude"
    elif embedded_terrain:
        terrain_points = embedded_terrain
        dem_meta = {"ok": True, "source": f"{fmt}_embedded_altitude", "point_count": len(embedded_terrain)}

    return {
        "format": fmt,
        "gis_name": gis_path.name,
        "site_polygon": site_poly_2d,
        "exclusion_zones": excl_norm,
        "centroid_lat": round(origin_lat, 6),
        "centroid_lon": round(origin_lon, 6),
        "area_m2": area_m2,
        "usable_area_m2": usable_area_m2,
        "dropped_parcel_count": dropped_parcels,
        "bbox_m": {
            "min_x": round(min(xs), 3), "max_x": round(max(xs), 3),
            "min_y": round(min(ys), 3), "max_y": round(max(ys), 3),
            "width_m": round(max(xs) - min(xs), 3), "depth_m": round(max(ys) - min(ys), 3),
        },
        "terrain_points": terrain_points,
        "dem": dem_meta,
        "warnings": warnings,
    }


def apply_gis_to_selector_site(
    workspace: Path,
    site: dict[str, Any],
    exclusions: list[Any],
    terrain: dict[str, Any] | None,
    *,
    dry_run: bool = False,
) -> tuple[list[list[float]], list[Any], dict[str, Any] | None, dict[str, Any], str]:
    """Parse site.gis_name and return (poly, merged_exclusions, terrain, updated_site, source_mode)."""
    parsed = parse_gis_site(
        workspace,
        site["gis_name"],
        exclusion_keywords=site.get("gis_exclusion_keywords"),
        auto_dem=bool(site.get("auto_dem", False)),
        dem_grid_dim=int(site.get("dem_grid_dim", 9)),
        offline=bool(site.get("offline_dem", False)) or bool(dry_run),
    )
    merged_excl = [*parsed["exclusion_zones"], *exclusions] if parsed.get("exclusion_zones") else exclusions
    eff_terrain = terrain
    if eff_terrain is None and len(parsed.get("terrain_points") or ()) >= 3:
        eff_terrain = {
            "name": f"GIS_{Path(site['gis_name']).stem}"[:40],
            "points": parsed["terrain_points"],
            "drape_tables": True,
            "follow_slope": True,
        }
    eff_site = {**site, "latitude_deg": parsed["centroid_lat"]} if site.get("latitude_deg") is None else site
    eff_site = {
        **eff_site,
        "_gis_warnings": list(parsed.get("warnings") or ()),
        "_gis_dropped_parcels": int(parsed.get("dropped_parcel_count") or 0),
    }
    return parsed["site_polygon"], merged_excl, eff_terrain, eff_site, f"gis_{parsed['format']}"

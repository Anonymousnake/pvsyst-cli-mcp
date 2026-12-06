"""Zero-dependency native ASCII AutoCAD DXF (AC1015 / R2000) general-arrangement exporter.

Emits strict AutoCAD R2000 (AC1015) ASCII DXF with full ``BLOCK_RECORD`` table, ``*Model_Space`` /
``*Paper_Space`` block definitions, entity ``330`` owner handles, and root ``OBJECTS`` dictionary.
Natively compatible with AutoCAD, ZWCAD, GstarCAD, LibreCAD, QGIS, and lossless round-trip with
``pvsyst_auto.scene.dxf_import.parse_ascii_dxf``.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.electrical_bom import normalize_table_geom
from pvsyst_auto.project.paths import safe_filename, workspace_file

# Structured engineering DXF layers: (name, ACI color index, line_type)
_STANDARD_LAYERS: tuple[tuple[str, int, str], ...] = (
    ("0", 7, "CONTINUOUS"),
    ("PV_BOUNDARY", 1, "CONTINUOUS"),
    ("PV_EXCLUSION", 6, "DASHED"),
    ("PV_TERRAIN_CONTOURS", 8, "CONTINUOUS"),
    ("PV_TABLES", 5, "CONTINUOUS"),
    ("PV_STRINGS", 4, "CONTINUOUS"),
    ("PV_COMBINERS", 30, "CONTINUOUS"),
    ("PV_INVERTERS", 3, "CONTINUOUS"),
    ("PV_CABLES_DC", 2, "CONTINUOUS"),
    ("PV_CABLES_AC", 140, "CONTINUOUS"),
    ("PV_TITLEBLOCK", 7, "CONTINUOUS"),
)

_MODEL_SPACE_OWNER = "1F"
_PAPER_SPACE_OWNER = "1B"


def _clean_dxf_text(val: Any) -> str:
    """Sanitize string for single-line ASCII DXF group values (no CR/LF or non-printable chars)."""
    raw = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    return "".join(ch if 32 <= ord(ch) <= 126 else "_" for ch in raw)[:120]


class DxfWriter:
    """Strict AC1015 (AutoCAD R2000) ASCII DXF builder with model-space ownership & bounds tracking."""

    def __init__(self, layers: tuple[tuple[str, int, str], ...] = _STANDARD_LAYERS) -> None:
        self._layers = layers
        self._entities: list[str] = []
        self._queue: list[tuple[int, str, list[tuple[float, float, float]], float, int, str]] = []
        self._handle = 0x100
        self._min_x = math.inf
        self._min_y = math.inf
        self._min_z = math.inf
        self._max_x = -math.inf
        self._max_y = -math.inf
        self._max_z = -math.inf

    def _next_handle(self) -> str:
        self._handle += 1
        return f"{self._handle:X}"

    def _track(self, x: float, y: float, z: float = 0.0) -> None:
        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
            if x < self._min_x:
                self._min_x = x
            if y < self._min_y:
                self._min_y = y
            if z < self._min_z:
                self._min_z = z
            if x > self._max_x:
                self._max_x = x
            if y > self._max_y:
                self._max_y = y
            if z > self._max_z:
                self._max_z = z

    def _emit(self, pairs: list[tuple[int, Any]]) -> None:
        for code, val in pairs:
            if isinstance(val, float):
                v = 0.0 if abs(val) < 5e-7 else val
                s_val = f"{v:.6f}".rstrip("0").rstrip(".") or "0"
            else:
                s_val = str(val)
            self._entities.append(f"{code}\n{s_val}\n")

    def _flush_queue(self) -> None:
        if not self._queue:
            return
        from pvsyst_auto.scene._roof_rust import serialize_dxf_entities_fast
        fast = serialize_dxf_entities_fast(self._queue, self._handle)
        if fast is not None:
            ent_str, next_h, *_ = fast
            self._entities.append(ent_str)
            self._handle = next_h
            self._queue.clear()
            return
        for kind, layer, pts, scalar, flag, text in self._queue:
            if kind == 0:
                closed = bool(flag)
                pairs: list[tuple[int, Any]] = [
                    (0, "LWPOLYLINE"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbPolyline"),
                    (90, len(pts)), (70, 1 if closed else 0),
                ]
                if abs(scalar) > 1e-9:
                    pairs.append((38, float(scalar)))
                for x, y, _ in pts:
                    pairs.extend([(10, float(x)), (20, float(y))])
                self._emit(pairs)
            elif kind == 1:
                p0, p1 = pts[0], pts[1]
                self._emit([
                    (0, "LINE"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbLine"),
                    (10, float(p0[0])), (20, float(p0[1])), (30, float(p0[2])),
                    (11, float(p1[0])), (21, float(p1[1])), (31, float(p1[2])),
                ])
            elif kind == 2:
                x, y, z = pts[0]
                self._emit([
                    (0, "POINT"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbPoint"),
                    (10, float(x)), (20, float(y)), (30, float(z)),
                ])
            elif kind == 3:
                cx, cy, cz = pts[0]
                self._emit([
                    (0, "CIRCLE"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbCircle"),
                    (10, float(cx)), (20, float(cy)), (30, float(cz)), (40, float(scalar)),
                ])
            elif kind == 4:
                pairs = [
                    (0, "3DFACE"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbFace"),
                ]
                for idx, (x, y, z) in enumerate(pts):
                    pairs.extend([(10 + idx, float(x)), (20 + idx, float(y)), (30 + idx, float(z))])
                self._emit(pairs)
            elif kind == 5:
                x, y, z = pts[0]
                self._emit([
                    (0, "TEXT"), (5, self._next_handle()), (330, _MODEL_SPACE_OWNER),
                    (100, "AcDbEntity"), (8, layer), (100, "AcDbText"),
                    (10, float(x)), (20, float(y)), (30, float(z)),
                    (40, max(0.1, float(scalar))), (1, text), (7, "STANDARD"),
                ])
        self._queue.clear()

    def add_lwpolyline(
        self,
        layer: str,
        pts: list[tuple[float, float]],
        *,
        closed: bool = False,
        elevation: float = 0.0,
    ) -> None:
        if len(pts) < 2:
            return
        clean = list(pts)
        if closed and len(clean) >= 3 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) < 1e-6:
            clean = clean[:-1]
        if len(clean) < 2:
            return
        elev = float(elevation)
        pts3 = []
        for x, y in clean:
            fx, fy = float(x), float(y)
            self._track(fx, fy, elev)
            pts3.append((fx, fy, elev))
        self._queue.append((0, layer, pts3, elev, 1 if closed else 0, ""))

    def add_line(self, layer: str, p0: tuple[float, float, float], p1: tuple[float, float, float]) -> None:
        a = (float(p0[0]), float(p0[1]), float(p0[2]))
        b = (float(p1[0]), float(p1[1]), float(p1[2]))
        self._track(*a)
        self._track(*b)
        self._queue.append((1, layer, [a, b], 0.0, 0, ""))

    def add_polyline_3d(self, layer: str, pts: list[tuple[float, float, float]]) -> None:
        if len(pts) < 2:
            return
        for a, b in zip(pts[:-1], pts[1:]):
            self.add_line(layer, a, b)

    def add_point(self, layer: str, x: float, y: float, z: float = 0.0) -> None:
        p = (float(x), float(y), float(z))
        self._track(*p)
        self._queue.append((2, layer, [p], 0.0, 0, ""))

    def add_circle(self, layer: str, cx: float, cy: float, radius: float, cz: float = 0.0) -> None:
        fx, fy, fz, fr = float(cx), float(cy), float(cz), float(radius)
        self._track(fx - fr, fy - fr, fz)
        self._track(fx + fr, fy + fr, fz)
        self._queue.append((3, layer, [(fx, fy, fz)], fr, 0, ""))

    def add_3dface(self, layer: str, corners: list[tuple[float, float, float]]) -> None:
        if len(corners) < 3:
            return
        c4 = [(float(pt[0]), float(pt[1]), float(pt[2])) for pt in corners[:4]]
        while len(c4) < 4:
            c4.append(c4[-1])
        for pt in c4:
            self._track(*pt)
        self._queue.append((4, layer, c4, 0.0, 0, ""))

    def add_text(self, layer: str, text: str, x: float, y: float, height: float = 1.2, z: float = 0.0) -> None:
        clean = _clean_dxf_text(text)
        if not clean:
            return
        p = (float(x), float(y), float(z))
        self._track(*p)
        self._queue.append((5, layer, [p], max(0.1, float(height)), 0, clean))

    def bounds(self) -> tuple[float, float, float, float]:
        if not math.isfinite(self._min_x):
            return (0.0, 0.0, 100.0, 100.0)
        return (self._min_x, self._min_y, self._max_x, self._max_y)

    def to_string(self) -> str:
        self._flush_queue()
        min_x = 0.0 if not math.isfinite(self._min_x) else self._min_x
        min_y = 0.0 if not math.isfinite(self._min_y) else self._min_y
        min_z = 0.0 if not math.isfinite(self._min_z) else self._min_z
        max_x = 100.0 if not math.isfinite(self._max_x) else self._max_x
        max_y = 100.0 if not math.isfinite(self._max_y) else self._max_y
        max_z = 0.0 if not math.isfinite(self._max_z) else self._max_z

        out: list[str] = []

        def w(code: int, val: Any) -> None:
            if isinstance(val, float):
                out.append(f"{code}\n{val:.6f}\n")
            else:
                out.append(f"{code}\n{val}\n")

        # 1. HEADER
        w(0, "SECTION"); w(2, "HEADER")
        w(9, "$ACADVER"); w(1, "AC1015")
        w(9, "$INSUNITS"); w(70, 6)  # Meters
        w(9, "$HANDSEED"); w(5, f"{self._handle + 0x200:X}")
        w(9, "$EXTMIN"); w(10, min_x); w(20, min_y); w(30, min_z)
        w(9, "$EXTMAX"); w(10, max_x); w(20, max_y); w(30, max_z)
        w(0, "ENDSEC")

        # 2. TABLES (LTYPE, LAYER, STYLE, BLOCK_RECORD with *Model_Space & *Paper_Space)
        w(0, "SECTION"); w(2, "TABLES")

        # LTYPE
        w(0, "TABLE"); w(2, "LTYPE"); w(5, "5"); w(330, "0"); w(100, "AcDbSymbolTable"); w(70, 2)
        for lt_name, lt_desc, lt_elems in (
            ("CONTINUOUS", "Solid line", []),
            ("DASHED", "Dashed __ __ __", [0.6, -0.3]),
        ):
            w(0, "LTYPE"); w(5, self._next_handle()); w(330, "5")
            w(100, "AcDbSymbolTableRecord"); w(100, "AcDbLinetypeTableRecord")
            w(2, lt_name); w(70, 0); w(3, lt_desc); w(72, 65); w(73, len(lt_elems))
            w(40, sum(abs(e) for e in lt_elems))
            for elem in lt_elems:
                w(49, elem); w(74, 0)
        w(0, "ENDTAB")

        # LAYER
        w(0, "TABLE"); w(2, "LAYER"); w(5, "2"); w(330, "0"); w(100, "AcDbSymbolTable"); w(70, len(self._layers))
        for l_name, l_color, l_type in self._layers:
            w(0, "LAYER"); w(5, self._next_handle()); w(330, "2")
            w(100, "AcDbSymbolTableRecord"); w(100, "AcDbLayerTableRecord")
            w(2, l_name); w(70, 0); w(62, l_color); w(6, l_type)
        w(0, "ENDTAB")

        # STYLE
        w(0, "TABLE"); w(2, "STYLE"); w(5, "3"); w(330, "0"); w(100, "AcDbSymbolTable"); w(70, 1)
        w(0, "STYLE"); w(5, self._next_handle()); w(330, "3")
        w(100, "AcDbSymbolTableRecord"); w(100, "AcDbTextStyleTableRecord")
        w(2, "STANDARD"); w(70, 0); w(40, 0.0); w(41, 1.0); w(50, 0.0); w(71, 0); w(42, 1.0); w(3, "txt"); w(4, "")
        w(0, "ENDTAB")

        # BLOCK_RECORD (strict R2000 model-space & paper-space table entries)
        w(0, "TABLE"); w(2, "BLOCK_RECORD"); w(5, "1"); w(330, "0"); w(100, "AcDbSymbolTable"); w(70, 2)
        for br_handle, br_name in ((_MODEL_SPACE_OWNER, "*Model_Space"), (_PAPER_SPACE_OWNER, "*Paper_Space")):
            w(0, "BLOCK_RECORD"); w(5, br_handle); w(330, "1")
            w(100, "AcDbSymbolTableRecord"); w(100, "AcDbBlockTableRecord"); w(2, br_name)
        w(0, "ENDTAB")
        w(0, "ENDSEC")

        # 3. BLOCKS (*Model_Space & *Paper_Space definitions)
        w(0, "SECTION"); w(2, "BLOCKS")
        for br_handle, br_name, blk_h, end_h in (
            (_MODEL_SPACE_OWNER, "*Model_Space", "20", "21"),
            (_PAPER_SPACE_OWNER, "*Paper_Space", "1C", "1D"),
        ):
            w(0, "BLOCK"); w(5, blk_h); w(330, br_handle); w(100, "AcDbEntity"); w(8, "0")
            w(100, "AcDbBlockBegin"); w(2, br_name); w(70, 0); w(10, 0.0); w(20, 0.0); w(30, 0.0); w(3, br_name); w(1, "")
            w(0, "ENDBLK"); w(5, end_h); w(330, br_handle); w(100, "AcDbEntity"); w(8, "0"); w(100, "AcDbBlockEnd")
        w(0, "ENDSEC")

        # 4. ENTITIES
        w(0, "SECTION"); w(2, "ENTITIES")
        out.extend(self._entities)
        w(0, "ENDSEC")

        # 5. OBJECTS (minimal root DICTIONARY owning ACAD_GROUP for strict R2000 audit)
        w(0, "SECTION"); w(2, "OBJECTS")
        w(0, "DICTIONARY"); w(5, "C"); w(330, "0"); w(100, "AcDbDictionary"); w(281, 1); w(3, "ACAD_GROUP"); w(350, "D")
        w(0, "DICTIONARY"); w(5, "D"); w(330, "C"); w(100, "AcDbDictionary"); w(281, 1)
        w(0, "ENDSEC")
        w(0, "EOF")
        return "".join(out)


def _table_3d_corners(g: dict[str, float]) -> list[tuple[float, float, float]]:
    """Compute the 4 tilted 3D world corners of a normalized PV array table."""
    cx, cy, cz = g["x"], g["y"], g["z"]
    w, l = g["width_m"], g["length_m"]
    tilt = math.radians(g["tilt_deg"])
    az = math.radians(g["azimuth_deg"])
    ux, uy = math.cos(az), -math.sin(az)
    vx, vy = math.sin(az) * math.cos(tilt), math.cos(az) * math.cos(tilt)
    vz = math.sin(tilt)
    hw, hl = 0.5 * w, 0.5 * l
    return [
        (cx - hw * ux - hl * vx, cy - hw * uy - hl * vy, cz - hl * vz),
        (cx + hw * ux - hl * vx, cy + hw * uy - hl * vy, cz - hl * vz),
        (cx + hw * ux + hl * vx, cy + hw * uy + hl * vy, cz + hl * vz),
        (cx - hw * ux + hl * vx, cy - hw * uy + hl * vy, cz + hl * vz),
    ]


def _draw_titleblock(writer: DxfWriter, *, title: str, summary_rows: list[tuple[str, str]]) -> None:
    min_x, min_y, max_x, max_y = writer.bounds()
    span_x = max(40.0, max_x - min_x)
    span_y = max(30.0, max_y - min_y)
    pad = max(6.0, 0.10 * max(span_x, span_y))
    x0, y0, x1, y1 = min_x - pad, min_y - pad, max_x + pad, max_y + pad
    writer.add_lwpolyline("PV_TITLEBLOCK", [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], closed=True)
    nx, ny = x1 - pad * 0.5, y1 - pad * 0.5
    na = max(2.0, pad * 0.35)
    writer.add_line("PV_TITLEBLOCK", (nx, ny - na, 0.0), (nx, ny + na, 0.0))
    writer.add_line("PV_TITLEBLOCK", (nx, ny + na, 0.0), (nx - na * 0.35, ny + na * 0.4, 0.0))
    writer.add_line("PV_TITLEBLOCK", (nx, ny + na, 0.0), (nx + na * 0.35, ny + na * 0.4, 0.0))
    writer.add_text("PV_TITLEBLOCK", "N", nx - na * 0.15, ny + na * 1.15, height=max(1.0, na * 0.45))

    bar_len = 10.0 if span_x < 120.0 else (25.0 if span_x < 300.0 else 50.0)
    sx, sy = x0 + pad * 0.3, y0 + pad * 0.3
    th = max(0.9, min(3.0, span_x * 0.015))
    writer.add_line("PV_TITLEBLOCK", (sx, sy, 0.0), (sx + bar_len, sy, 0.0))
    writer.add_line("PV_TITLEBLOCK", (sx, sy - th * 0.4, 0.0), (sx, sy + th * 0.4, 0.0))
    writer.add_line("PV_TITLEBLOCK", (sx + bar_len, sy - th * 0.4, 0.0), (sx + bar_len, sy + th * 0.4, 0.0))
    writer.add_text("PV_TITLEBLOCK", f"SCALE BAR: {bar_len:g} m (1 UNIT = 1 m)", sx, sy + th * 0.6, height=th)

    tb_w = max(28.0, min(span_x * 0.45, 70.0))
    row_h = max(1.8, th * 1.7)
    tb_h = row_h * (len(summary_rows) + 2)
    bx0, by0, bx1, by1 = x1 - tb_w, y0, x1, y0 + tb_h
    writer.add_lwpolyline("PV_TITLEBLOCK", [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)], closed=True)
    writer.add_text("PV_TITLEBLOCK", title, bx0 + th * 0.6, by1 - row_h * 0.85, height=th * 1.1)
    writer.add_line("PV_TITLEBLOCK", (bx0, by1 - row_h * 1.2, 0.0), (bx1, by1 - row_h * 1.2, 0.0))
    for i, (k, v) in enumerate(summary_rows):
        writer.add_text("PV_TITLEBLOCK", f"{k}: {v}", bx0 + th * 0.6, by1 - row_h * (2.1 + i), height=th * 0.85)


def export_pv_layout_dxf(
    *,
    workspace: Path,
    output_name: str,
    title: str = "PV Plant General Arrangement",
    site_polygon: list[list[float]] | None = None,
    exclusion_zones: list[list[list[float]]] | None = None,
    terrain_points: list[list[float]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    electrical_bom: dict[str, Any] | None = None,
    civil_roads: dict[str, Any] | None = None,
    hydrology: dict[str, Any] | None = None,
    clash_audit: dict[str, Any] | None = None,
    geotech_wind: dict[str, Any] | None = None,
    asset_positions: dict[Any, tuple[float, float]] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Export a construction-grade AC1015 ASCII DXF layout under workspace/Results/."""
    target = workspace_file(workspace, "Results", safe_filename(output_name, ".dxf"), ".dxf")
    if target.exists() and not overwrite:
        raise FileExistsError(f"DXF output already exists: {target.name}; set overwrite=True or use a new filename")

    extra_layers: list[tuple[str, int, str]] = []
    if civil_roads:
        extra_layers.extend([("PV_ROADS", 9, "CONTINUOUS"), ("PV_FENCE", 40, "DASHED")])
    if hydrology:
        extra_layers.append(("PV_DRAINAGE", 150, "DASHED"))
    if clash_audit:
        extra_layers.append(("PV_CLASH", 1, "CONTINUOUS"))
    if geotech_wind:
        extra_layers.append(("PV_WIND_ZONES", 30, "DASHED"))
    active_layers = _STANDARD_LAYERS + tuple(extra_layers)
    writer = DxfWriter(layers=active_layers)
    counts = {
        "boundary": 0, "exclusions": 0, "terrain_points": 0,
        "tables": 0, "strings": 0, "combiners": 0, "inverters": 0,
        "dc_routes": 0, "ac_routes": 0,
    }

    if site_polygon and len(site_polygon) >= 3:
        writer.add_lwpolyline("PV_BOUNDARY", [(float(p[0]), float(p[1])) for p in site_polygon], closed=True)
        counts["boundary"] = 1

    for zone in exclusion_zones or []:
        if isinstance(zone, list) and len(zone) >= 3:
            writer.add_lwpolyline("PV_EXCLUSION", [(float(p[0]), float(p[1])) for p in zone], closed=True)
            counts["exclusions"] += 1

    t_pts = terrain_points or []
    step = max(1, len(t_pts) // 1500) if len(t_pts) > 1500 else 1
    for pt in t_pts[::step]:
        if isinstance(pt, (list, tuple)) and len(pt) >= 3:
            writer.add_point("PV_TERRAIN_CONTOURS", float(pt[0]), float(pt[1]), float(pt[2]))
            counts["terrain_points"] += 1

    norm_pairs = [(idx, tbl, g) for idx, tbl in enumerate(tables or []) if (g := normalize_table_geom(tbl)) is not None]
    norm_tables = [g for _, _, g in norm_pairs]
    explicit_tbl_by_id: dict[Any, dict[str, float]] = {}
    positional_tbl_by_idx: dict[int, dict[str, float]] = {}
    for orig_idx, raw_t, g in norm_pairs:
        positional_tbl_by_idx[orig_idx] = g
        if isinstance(raw_t, dict):
            for k in ("id", "table_id", "asset_id"):
                if k in raw_t and raw_t[k] is not None:
                    explicit_tbl_by_id[raw_t[k]] = g
    has_explicit_ids = bool(explicit_tbl_by_id)
    pos_map: dict[Any, tuple[float, float]] = {k: (float(v[0]), float(v[1])) for k, v in (asset_positions or {}).items()}
    if norm_tables:
        from pvsyst_auto.scene._scene_geom_rust import batch_table_corners_3d

        specs = [
            (3, g["x"], g["y"], g["z"], g["width_m"], g["length_m"], g["tilt_deg"], g["azimuth_deg"], 0.0, 0, 0.0, False)
            for g in norm_tables
        ]
        all_corners = batch_table_corners_3d(specs)
        for g, corners in zip(norm_tables, all_corners):
            writer.add_3dface("PV_TABLES", corners)
            writer.add_lwpolyline("PV_TABLES", [(c[0], c[1]) for c in corners], closed=True, elevation=g["z"])
            counts["tables"] += 1

    bom_sum = (electrical_bom or {}).get("summary") or {}
    routes = (electrical_bom or {}).get("routes") or {}

    for st in routes.get("strings") or []:
        writer.add_text("PV_STRINGS", st["string_id"], float(st["x"]), float(st["y"]), height=0.7, z=float(st.get("z") or 0.0))
        counts["strings"] += 1

    for cb in routes.get("combiners") or []:
        cx, cy, cz = float(cb["x"]), float(cb["y"]), float(cb.get("z") or 0.0)
        writer.add_lwpolyline("PV_COMBINERS", [(cx - 0.5, cy - 0.5), (cx + 0.5, cy - 0.5), (cx + 0.5, cy + 0.5), (cx - 0.5, cy + 0.5)], closed=True, elevation=cz)
        writer.add_text("PV_COMBINERS", cb["id"], cx + 0.7, cy, height=0.8, z=cz)
        counts["combiners"] += 1

    for inv in routes.get("inverters") or []:
        ix, iy, iz = float(inv["x"]), float(inv["y"]), float(inv.get("z") or 0.0)
        writer.add_circle("PV_INVERTERS", ix, iy, 1.0, cz=iz)
        writer.add_line("PV_INVERTERS", (ix - 1.0, iy, iz), (ix + 1.0, iy, iz))
        writer.add_line("PV_INVERTERS", (ix, iy - 1.0, iz), (ix, iy + 1.0, iz))
        writer.add_text("PV_INVERTERS", f"{inv['id']} ({inv.get('string_count', 0)}s)", ix + 1.3, iy, height=1.0, z=iz)
        counts["inverters"] += 1

    tx = routes.get("transformer")
    if isinstance(tx, dict) and "x" in tx and "y" in tx:
        txx, txy, txz = float(tx["x"]), float(tx["y"]), float(tx.get("z") or 0.0)
        writer.add_lwpolyline("PV_CABLES_AC", [(txx - 2.0, txy - 1.5), (txx + 2.0, txy - 1.5), (txx + 2.0, txy + 1.5), (txx - 2.0, txy + 1.5)], closed=True, elevation=txz)
        writer.add_text("PV_CABLES_AC", f"{tx.get('id', 'MV-TX-01')} ({tx.get('mv_voltage_kv', 10)}kV)", txx + 2.4, txy, height=1.2, z=txz)

    for dr in routes.get("dc_routes") or []:
        pts = [(float(p[0]), float(p[1]), float(p[2])) for p in dr.get("points") or []]
        writer.add_polyline_3d("PV_CABLES_DC", pts)
        counts["dc_routes"] += 1

    for ar in routes.get("ac_routes") or []:
        pts = [(float(p[0]), float(p[1]), float(p[2])) for p in ar.get("points") or []]
        writer.add_polyline_3d("PV_CABLES_AC", pts)
        counts["ac_routes"] += 1

    mv_txs = routes.get("mv_transformers") or []
    mv_rts = routes.get("mv_routes") or []
    if mv_txs:
        counts["mv_transformers"] = 0
        for mtx in mv_txs:
            mx, my, mz = float(mtx["x"]), float(mtx["y"]), float(mtx.get("z") or 0.0)
            writer.add_lwpolyline("PV_CABLES_AC", [(mx - 2.0, my - 1.5), (mx + 2.0, my - 1.5), (mx + 2.0, my + 1.5), (mx - 2.0, my + 1.5)], closed=True, elevation=mz)
            writer.add_text("PV_CABLES_AC", f"{mtx.get('id', 'MV-TX')} ({mtx.get('rated_kva', 0)}kVA)", mx + 2.4, my, height=1.2, z=mz)
            counts["mv_transformers"] += 1
    if mv_rts:
        counts["mv_routes"] = 0
        for mr in mv_rts:
            pts = [(float(p[0]), float(p[1]), float(p[2])) for p in mr.get("points") or []]
            writer.add_polyline_3d("PV_CABLES_AC", pts)
            counts["mv_routes"] += 1

    if isinstance(civil_roads, dict):
        counts["roads"] = 0
        counts["fence"] = 0
        for rd in civil_roads.get("roads") or []:
            pts = [(float(p[0]), float(p[1]), float(p[2])) for p in rd.get("points") or []]
            if len(pts) >= 2:
                writer.add_polyline_3d("PV_ROADS", pts)
                counts["roads"] += 1
        for poly in (civil_roads.get("corridor_polygons") or []) + (civil_roads.get("turning_pad_polygons") or []):
            if len(poly) >= 3:
                writer.add_lwpolyline("PV_ROADS", [(float(p[0]), float(p[1])) for p in poly], closed=True)
        f_poly = civil_roads.get("fence_polygon") or []
        if len(f_poly) >= 3:
            writer.add_lwpolyline("PV_FENCE", [(float(p[0]), float(p[1])) for p in f_poly], closed=True)
            counts["fence"] = 1

    unresolved_hydro = 0
    if isinstance(hydrology, dict):
        counts["drainage_gullies"] = 0
        counts["flood_markers"] = 0
        # Real producer key is `drainage_polylines` (list of [[x,y], ...]); also accept legacy `drainage_gullies`
        raw_lines = hydrology.get("drainage_polylines") or hydrology.get("drainage_gullies") or []
        for g in raw_lines:
            pts_src = g.get("points") if isinstance(g, dict) else g
            pts = [(float(p[0]), float(p[1]), float(p[2]) if len(p) >= 3 else 0.0) for p in (pts_src or [])]
            if len(pts) >= 2:
                writer.add_polyline_3d("PV_DRAINAGE", pts)
                counts["drainage_gullies"] += 1
        for a in hydrology.get("asset_risks") or []:
            if a.get("risk_level") not in ("high", "medium"):
                continue
            ax = a.get("x")
            ay = a.get("y")
            if ax is None or ay is None:
                aid = a.get("asset_id")
                if aid in pos_map:
                    ax, ay = pos_map[aid]
                elif aid in explicit_tbl_by_id:
                    ax, ay = explicit_tbl_by_id[aid]["x"], explicit_tbl_by_id[aid]["y"]
                elif not has_explicit_ids and isinstance(aid, int) and aid in positional_tbl_by_idx:
                    ax, ay = positional_tbl_by_idx[aid]["x"], positional_tbl_by_idx[aid]["y"]
            if ax is not None and ay is not None:
                writer.add_circle("PV_DRAINAGE", float(ax), float(ay), 1.8)
                writer.add_text("PV_DRAINAGE", f"FLOOD:{str(a['risk_level']).upper()}", float(ax) + 2.0, float(ay), height=0.8)
                counts["flood_markers"] += 1
            else:
                unresolved_hydro += 1

    unresolved_clash = 0
    if isinstance(clash_audit, dict):
        counts["clashes"] = 0
        for cl in clash_audit.get("clashes") or []:
            cx = cl.get("x")
            cy = cl.get("y")
            if cx is None or cy is None:
                tid = cl.get("table_id")
                if tid in pos_map:
                    cx, cy = pos_map[tid]
                elif tid in explicit_tbl_by_id:
                    cx, cy = explicit_tbl_by_id[tid]["x"], explicit_tbl_by_id[tid]["y"]
                elif not has_explicit_ids and isinstance(tid, int) and tid in positional_tbl_by_idx:
                    cx, cy = positional_tbl_by_idx[tid]["x"], positional_tbl_by_idx[tid]["y"]
            if cx is not None and cy is not None:
                lbl = cl.get("category") or cl.get("rule") or "CLASH"
                writer.add_circle("PV_CLASH", float(cx), float(cy), 1.5)
                writer.add_text("PV_CLASH", str(lbl), float(cx) + 1.8, float(cy), height=0.8)
                counts["clashes"] += 1
            else:
                unresolved_clash += 1

    if isinstance(geotech_wind, dict):
        counts["wind_zone_markers"] = 0
        for wt in geotech_wind.get("tables") or []:
            if wt.get("wind_zone") in ("corner", "perimeter") and "x" in wt and "y" in wt:
                wx, wy = float(wt["x"]), float(wt["y"])
                rad = 1.2 if wt["wind_zone"] == "corner" else 0.8
                writer.add_circle("PV_WIND_ZONES", wx, wy, rad)
                counts["wind_zone_markers"] += 1

    summary_rows = [
        ("DC Capacity", f"{bom_sum.get('installed_dc_kw', 0.0):.2f} kWp" if bom_sum else f"{counts['tables']} tables"),
        ("AC Capacity", f"{bom_sum.get('installed_ac_kw', 0.0):.2f} kW ({counts['inverters']} INV)" if bom_sum else "N/A"),
        ("Strings / Modules", f"{bom_sum.get('n_strings', 0)} str / {bom_sum.get('n_modules', 0)} mod" if bom_sum else "N/A"),
        ("DC Cable / Loss", f"{bom_sum.get('total_dc_cable_m', 0.0):.1f} m / {bom_sum.get('dc_loss_stc_pct', 0.0):.2f}% ({bom_sum.get('r_dc_array_mohm', 0.0):.2f} mOhm)" if bom_sum else "N/A"),
        ("AC Cable / Loss", f"{bom_sum.get('total_ac_cable_m', 0.0):.1f} m / {bom_sum.get('ac_loss_pct', 0.0):.2f}%" if bom_sum else "N/A"),
    ]
    _draw_titleblock(writer, title=title, summary_rows=summary_rows)

    dxf_text = writer.to_string()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dxf_text, encoding="ascii", errors="replace")
    return {
        "dxf_path": str(target),
        "dxf_name": target.name,
        "bytes": target.stat().st_size,
        "dxf_version": "AC1015",
        "units": "meters",
        "layers": [row[0] for row in active_layers],
        "entity_counts": counts,
        "unresolved_hydrology_markers": unresolved_hydro,
        "unresolved_clash_markers": unresolved_clash,
    }

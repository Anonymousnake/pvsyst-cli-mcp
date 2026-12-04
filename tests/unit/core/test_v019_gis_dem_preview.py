"""Unit, security, offline-cache, and integration tests for v0.19.0 (KML/KMZ/GeoJSON, Auto-DEM, 3D/8760h HTML preview)."""
from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from pvsyst_auto.scene.gis_import import fetch_open_meteo_dem_grid, parse_gis_site
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html
from pvsyst_auto.workflows.report import generate_report


def _sample_kml(with_altitude: bool = False) -> bytes:
    z1, z2, z3, z4 = (100.0, 105.0, 112.0, 103.0) if with_altitude else (0.0, 0.0, 0.0, 0.0)
    txt = f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>SolarSite</name>
    <Placemark>
      <name>Main Redline</name>
      <Polygon>
        <outerBoundaryIs><LinearRing><coordinates>
          116.3000,39.9000,{z1} 116.3025,39.9000,{z2} 116.3025,39.9020,{z3} 116.3000,39.9020,{z4} 116.3000,39.9000,{z1}
        </coordinates></LinearRing></outerBoundaryIs>
        <innerBoundaryIs><LinearRing><coordinates>
          116.3008,39.9006,0 116.3012,39.9006,0 116.3012,39.9010,0 116.3008,39.9010,0 116.3008,39.9006,0
        </coordinates></LinearRing></innerBoundaryIs>
      </Polygon>
    </Placemark>
    <Placemark>
      <name>Pond Exclusion Zone</name>
      <Polygon>
        <outerBoundaryIs><LinearRing><coordinates>
          116.3016,39.9012,0 116.3020,39.9012,0 116.3020,39.9016,0 116.3016,39.9016,0 116.3016,39.9012,0
        </coordinates></LinearRing></outerBoundaryIs>
      </Polygon>
    </Placemark>
  </Document>
</kml>"""
    return txt.encode("utf-8")


def _sample_geojson() -> bytes:
    doc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": "Site Boundary"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [6.1400, 46.2000, 380.0],
                            [6.1430, 46.2000, 384.0],
                            [6.1430, 46.2020, 392.0],
                            [6.1400, 46.2020, 383.0],
                            [6.1400, 46.2000, 380.0],
                        ],
                        [
                            [6.1410, 46.2007, 382.0],
                            [6.1415, 46.2007, 382.0],
                            [6.1415, 46.2011, 382.0],
                            [6.1410, 46.2011, 382.0],
                            [6.1410, 46.2007, 382.0],
                        ],
                    ],
                },
            },
            {
                "type": "Feature",
                "properties": {"name": "Access Road", "exclusion": True},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[
                        [6.1420, 46.2002], [6.1424, 46.2002], [6.1424, 46.2018], [6.1420, 46.2018], [6.1420, 46.2002],
                    ]],
                },
            },
        ],
    }
    return json.dumps(doc).encode("utf-8")


def _write_8760_csv(path: Path) -> None:
    lines = [
        "PVsyst Simulated Data;V019Preview",
        "date;GlobInc;EArray;E_Grid;IL_Pmax;PR;E_User;EFrGrid;EBatCh;EBatDis",
        ";W/m2;kW;kW;kW;ratio;kW;kW;kW;kW",
    ]
    cur = datetime(2024, 1, 1, 0, 0)
    for _ in range(365 * 24):
        h = cur.hour
        s = math.sin(math.pi * (h - 6.0) / 12.0) if 6 <= h <= 18 else 0.0
        dc = 300.0 * s
        ac = min(240.0, dc * 0.97)
        clip = max(0.0, dc - 240.0 / 0.97)
        lines.append(f"{cur.strftime('%d/%m/%y %H:%M')};{850.0*s:.1f};{dc:.2f};{ac:.2f};{clip:.2f};0.84;120.0;{max(0.0,120.0-ac):.2f};{20.0 if 11<=h<=14 else 0.0};{18.0 if 18<=h<=21 else 0.0}")
        cur += timedelta(hours=1)
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))


class V019GisDemPreviewTests(unittest.TestCase):
    def test_kml_kmz_geojson_parsing_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "PVsyst8.1_Data"
            ud = ws / "UserData"
            ud.mkdir(parents=True)

            # 1) KML with outer ring, inner hole, named exclusion, and embedded 3D altitudes
            (ud / "site.kml").write_bytes(_sample_kml(with_altitude=True))
            parsed_kml = parse_gis_site(ws, "site.kml")
            self.assertEqual(parsed_kml["format"], "kml")
            self.assertEqual(len(parsed_kml["site_polygon"]), 4)
            self.assertEqual(len(parsed_kml["exclusion_zones"]), 2)
            self.assertAlmostEqual(parsed_kml["centroid_lat"], 39.901, delta=0.002)
            self.assertAlmostEqual(parsed_kml["centroid_lon"], 116.30125, delta=0.002)
            self.assertGreater(parsed_kml["area_m2"], 40000.0)
            self.assertGreaterEqual(len(parsed_kml["terrain_points"]), 4)
            self.assertEqual(parsed_kml["dem"]["source"], "kml_embedded_altitude")

            # 2) Valid KMZ archive
            kmz_path = ud / "site.kmz"
            with zipfile.ZipFile(kmz_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("doc.kml", _sample_kml(with_altitude=False))
            parsed_kmz = parse_gis_site(ws, "site.kmz")
            self.assertEqual(parsed_kmz["format"], "kmz")
            self.assertEqual(len(parsed_kmz["exclusion_zones"]), 2)

            # 3) GeoJSON with inner hole + exclusion property + 3D coords
            (ud / "site.geojson").write_bytes(_sample_geojson())
            parsed_gj = parse_gis_site(ws, "site.geojson")
            self.assertEqual(parsed_gj["format"], "geojson")
            self.assertEqual(len(parsed_gj["exclusion_zones"]), 2)
            self.assertAlmostEqual(parsed_gj["centroid_lat"], 46.201, delta=0.002)
            self.assertGreaterEqual(len(parsed_gj["terrain_points"]), 4)

            # 4) Security: XXE DOCTYPE rejected in KML
            (ud / "xxe.kml").write_bytes(b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><kml></kml>')
            with self.assertRaisesRegex(ValueError, "DOCTYPE/ENTITY"):
                parse_gis_site(ws, "xxe.kml")

            # 5) Security: KMZ path traversal rejected
            bad_kmz = ud / "traversal.kmz"
            with zipfile.ZipFile(bad_kmz, "w") as zf:
                zf.writestr("../escape.kml", _sample_kml())
            with self.assertRaisesRegex(ValueError, "Unsafe path"):
                parse_gis_site(ws, "traversal.kmz")

    def test_auto_dem_disk_cache_offline_and_terrain_mesh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            ws = Path(tmp) / "PVsyst8.1_Data"
            (ws / "UserData").mkdir(parents=True)
            (ws / "UserData" / "hill.kml").write_bytes(_sample_kml(with_altitude=True))

            # 1) Offline cache miss -> zero network calls, falls back to KML embedded altitude
            with patch("urllib.request.urlopen", side_effect=AssertionError("Network must not be called in offline mode")):
                res_off = parse_gis_site(ws, "hill.kml", auto_dem=True, dem_grid_dim=5, offline=True, state_dir=state_dir)
                self.assertEqual(res_off["dem"]["source"], "offline_cache_miss")
                self.assertEqual(res_off["dem"]["fallback_source"], "kml_embedded_altitude")
                self.assertGreaterEqual(len(res_off["terrain_points"]), 4)

            # 2) Online fetch (mocked Open-Meteo) populates PVSYST_STATE_DIR/dem_cache
            class _FakeResp:
                def __init__(self, n: int) -> None:
                    self._body = json.dumps({"elevation": [120.0 + 0.5 * i for i in range(n)]}).encode("utf-8")
                def read(self) -> bytes:
                    return self._body
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            call_count = 0
            def _fake_urlopen(req, timeout=15.0):
                nonlocal call_count
                call_count += 1
                q = req.full_url.split("latitude=")[1].split("&")[0]
                n = len(q.split("%2C")) if "%2C" in q else len(q.split(","))
                return _FakeResp(n)

            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(state_dir)}):
                with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    dem1 = fetch_open_meteo_dem_grid(
                        origin_lon=116.30, origin_lat=39.90,
                        min_x_m=-100.0, max_x_m=100.0, min_y_m=-100.0, max_y_m=100.0,
                        grid_dim=5, offline=False,
                    )
                self.assertTrue(dem1["ok"])
                self.assertFalse(dem1["cached"])
                self.assertEqual(dem1["point_count"], 25)
                self.assertEqual(call_count, 1)
                self.assertTrue(Path(dem1["cache_path"]).is_file())

                # 3) Second call hits disk cache even with offline=True (0 network calls)
                with patch("urllib.request.urlopen", side_effect=AssertionError("Should hit disk cache")):
                    mesh = build_terrain_mesh({
                        "name": "AutoHill", "auto_dem": True,
                        "latitude": 39.90, "longitude": 116.30, "extent_m": 200.0,
                        "dem_grid_dim": 5, "offline": True,
                    })
                self.assertEqual(len(mesh.vertices), 25)
                self.assertGreater(len(mesh.triangles), 20)

    def test_standalone_3d_8760_html_preview_and_report_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "PVsyst8.1_Data"
            (ws / "Results").mkdir(parents=True)
            csv_p = ws / "Results" / "demo_8760.csv"
            _write_8760_csv(csv_p)

            scene = {
                "site_polygon": [[0, 0], [100, 0], [100, 80], [0, 80]],
                "exclusion_zones": [[[40, 30], [55, 30], [55, 45], [40, 45]]],
                "terrain_points": [
                    [0, 0, 0], [50, 0, 2], [100, 0, 4],
                    [0, 40, 1], [50, 40, 3], [100, 40, 5],
                    [0, 80, 2], [50, 80, 4], [100, 80, 7],
                ],
                "tables": [{"x": 10, "y": 10, "z": 1.2, "width_m": 20, "depth_m": 4, "tilt_deg": 22}],
                "obstacles": [{"kind": "box", "name": "Substation", "x": 75, "y": 55, "z": 0, "width": 8, "depth": 8, "height": 10}],
                "latitude_deg": 39.9,
                "area_m2": 8000.0,
            }

            # Script-breakout defense + offline single-file HTML
            out = generate_interactive_preview_html(
                workspace=ws,
                output_name="site_3d_preview.html",
                title="Test </script><!-- inject --> Site",
                scene=scene,
                csv_path=csv_p,
                language="zh",
                gate_blocked=True,
                overwrite=True,
            )
            self.assertEqual(out["status"], "generated")
            self.assertTrue(out["has_terrain_tin"])
            self.assertTrue(out["has_8760_telemetry"])
            self.assertEqual(out["table_count"], 1)
            self.assertEqual(out["exclusion_count"], 1)

            html_txt = Path(out["preview_html_path"]).read_text(encoding="utf-8")
            self.assertNotIn("<script src=", html_txt)
            self.assertIn("[DIAGNOSTIC ONLY]", html_txt)
            self.assertNotIn("Test </script>", html_txt)
            self.assertIn("heatCanvas", html_txt)
            self.assertIn("solarVec", html_txt)

            # Hook inside generate_report(interactive_3d_name=...)
            rep = generate_report(
                workspace=ws,
                title="V019 Report",
                output_name="v019_report.html",
                interactive_3d_name="v019_interactive_3d.html",
                layout_preview={
                    "site_polygon": scene["site_polygon"],
                    "exclusion_zones": scene["exclusion_zones"],
                    "terrain_points": scene["terrain_points"],
                    "tables": scene["tables"],
                },
                scenarios=[{"label": "Base", "csv_name": "demo_8760.csv", "installed_dc_kw": 300.0}],
                language="en",
                overwrite=True,
            )
            self.assertTrue(rep["has_interactive_3d_preview"])
            self.assertTrue(rep["interactive_3d_has_8760_telemetry"])
            self.assertEqual(rep["interactive_3d_exclusion_count"], 1)
            self.assertTrue(Path(rep["interactive_3d_preview_path"]).is_file())
            rep_3d_txt = Path(rep["interactive_3d_preview_path"]).read_text(encoding="utf-8")
            self.assertIn('"available":true', rep_3d_txt)
            self.assertNotIn("innerHTML", rep_3d_txt)

            # Collision preflight: interactive_3d_name == output_name must fail before writing
            with self.assertRaisesRegex(ValueError, "must not collide"):
                generate_report(
                    workspace=ws, title="Collide", output_name="collide.html",
                    interactive_3d_name="collide.html",
                    scenarios=[{"label": "Base", "csv_name": "demo_8760.csv", "installed_dc_kw": 300.0}],
                    overwrite=True,
                )
            self.assertFalse((ws / "Results" / "collide.html").exists())

    def test_v019_codex_r1_security_geometry_and_dem_regressions(self) -> None:
        from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "PVsyst8.1_Data"
            (ws / "UserData").mkdir(parents=True)
            (ws / "Results").mkdir(parents=True)

            # P1-6: Never promote exclusion zone when no non-exclusion buildable parcel exists
            excl_only = b'''<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>Pond Exclusion</name><Polygon>
<outerBoundaryIs><LinearRing><coordinates>6.140,46.200,0 6.141,46.200,0 6.141,46.201,0 6.140,46.201,0 6.140,46.200,0</coordinates></LinearRing></outerBoundaryIs>
</Polygon></Placemark></Document></kml>'''
            (ws / "UserData" / "excl_only.kml").write_bytes(excl_only)
            with self.assertRaisesRegex(ValueError, "No buildable"):
                parse_gis_site(ws, "excl_only.kml")

            # P2-7: UTF-16 KML with DOCTYPE rejected & corrupt KMZ raises ValueError (not BadZipFile)
            utf16_xxe = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo><kml/>'.encode("utf-16")
            (ws / "UserData" / "utf16_xxe.kml").write_bytes(utf16_xxe)
            with self.assertRaisesRegex(ValueError, "DOCTYPE/ENTITY"):
                parse_gis_site(ws, "utf16_xxe.kml")
            (ws / "UserData" / "corrupt.kmz").write_bytes(b"not a zip")
            with self.assertRaisesRegex(ValueError, "Corrupt or invalid KMZ"):
                parse_gis_site(ws, "corrupt.kmz")

            # P1-5: Open-Meteo network failure falls back cleanly to embedded KML altitude
            (ws / "UserData" / "hill.kml").write_bytes(_sample_kml(with_altitude=True))
            with patch("urllib.request.urlopen", side_effect=OSError("DNS unreachable")):
                res_fb = parse_gis_site(ws, "hill.kml", auto_dem=True, dem_grid_dim=5, offline=False, state_dir=Path(tmp) / "st")
                self.assertEqual(res_fb["dem"]["source"], "open_meteo_error")
                self.assertEqual(res_fb["dem"]["fallback_source"], "kml_embedded_altitude")
                self.assertGreaterEqual(len(res_fb["terrain_points"]), 4)
                self.assertTrue(any("Open-Meteo" in w for w in res_fb["warnings"]))

            # P1-2 + P1-3: Native utility_summary.ground_3d_layout tables + dict terrain_mesh + XSS-safe area_m2
            prep_res = {
                "status": "ready",
                "utility_summary": {
                    "ground_3d_layout": {
                        "tables": [{"origin_m": [10.0, 20.0, 1.0], "long_shed_m": 25.0, "larg_shed_m": 4.2, "tilt_deg": 20.0, "azimuth_deg": 15.0}]
                    }
                },
            }
            p_out = maybe_write_design_preview_html(
                preview_html_name="pre_sim_3d.html",
                workspace=ws,
                spec={"new_project": "Demo.PRJ", "ground_layout": {"site_polygon": [[0, 0], [50, 0], [50, 50], [0, 50]]}},
                prep_result=prep_res,
                overwrite=False,
            )
            self.assertEqual(p_out["preview_html_table_count"], 1)

            # P1-3: Valid JSON escape + XSS-safe non-numeric area_m2 rejected to null
            xss_out = generate_interactive_preview_html(
                workspace=ws, output_name="xss_check.html",
                title="XSS </script><!-- test -->",
                scene={
                    "site_polygon": [[0, 0], [50, 0], [50, 50], [0, 50]],
                    "exclusion_zones": [{"polygon": [[10, 10], [20, 10], [20, 20], [10, 20]]}],
                    "terrain_mesh": {"vertices": [[0, 0, 0], [50, 0, 2], [50, 50, 4], [0, 50, 1]], "triangles": [[0, 1, 2], [0, 2, 3]]},
                    "area_m2": "<img src=x onerror=alert(1)>",
                    "latitude_deg": 0.0,
                },
            )
            txt = Path(xss_out["preview_html_path"]).read_text(encoding="utf-8")
            self.assertNotIn("<img src=x", txt)
            self.assertNotIn("innerHTML", txt)
            self.assertTrue(xss_out["has_terrain_tin"])
            self.assertEqual(xss_out["exclusion_count"], 1)

    def test_v019_codex_r2_final_closures(self) -> None:
        from pvsyst_auto.workflows.preview_html import _normalize_3d_scene_payload
        from pvsyst_auto.workflows.report_layout import _table_corners_3d

        # R2 #1: Native tracker corners in standalone HTML match report_layout._table_corners_3d identically
        tracker_tbl = {"kind": "tracker", "origin_m": [10.0, 20.0, 1.0], "long_shed_m": 25.0, "larg_shed_m": 4.2, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0}
        expected_c = [[round(c[0], 3), round(c[1], 3), round(c[2], 3)] for c in _table_corners_3d(tracker_tbl, 0)]
        norm_sc = _normalize_3d_scene_payload({"tables": [tracker_tbl]})
        self.assertEqual(norm_sc["tables"][0]["corners"], expected_c)
        self.assertTrue(all(abs(c[2] - 1.0) < 1e-6 for c in norm_sc["tables"][0]["corners"]))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "PVsyst8.1_Data"
            (ws / "UserData").mkdir(parents=True)
            (ws / "Results").mkdir(parents=True)

            # R2 #2: KML clampToGround zero-valued holes/exclusions must NOT fabricate a 112 m cliff
            (ws / "UserData" / "site.kml").write_bytes(_sample_kml(with_altitude=True))
            parsed_kml = parse_gis_site(ws, "site.kml")
            zs = [pt[2] for pt in parsed_kml["terrain_points"]]
            self.assertAlmostEqual(max(zs) - min(zs), 12.0, delta=0.5)

            # R2 #3: generate_report(..., dry_run=True) with uncached terrain.auto_dem=True makes 0 HTTP calls
            csv_p = ws / "Results" / "demo_8760.csv"
            _write_8760_csv(csv_p)
            with patch("urllib.request.urlopen", side_effect=AssertionError("dry_run must not make HTTP calls")):
                rep_dry = generate_report(
                    workspace=ws, title="DryAutoDem", output_name="dry_dem.html",
                    layout_preview={"terrain": {"auto_dem": True, "latitude": 39.9, "longitude": 116.3, "extent_m": 200.0, "dem_grid_dim": 5}},
                    scenarios=[{"label": "Base", "csv_name": "demo_8760.csv", "installed_dc_kw": 300.0}],
                    dry_run=True,
                )
            self.assertEqual(rep_dry["status"], "ready")

            # R2 #4: Failed companion preview (offline auto_dem miss) does NOT leave main report written
            with patch("urllib.request.urlopen", side_effect=AssertionError("offline must not hit network")):
                with self.assertRaises(ValueError):
                    generate_report(
                        workspace=ws, title="AtomicFail", output_name="atomic_main.html",
                        interactive_3d_name="atomic_3d.html",
                        layout_preview={"terrain": {"auto_dem": True, "latitude": 12.34, "longitude": 56.78, "extent_m": 200.0, "dem_grid_dim": 5, "offline": True}},
                        scenarios=[{"label": "Base", "csv_name": "demo_8760.csv", "installed_dc_kw": 300.0}],
                        dry_run=False, overwrite=False,
                    )
            self.assertFalse((ws / "Results" / "atomic_main.html").exists())
            self.assertFalse((ws / "Results" / "atomic_3d.html").exists())

            # R2 #5: design_selector propagates multi-parcel GIS warnings & dropped_parcel_count
            from pvsyst_auto.workflows.design_selector import _normalize_site
            multi_gj = {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"name": "Parcel_A"}, "geometry": {"type": "Polygon", "coordinates": [[[6.14, 46.20], [6.142, 46.20], [6.142, 46.202], [6.14, 46.202], [6.14, 46.20]]]}},
                    {"type": "Feature", "properties": {"name": "Parcel_B"}, "geometry": {"type": "Polygon", "coordinates": [[[6.145, 46.20], [6.146, 46.20], [6.146, 46.201], [6.145, 46.201], [6.145, 46.20]]]}},
                ],
            }
            (ws / "UserData" / "multi.geojson").write_text(json.dumps(multi_gj), encoding="utf-8")
            norm_m = _normalize_site(ws, {"gis_name": "multi.geojson"}, dry_run=True)
            self.assertEqual(norm_m["dropped_parcel_count"], 1)
            self.assertTrue(any("secondary parcel" in w for w in norm_m["gis_warnings"]))

    def test_gis_selector_normalization_and_utility_validation(self) -> None:
        from pvsyst_auto.workflows.design_selector import _normalize_site
        from pvsyst_auto.workflows.utility_validation import validate_utility_spec

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "PVsyst8.1_Data"
            (ws / "UserData").mkdir(parents=True)
            (ws / "UserData" / "parcel.geojson").write_bytes(_sample_geojson())

            norm = _normalize_site(ws, {"gis_name": "parcel.geojson", "setback_m": 3.0})
            self.assertEqual(norm["source_mode"], "gis_geojson")
            self.assertEqual(len(norm["exclusion_zones"]), 2)
            self.assertIsNotNone(norm["terrain"])
            self.assertGreater(norm["default_tilt_deg"], 20.0)

            issues: list[dict] = []
            validate_utility_spec(
                {"scope": "ground_sheds", "ground_layout": {"gis_name": "parcel.geojson", "model_mode": "unlimited"}},
                "ground_sheds", issues,
            )
            self.assertTrue(any(i["field"] == "ground_layout.model_mode" for i in issues))


if __name__ == "__main__":
    unittest.main()

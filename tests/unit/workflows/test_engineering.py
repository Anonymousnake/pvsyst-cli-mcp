"""Consolidated engineering and scene/hardware verification tests."""
import ctypes
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from textwrap import indent
from unittest.mock import Mock, patch
from pvsyst_auto.components.editor import objects
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.comparison import _load_records, build_project_handoff
from pvsyst_auto.engineering.review import discover_design_inputs
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import fingerprint
from pvsyst_auto.scene.author import house_profile, source_profile
from pvsyst_auto.scene.mapping import verify_grouped_hardware
from pvsyst_auto.workflows.simulation import prepare_block_project
from tests._fixtures import FakeCliBase
from tests.unit.workflows.test_design_flow import FakeComponents, FakeVariants, template_spec
CSV = """PVsyst export
Project;{project}
Simulation variant;{stem}.{variant}
Geographical Site;Site.SIT
Weather data;Weather.MET

date;E_Grid;GlobInc
;kW;W/m2
01/01/24 00:00;0;0
01/01/24 01:00;{first};100
01/01/24 02:00;{second};200
"""
HANDOFF = {"status": "ready", "review_items": [], "saved": {"project": {"values": {}}, "system": {"SystemType": "Grid"},
                     "sources": {"variant": {"site": {"name": "Site.SIT"}, "meteo": {"name": "Weather.MET"}}}}}
ORIENT = """  PVObject_=pvOrient
    NoOrient={id}
    FieldType=FixedPlane
    FieldTilt={tilt}
    FieldAzim={azimuth}
    BaseSlope=0
    UsesTiltAver=False
    UsesAzimAver=False
    UsesSlopeAver=False
  End of TOrientGroup
"""
BRANCH = """InverterNode Start;
  NElements=1
  SubArrayId={id}
  SubArrayName={name}
  Children=Start
    StringNode Start;
      NElements=2
      SubArrayId={id}
      SubArrayName={name}
    StringNode End;
  Children=End
InverterNode End;
"""
ARRAY = """  PVObject_=pvSubArray
    Comment={name}
    SubArrayId={id}
    NoOrientation={id}
    PVModule=module.PAN
    GInverter=inverter.OND
    NModSerie=9
    NStringCh=2
    NStrOrient1=2
    NInverter=1
    NInvMPPT=1
{extra}  End of PVObject pvSubArray
"""
TABLE = """    PVObject_{id}=pvShdArrayTable
      NoOrient={id}
      NModInHeight=3
      NModInWidth=6
      DInclin={tilt}
      DAzimut={azimuth}
      BaseSlope=0.000000
    End of PVObject pvShdArrayTable
"""
PLANES = ({"id": 1, "name": "Array A", "tilt": 30.1234567, "azimuth": -12.3}, {"id": 2, "name": "Array B", "tilt": 20.0, "azimuth": 90.0})
SITE_VARIANT = """PVObject_=pvVCalcul
  Version=8.1.6
  Flags=$00
  PVObject_SiteSimul=pvSite
    Latitude={latitude}
    Longitude=151.2
    Altitude=10
  End of PVObject pvSite
  Orientations, list of=1 TOrientGroup
  PVObject_=pvOrient
    NoOrient=1
    Flags=$00
    FieldType=FixedPlane
    FieldTilt=20
    FieldAzim=0
  End of TOrientGroup
  End of Orientations
  PVObject_PVMainArray=pvMainArray
  PVObject_SystemCircuit=pvCircuit
  Version=8.0.0
  BaseNode=Start
InjectionPointNode Start;
Children=Start
{branch}Children=End
InjectionPointNode End;
  BaseNode=End
  End of PVObject pvCircuit
{array}  End of PVObject pvMainArray
  PVObject_System=pvSystem
    SystemType=Grid
  End of PVObject pvSystem
End of PVObject pvVCalcul
"""
def grouped_variant(*, tilt_text="30.1234567", tables=None, extra=""):
    text = "PVObject_=pvVCalcul\n  Version=8.1.6\n"
    text += "".join(ORIENT.format(id=p["id"], azimuth=p["azimuth"], tilt=tilt_text if p["id"] == 1 else p["tilt"]) for p in PLANES)
    text += ("  PVObject_PVMainArray=pvMainArray\n  PVObject_SystemCircuit=pvCircuit\n"
             "  Version=8.0.0\n  BaseNode=Start\nInjectionPointNode Start;\nChildren=Start\n" + "".join(BRANCH.format(**p) for p in PLANES)
             + "Children=End\nInjectionPointNode End;\n  BaseNode=End\n  End of PVObject pvCircuit\n")
    text += "".join(ARRAY.format(extra=extra if p["id"] == 1 else "", **p) for p in PLANES)
    text += "  End of PVObject pvMainArray\n"
    if tables is not None:
        text += ("  PVObject_Ombrage=pvShading\n    Flags=$00000100\n" "    ListeObjets, list of=2 TShdObject\n"
                 + "".join(TABLE.format(id=p["id"], tilt=tilt, azimuth=azimuth) for p, (tilt, azimuth) in zip(PLANES, tables))
                 + "    End of ListeObjets\n  End of PVObject pvShading\n")
    return text + "End of PVObject pvVCalcul\n"
class ReviewStore:
    def __init__(self, root, orientation):
        self.workspace, self.lock, self.orientation = root, threading.RLock(), orientation
    def inspect_project(self, project):
        names = {"site": {"name": "Site.SIT"}, "meteo": {"name": "Weather.MET"}}
        return {"sources": {"Work.PRJ": names, "Work.VC0": names}, "files": {"Work.PRJ": "1", "Work.VC0": "2"}, "warnings": []}
    def inspect_parameters(self, project, variant):
        values = {"NoOrientation": "1", "NModSerie": "10", "NStringCh": "2", "NInverter": "1"}
        return {"system_parameters": {"SystemType": "Grid"}, "subarrays": [{"id": 1, "values": values}],
                "orientations": [{"id": 1, "values": {"FieldType": "FixedPlane", **self.orientation}}], "main_array": {"values": {}}}
    def inspect(self, project, variant):
        return {"subarrays": [{"references": {"PAN": ["Module.PAN"], "OND": ["Inverter.OND"]}}]}
    def _path(self, project, variant=None):
        return (self.workspace / "Projects") / (project if variant is None else f"{Path(project).stem}.{variant}")
    def _read(self, path):
        return b"PVObject_=pvProject\r\n  Comment=Work\r\nEnd of PVObject pvProject\r\n"
class EngineeringTests(unittest.TestCase):
    def workspace(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        for folder in ("Projects", "Results", "Sites", "Meteo"): (root / folder).mkdir()
        return root
    def test_locked_source_read_is_blocked_not_failed(self):
        root = self.workspace()
        (root / "Projects" / "SOURCE.PRJ").write_bytes(b"PVObject_=pvProject\r\nEnd of PVObject pvProject\r\n")
        (root / "Projects" / "SOURCE.VC0").write_bytes(b"PVObject_=pvVCalcul\r\nEnd of PVObject pvVCalcul\r\n")
        store = VariantStore(root, None)
        store._read = lambda path: (_ for _ in ()).throw(PermissionError(13, "The process cannot access the file", path.name))
        before = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
        result = prepare_block_project(store, "SOURCE.PRJ", "VC0", "RESULT.PRJ", [{"id": "roof", "source_subarray_id": 1, "count": 2}], dry_run=False)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse(result["prepared"])
        self.assertIn("cannot access", result["issues"][0])
        self.assertEqual(sorted(str(p.relative_to(root)) for p in root.rglob("*")), before)
    def test_handoff_daily_profile_is_kept_and_hourly_cache_omitted(self):
        text = ("PVObject_UserNeeds=pvLoad\n  Comment=Daily\n  LoadType=DailyProfile\n"
                "  ValHour_1=1.000,2.000,3.000,6,\n  Day_1=1,2,3\nEnd of PVObject pvLoad\n")
        load = _load_records(objects(text))
        record = load["objects"][0]
        self.assertEqual(record["values"]["ValHour_1"], "1.000,2.000,3.000,6,")
        self.assertEqual(record["omitted_cache_fields"], ["Day_1"])
        self.assertFalse(load["hourly_cache_contents_included"])
    def test_handoff_uses_the_unique_hourly_source_not_nested_cache_fields(self):
        root = self.workspace()
        load_dir = root / "UserHourlyParams"
        load_dir.mkdir()
        (load_dir / "Load.csv").write_text("sample", encoding="utf-8")
        project = root / "Projects" / "Work.PRJ"
        project.write_text("PVObject_=pvProject\nEnd of PVObject pvProject\n", encoding="utf-8")
        store = VariantStore(root, ComponentStore(root))
        cache = ("      ParSimulH=TVarSimul\n        Varident=ELoadIN\n" "        Day_0101=+0+0\n      End of VarSimul=viELoadIN\n")
        source = f"      FileName=Load.csv\n      PathName={load_dir}\n"
        template = "    HourlyLoad=THourlyParams\n{}{}    End of THourlyParams\n"
        hourly = template.format(source, cache)
        decoy = "FileName=Decoy.csv\nPathName=C:\\Other\n"
        decoy_cache = cache.replace("        Day_", indent(decoy, "        ") + "        Day_")
        cases = (("valid", hourly),
            ("nested decoy", template.format(source, decoy_cache)), ("missing source", indent(decoy, "    ") + template.format("", decoy_cache)),
            ("duplicate typed HourlyLoad", hourly + hourly.replace("Load.csv", "Decoy.csv")))
        for label, body in cases:
            with self.subTest(case=label):
                text = grouped_variant().replace("End of PVObject pvVCalcul\n", (
                    f"  PVObject_UserNeeds=pvLoad\n{body}  End of PVObject pvLoad\nEnd of PVObject pvVCalcul\n"))
                project.with_suffix(".VC0").write_text(text, encoding="utf-8-sig")
                result = build_project_handoff(store, project=project.name, variant="VC0")
                if label == "duplicate typed HourlyLoad":
                    self.assertEqual(result["status"], "blocked", result)
                    self.assertIn("HourlyLoad", result["issues"][0])
                    self.assertEqual(result["external_dependencies"], [])
                    continue
                self.assertNotEqual(result["status"], "blocked", result)
                load, = result["saved"]["load"]["objects"]
                dep, = [item for item in result["external_dependencies"] if item["kind"] == "load"]
                has_source = label != "missing source"
                expected_name, expected_path = ("Load.csv", str(load_dir)) if has_source else (None, None)
                self.assertEqual((dep["name"], dep["saved_path"], dep["path_matches_workspace"]), (expected_name, expected_path, has_source))
                self.assertEqual(load["hourly_source"], {"file_name": expected_name, "saved_path": expected_path,
                    "workspace_folder": "UserHourlyParams", "workspace_file": has_source, "runtime_binding_verified": False})
                values = {"HourlyLoad": "THourlyParams", "ParSimulH": "TVarSimul", "Varident": "ELoadIN"}
                if has_source: values.update(FileName=expected_name, PathName=expected_path)
                self.assertEqual(load["values"], values)
                self.assertEqual(load["omitted_cache_fields"], ["Day_0101"])
    def test_handoff_resolves_only_verifiable_workspace_path_aliases(self):
        root = self.workspace()
        load_dir = root / "UserHourlyParams"
        other_dir = root / "Other"
        for folder in (load_dir, other_dir):
            folder.mkdir()
            (folder / "Load.csv").write_text("sample", encoding="utf-8")
        cases = [(load_dir, True), (other_dir, False), (other_dir / ".." / load_dir.name, True)]
        if os.name == "nt":
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.windll.kernel32.GetShortPathNameW(str(load_dir), buf, len(buf))
            if not 0 < size < len(buf) or Path(buf.value) == load_dir: self.skipTest("The workspace directory has no NTFS short alias")
            short = Path(buf.value)
            mixed = short.parent / load_dir.name if short.parent != load_dir.parent else load_dir.parent / short.name
            cases.extend([(short, True), (mixed, True)])
        else:
            cases.append((root / "USERHO~1", False))
        project = root / "Projects" / "Work.PRJ"
        project.write_text("PVObject_=pvProject\nEnd of PVObject pvProject\n", encoding="utf-8")
        store = VariantStore(root, ComponentStore(root))
        for directory, matches in cases:
            with self.subTest(directory=directory):
                text = grouped_variant().replace("End of PVObject pvVCalcul\n", ("  PVObject_UserNeeds=pvLoad\n    HourlyLoad=THourlyParams\n"
                    f"      FileName=Load.csv\n      PathName={directory}\n"
                    "    End of THourlyParams\n  End of PVObject pvLoad\nEnd of PVObject pvVCalcul\n"))
                project.with_suffix(".VC0").write_text(text, encoding="utf-8-sig")
                result = build_project_handoff(store, project=project.name, variant="VC0")
                self.assertNotEqual(result["status"], "blocked", result)
                load = next(item for item in result["external_dependencies"] if item["kind"] == "load")
                self.assertEqual(load["resolution"], "workspace")
                self.assertEqual(load["path_matches_workspace"], matches)
                self.assertEqual(any("PathName" in note for note in result["review_items"]), not matches)
    def test_discovery_rejects_float_inverter_count_and_allows_unbounded_tilt(self):
        root = self.workspace()
        components = FakeComponents(root, {"module.PAN": ("Lab", "440W"), "inverter.OND": ("Lab", "50kW")})
        spec = template_spec()
        store = FakeVariants(root, components, {"Template": {"variants": ["VC0"], "VC0": spec}})
        with patch("pvsyst_auto.engineering.review.electrical_inventory", side_effect=lambda kind, text: {"fields": {"source": text}}), \
                patch("pvsyst_auto.engineering.review.pan_validation_fields", return_value={}):
            for tilt in (95, "steep", float("nan")):
                with self.subTest(tilt=tilt):
                    result = discover_design_inputs(store, module_manufacturer="Lab", module_model="440W",
                                                    inverter_manufacturer="Lab", inverter_model="50kW",
                                                    template_project="Template.PRJ", variant="VC0", tilt=tilt)
                    self.assertEqual(result["status"], "ready", result)
                    self.assertFalse(any(item["field"] == "tilt" for item in result["issues"]))
            spec["parameters"]["subarrays"][0]["values"]["NInverter"] = "2.0"
            plan = {"status": "ready", "inverter_count": 2, "steps": [], "capacity_error_pct": 0.0, "issues": []}
            with patch("pvsyst_auto.engineering.review.plan_capacity", return_value=plan):
                rejected = discover_design_inputs(store, module_manufacturer="Lab", module_model="440W",
                                                  inverter_manufacturer="Lab", inverter_model="50kW", template_project="Template.PRJ", variant="VC0",
                                                  capacity={"target_dc_kw": 10.0})
            self.assertEqual(rejected["status"], "blocked", rejected)
            self.assertIsNone(rejected["selected"])
            template = rejected["candidates"]["templates"][0]
            self.assertFalse(template["valid"])
            self.assertIn("NInverter", "; ".join(template["reasons"]))
    def test_grouped_hardware_six_decimal_angles_and_rejection_reasons(self):
        source = {"orientations": [{"id": p["id"], "module_total": 18, "tilt_deg": p["tilt"], "field_azimuth_deg": p["azimuth"]} for p in PLANES]}
        native_tables = (("30.123457", "-12.300000"), ("20.000000", "90.000000"))
        baseline = grouped_variant()
        def verify(saved):
            return verify_grouped_hardware(objects(baseline), objects(saved), baseline.splitlines(True), saved.splitlines(True), source)
        for label, saved in (("re-serialized plane", grouped_variant(tilt_text="30.123457", tables=native_tables)),
                             ("unchanged plane", grouped_variant(tables=native_tables))):
            with self.subTest(label):
                result = verify(saved)
                self.assertTrue(result["source_orientations_preserved"])
                self.assertEqual([row["orientation_id"] for row in result["orientation_mapping"]], [1, 2])
                self.assertEqual(len(result["circuit_mapping"]), 2)
        moved = (("30.2", "-12.300000"), native_tables[1])
        for pattern, saved in (("changed FieldTilt", grouped_variant(tilt_text="30.2", tables=native_tables)),
                               ("Native PV table differs", grouped_variant(tables=moved)),
                               ("changed its inverter input power declaration", grouped_variant(tables=native_tables, extra="    PNomAC_InMPPT=5000\n"))):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ValueError, pattern): verify(saved)
    def test_source_profile_hemisphere_and_latitude_bounds(self):
        root = self.workspace()
        store = VariantStore(root, ComponentStore(root))
        def profile(latitude):
            text = SITE_VARIANT.format(latitude=latitude, branch=BRANCH.format(**PLANES[0]), array=ARRAY.format(extra="", **PLANES[0]))
            _, lines = store._text(text.replace("\n", "\r\n").encode("utf-8"))
            arrays, system = store._sections(lines)
            return source_profile(store, lines, arrays, system)
        self.assertEqual(profile("45.5")["site"]["latitude"], 45.5)
        for latitude, pattern in (("-33.9", "northern hemisphere"), ("-91", "Latitude must be >= -90")):
            with self.subTest(latitude=latitude):
                with self.assertRaisesRegex(ValueError, pattern): profile(latitude)


if __name__ == "__main__":
    unittest.main()

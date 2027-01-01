"""Compile bound PVsyst 8.1 field geometry, equipment and electrical circuits."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json

from .. import domain
from ..domain import Dependency, OutputContract, canonical_bytes, require
from . import effects as native_effects
from .circuit import render_circuit
from .materialize import digest, materialization_digest, relative, safe_name
from .outputs import emit_sfi
from .scene import _angle, horizon_rows, orientation_map, render_scene, verify_detailed_scene
from .storage import render_grid_storage_block, render_load_block, system_storage_fields
from .variant import _check_system, _orientations, blocks, count, lines, number, single, value


def _encoded(rows):
    return ("\r\n".join(rows) + "\r\n").encode("utf-8-sig")


def _nested(rows, indent):
    return [" " * indent + row for row in rows]


def _project(site, effects):
    albedo = native_effects.project_albedo(effects)
    return _encoded(["PVObject_=pvProject", "  Comment=Fixed field", "  Version=8.1.7", "  Flags=$00080010",
                     "MeteoFileName=Station.MET", "PVObject_SitePrj=pvSite", *_nested(site, 2),
                     "End of PVObject pvSite", albedo, "DesignTempMin=-10", "TempOper=50",
                     "TempOperMin=20", "TempOperMax=60", "LimOverloadLoss=3.00", "DiscrOrientDiff=6.00",
                     "SpreadMaxDiff=3.00", "MaxSystem_ShdRatio=1.50", "RegionMeteo=1", "CorrAlttemp=-0.0055",
                     "SiteMeteoMaxDistForList=10", "TranspositionAlgorithm=CircSolSeparate", "ACLossesRef=STC",
                     "End of PVObject pvProject"])


def _meteo(met, station, weather):
    rows = lines(met.partition(b"VarMeteo, list of")[0])
    header = rows[1:rows.index("PVObject_SiteMet=pvSite")]
    site = single(rows, "pvSite")
    require(value(header, "NomF") == "Station.MET" and value(header, "SiteM") == station.site,
            "converted weather identity mismatch")
    require(number(header, "TimeShiftTotalMin") == 0 and number(header, "PasAccum") == 60, "weather phase mismatch")
    require(number(site, "TimeZone") * 60 == station.offset, "weather time zone mismatch")
    for key, stamp in (("DateDebF", weather.timestamps_utc[0]), ("DateFinF", weather.timestamps_utc[-1])):
        local = datetime.fromtimestamp(stamp + station.offset * 60, timezone.utc)
        require(value(header, key) == local.strftime("%d/%m/%y %H:%M"), "weather coverage mismatch")
    fields = [row for row in header if row.partition("=")[0] not in ("Comment", "Version", "NomFSource", "NomFormat")]
    return ["  PVObject_MeteoSimul=pvMeteo", *_nested(fields, 4), "    PVObject_SiteMet=pvSite",
            *_nested(site, 6), "    End of PVObject pvSite", "  End of PVObject pvMeteo"]


def _bifacial_rows(spec: domain.ResolvedBifacial):
    child = "Tracker" if spec.model == "Trackers2D" else "Shed"
    kind = f"pvBiFacial{child}s"
    return ("PVObject_Bifacial=pvBiFacial", "  Flags=$00", f"  BifacialModel={spec.model}",
            f"  ParamOrigin={spec.param_origin}", f"  GroundAlbedo={spec.ground_albedo:.3f}",
            f"  BiFacialityFactor={spec.bifaciality_factor:.3f}", f"  RearShdFactor={spec.rear_shading_factor:.3f}",
            f"  MismatchLossFactor={spec.mismatch_loss_factor:.3f}", f"  PVObject_BiFacial{child}Model={kind}",
            "    Flags=$00", f"    HeightGr={spec.height_above_ground_m:.3f}", "    PitchUser=-1.000",
            "    NShedsUser=-1", "    ShedPitchComesFromUser=False", f"  End of PVObject {kind}",
            "End of PVObject pvBiFacial")


def _orientation(index, field, orientation=None):
    pair = orientation.pair if orientation else None
    track = orientation.mount.tracking if orientation else None
    rows = ["PVObject_=pvDomeOrient" if pair else "PVObject_=pvOrient", f"  Comment=Field {index}",
            "  Version=8.1.7", "  Flags=$00", f"  NoOrient={index}"]
    if track:
        rows.extend(["  FieldType=TrackHorizNSAxis", f"  AxisAzim={_angle(track.axis_azimuth_deg)}",
                     f"  MinPhi={_angle(track.min_phi_deg)}", f"  MaxPhi={_angle(track.max_phi_deg)}",
                     f"  CentralGap={track.central_gap_m:.2f}", f"  PitchSlope={track.pitch_slope_deg:.1f}",
                     f"  UsesBacktracking={track.backtracking}", "  PartialSystemNoRefField=-1",
                     "  PartialSystemNoSubField=1", "  PartialSystemMode=psmUserAll", "  PartialSystemInclObj=True",
                     "  UsesIrradOptimiz=False", "  UsesWindStow=False", "  WindStowSpeed=12.000",
                     "  WindStowPosition=0.000", f"  Pitch={field.pitch_m:.3f}",
                     f"  CollectorWidth={orientation.chord:.3f}", "  InactiveBandWidth1=0.000",
                     "  InactiveBandWidth2=0.000"])
    else:
        back = pair is not None and index > pair
        kind = ("DomeBackfaces" if back else "Dome") if pair else "FixedPlane"
        azimuth = -field.azimuth_deg if back else field.azimuth_deg
        rows.extend([f"  FieldType={kind}", f"  FieldTilt={_angle(field.tilt_deg)}",
                     f"  FieldAzim={_angle(azimuth)}", "  BaseSlope=0.0"])
    rows.extend(("  UsesTiltAver=False", "  UsesAzimAver=False", "  UsesSlopeAver=False", "  BTNoTrackers=-1,-1,"))
    if pair:
        rows.extend((f"  NoPairOrient={pair}", f"  IsMainOrient={index < pair}"))
    if orientation and orientation.bifacial:
        rows.extend(_nested(_bifacial_rows(orientation.bifacial), 2))
    rows.append("End of TDomeOrientGroup" if pair else "End of TOrientGroup")
    return rows


def _variant(site, meteo, fields, array, scene, limit, plant, load=None, battery_filename=None, *,
             station=None, weather=None):
    if plant:
        orientations = [_orientation(key, fields[orient.mount.plane_id], orient)
                        for key, orient in orientation_map(plant).items()]
    else:
        orientations = [_orientation(i, field) for i, field in enumerate(fields.values(), 1)]
    horizon = plant.horizon if plant else None
    storage = plant.storage if plant else None
    root = 0x00100001
    battery, dispatch = [], []
    if storage:
        require(battery_filename == storage.battery_file, "missing or mismatched BTR filename")
        require(storage.has_load == (load is not None), "storage load differs from solved model")
        if storage.grid_limit_kw is not None:
            limit = storage.grid_limit_kw
        battery = system_storage_fields(storage, battery_filename)
        if storage.has_load:
            root |= 0x00080000
            dispatch.extend(render_load_block(load, station, weather))
        dispatch.extend(render_grid_storage_block(storage))
    flags = (0x05000000 if limit is not None else 0) | (0x10000040 if storage else 0)
    control = [f"    Flags=${flags:08X}" if flags else "    Flags=$00"]
    if limit is not None:
        control.append(f"    PLimGrid={Decimal(str(limit)):f}")
    return _encoded(["PVObject_=pvVCalcul", "  Comment=Fixed field", "  Version=8.1.7", f"  Flags=${root:08X}",
                     "  SystemKindCustom=False", "  PRCorrTemp=False", "  PVObject_SiteSimul=pvSite", *_nested(site, 4),
                     "  End of PVObject pvSite", *meteo, *horizon_rows(horizon),
                     f"  Orientations, list of={len(orientations)} TOrientGroup",
                     *(row for block in orientations for row in _nested(block, 2)), "  End of Orientations",
                     "  PerezUsedInSimul=True",
                     "  TranspositionAlgorithm=CircSolSeparate", "  ACLossesRef=STC", *_nested(array, 2),
                     "  PVObject_System=pvSystem", *_nested(control, 0 if storage else 2),
                     "    SystemType=Grid", *battery,
                     "  End of PVObject pvSystem", *_nested(scene, 2), *dispatch, "End of PVObject pvVCalcul"])


def _verify_table(table, point, index, plane, survey, module):
    require(count(table, "NoOrient") == index and number(table, "DInclin") == Decimal(str(plane.tilt_deg))
            and number(table, "DAzimut") == Decimal(str(plane.azimuth_deg)), "saved table orientation mismatch")
    require(value(table, "DOrigine") == ",".join(f"{coordinate:.6f}" for coordinate in point), "table moved")
    width, length = survey["module_width_m"], survey["module_length_m"]
    require(value(table, "PanneauPVName") == f"{module};{width:.15g};{length:.15g}"
            and value(table, "ModuleOrient") == "moPortrait", "saved table module mismatch")
    require(count(table, "NModInHeight") == survey["rows"] and count(table, "NModInWidth") == survey["columns"]
            and value(table, "LongShed") == f"{survey['columns'] * width:.6f}"
            and value(table, "LargShed") == f"{survey['rows'] * length:.6f}", "saved table dimensions mismatch")
    require(count(table, "NElemChamps") == count(table, "TypeOrigine") == 1
            and all(number(table, key) == 0 for key in ("ModSpacingX", "ModSpacingY", "BaseSlope")),
            "unexpected table placement or spacing")


def verify_scene(variant, scene, model, origins):
    body = lines(variant)
    _orientations(model, body)
    _check_system(model.spec.intent, single(body, "pvVCalcul"))
    rows = single(body, "pvShading")
    require(rows == single(lines(scene), "pvShading"), "saved scene differs from bound SHD")
    if isinstance(model.spec.intent, domain.DetailedIntent):
        verify_detailed_scene(model, body, rows)
        return
    tables = blocks(rows, "pvShdArrayTable")
    planes = model.spec.planes
    groups = (origins,) if len(planes) == 1 else origins
    require(sum(map(len, groups)) == len(tables) and value(rows, "ListeObjets, list of") == f"{len(tables)} TShdObject",
            "saved scene table count mismatch")
    inventory = Counter()
    for string in model.spec.wiring.topology.strings:
        inventory[string.plane_id] += string.module_count
    module, = {item.module_model for item in model.spec.wiring.topology.strings}
    cursor = 0
    for index, (plane, points) in enumerate(zip(planes, groups, strict=True), 1):
        survey = json.loads(model.spec.ledger.cite(plane.geometry_fact_id, "geometry").normalized)
        require(len(points) * survey["columns"] * survey["rows"] == inventory[plane.plane_id],
                "saved scene module count mismatch")
        for point in points:
            require(count(tables[cursor], "NoObjCreated") == cursor + 2, "saved table identity mismatch")
            _verify_table(tables[cursor], point, index, plane, survey, module)
            cursor += 1
    objects = ",".join(str(index + 2) for index in range(cursor)) + ","
    require(value(single(rows, "pvShdObjectGroup"), "Objects") == objects, "saved scene group mismatch")


def _compiled_path(item):
    if item.role != "BTR":
        return relative(item)
    safe_name(item.name)
    require("/" not in item.name and item.name.endswith(".BTR"), "expected plain BTR dependency")
    return "ComposPV/Batteries/" + item.name


@dataclass(frozen=True)
class Compilation:
    dependencies: tuple[Dependency, ...]
    output: OutputContract
    inputs: tuple[tuple[str, bytes], ...]

    @property
    def materialization_sha256(self):
        if any(item.role == "BTR" for item in self.dependencies):
            # Include the physical battery destination in the same inventory identity as all other assets.
            entries = tuple(sorted((_compiled_path(item), item.role, item.sha256) for item in self.dependencies))
            return domain.fingerprint("native-materialization", entries)
        return materialization_digest(self.dependencies)


def _component_inputs(model, panel, inverter, components):
    entries = tuple(components)
    require(all(type(item) is tuple and len(item) == 3 for item in entries), "invalid component input")
    if all(item[0] == "BTR" for item in entries):
        require(panel and inverter, "component inputs required")
        entries += (("PAN", value(lines(panel), "Model"), panel), ("OND", value(lines(inverter), "Model"), inverter))
    kinds = {"PAN": "module", "OND": "inverter", "BTR": "battery"}
    unique = {}
    for kind, name, data in entries:
        require(kind in kinds and type(data) is bytes and value(lines(data), "Model") == name,
                "invalid component identity")
        require(unique.setdefault((kind, name), data) == data, "component model identity conflict")
    expected = {(item.kind, item.model): item.sha256 for item in model.spec.equipment}
    actual = {(kinds[kind], name): digest(data) for (kind, name), data in unique.items()}
    require(actual == expected, "component changed after solving")
    # Battery numbers follow the solved component order even if the byte inputs arrive reordered.
    batteries = [("BTR", item.model) for item in model.spec.equipment if item.kind == "battery"]
    pv = sorted(key for key in unique if key[0] != "BTR")
    return tuple((kind, name, unique[kind, name]) for kind, name in batteries + pv)


def _compile_context(model, field, origins, station, weather, met, sit, panel, inverter, components, parent_variant):
    site = single(lines(sit), "pvSite")
    require(bool(parent_variant) == (model.spec.parent is not None), "missing or unexpected parent variant")
    require(digest(met) == model.spec.intent.weather_sha256, "weather changed after solving")
    require(value(site, "Site") == model.spec.intent.site == station.site, "unrelated site")
    require(len(weather.timestamps_utc) == 8760 and weather.cadence_seconds == 3600, "annual hourly inputs required")
    components = _component_inputs(model, panel, inverter, components)
    output = OutputContract(digest(met), model.required_observations, "gregorian", weather.timestamps_utc[0],
                            weather.cadence_seconds, len(weather.timestamps_utc), weather.wind_m_s is not None)
    fields = (field,) if len(model.spec.planes) == 1 and not isinstance(field, tuple) else tuple(field)
    groups = (origins,) if len(model.spec.planes) == 1 and (not origins or isinstance(origins[0], tuple) and origins[0]
                                                            and isinstance(origins[0][0], (int, float))) else tuple(origins)
    for plane, survey in zip(model.spec.planes, fields, strict=True):
        citation = model.spec.ledger.cite(plane.geometry_fact_id, "geometry")
        require(canonical_bytes(survey).decode() == citation.normalized, "survey changed after solving")
    intent = model.spec.intent
    plant = intent.plant if isinstance(intent, domain.DetailedIntent) else None
    effects = plant.effects if plant is not None else domain.ResolvedEffects()
    by_plane = {p.plane_id: f for p, f in zip(model.spec.planes, fields, strict=True)}
    return site, components, output, by_plane, groups, plant, effects


def _component_assets(components):
    counts = Counter(kind for kind, _, _ in components)
    indices = Counter()
    assets, panels, inverters, sizes, batteries = [], {}, {}, {}, {}
    for kind, model, data in components:
        indices[kind] += 1
        prefix = {"PAN": "Panel", "OND": "Grid", "BTR": "Battery"}[kind]
        suffix = "" if counts[kind] == 1 else f"_{indices[kind]}"
        name = f"{prefix}{suffix}.{kind}"
        assets.append((kind, name, data))
        rows = lines(data)
        if kind == "PAN":
            panels[model] = name, single(rows, "pvIAM")
            sizes[model] = float(number(rows, "LargApp")), float(number(rows, "LongApp"))
        elif kind == "OND":
            inverters[model] = name, count(rows, "NbMPPT"), number(rows, "PNomConv")
        else:
            batteries[model] = name
    return assets, panels, inverters, sizes, batteries


def compile_field(model, field, origins, station, weather, met, sit, panel=None, inverter=None, *,
                  parent_variant=None, components=(), load: domain.LoadSeries | None = None):
    site, components, output, fields, groups, plant, effects = _compile_context(
        model, field, origins, station, weather, met, sit, panel, inverter, components, parent_variant)
    equipment, panels, inverters, sizes, batteries = _component_assets(components)
    battery = batteries[plant.storage.battery_model] if plant and plant.storage else None
    module_name = model.spec.wiring.topology.strings[0].module_model
    scene = render_scene(groups, fields, module_name, plant=plant, components=sizes)
    array = render_circuit(model, panels, inverters, effects)
    variant = _variant(site, _meteo(met, station, weather), fields, array, scene, model.spec.intent.export_limit_kw,
                       plant, load, battery, station=station, weather=weather)
    shading = _encoded(scene)
    verify_scene(variant, shading, model, origins)
    assets = [("PRJ", "Field.PRJ", _project(site, effects)),
              ("variant", "Field.VC1" if parent_variant else "Field.VC0", variant),
              ("MET", "Station.MET", met), ("SIT", "Station.SIT", sit),
              ("scene", "Field.SHD", shading), ("SFI", "Field.SFI", emit_sfi(output)),
              *equipment]
    if parent_variant:
        assets.append(("parent_variant", "Field.VC0", parent_variant))
    dependencies = tuple(Dependency(role, name, digest(data), True) for role, name, data in assets)
    return Compilation(dependencies, output, tuple((name, data) for _, name, data in assets))

"""PVsyst 8.1 fixed planes, physical inverter circuits and explicit survey tables."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from itertools import groupby
import json
import re

from ..domain import Dependency, OutputContract, canonical_bytes, require
from .materialize import digest, materialization_digest
from .outputs import emit_sfi
from .variant import _check_limit, _orientations, blocks, count, lines, number, own_fields, single, value


def _encoded(rows):
    return ("\r\n".join(rows) + "\r\n").encode("utf-8-sig")


def _nested(rows, indent):
    return [" " * indent + row for row in rows]


def _angle(degrees):
    exact = Decimal(str(degrees))
    return f"{exact:.6f}" if exact == exact.quantize(Decimal("0.000001")) else f"{exact:f}"


def _project(site):
    return _encoded(["PVObject_=pvProject", "  Comment=Fixed field", "  Version=8.1.7", "  Flags=$00080010",
                     "MeteoFileName=Station.MET", "PVObject_SitePrj=pvSite", *_nested(site, 2),
                     "End of PVObject pvSite", "Albedo=" + "0.200," * 12, "DesignTempMin=-10", "TempOper=50",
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


def _layouts(model):
    assignments = defaultdict(lambda: defaultdict(list))
    for string in model.spec.wiring.topology.strings:
        assignments[string.inverter_id][string.mppt].append(string)
    for device in model.inverters:
        ports = assignments[device.inverter_id]
        require(sorted(ports) == list(range(1, len(ports) + 1)), "cannot renumber sparse physical MPPTs")
        layout = []
        for index in sorted(ports):
            group = ports[index]
            types = {(item.plane_id, item.module_model, item.module_count) for item in group}
            require(len(types) == 1, "mixed parallel strings on a physical MPPT")
            layout.append((types.pop(), len(group)))
        yield device.mppt_count, tuple(layout)


def _branch(identifier, parallel, repeat, direct):
    identity = [f"SubArrayId={identifier}", f"SubArrayName=Field {identifier}"]
    leaf = ["StringNode Start;", f"  NElements={parallel}", *_nested(identity, 2), "StringNode End;"]
    if direct:
        return leaf
    return ["MPPTNode Start;", f"  NElements={repeat}", *_nested(identity, 2), "  Children=Start",
            *_nested(leaf, 4), "  Children=End", "MPPTNode End;"]


def _circuit(nodes):
    return ["  PVObject_SystemCircuit=pvCircuit", "    Version=8.1.7", "    Flags=$00", "    PaperOrient=poPortrait",
            "    ShowLegend=True", "    BaseNode=Start", "      InjectionPointNode Start;", "        NElements=1",
            "        Children=Start", *_nested(nodes, 10), "        Children=End",
            "      InjectionPointNode End;", "    BaseNode=End",
            "  End of PVObject pvCircuit"]


def _array(model, rating, panel):
    orientations = {plane.plane_id: index for index, plane in enumerate(model.spec.planes, 1)}
    losses = {item.kind: Decimal(str(item.fraction)) for item in model.losses}
    nodes, arrays = [], []
    start = 1
    iam = single(lines(panel), "pvIAM")
    for (ports, layout), devices in groupby(_layouts(model)):
        quantity = sum(1 for _ in devices)
        trackers = Counter(key for key, parallel in layout)
        identifiers = {key: index for index, key in enumerate(trackers, start)}
        shared = len(identifiers) > 1
        parent = 0 if shared else start
        nodes.extend(["InverterNode Start;", f"  NElements={quantity}", f"  SubArrayId={parent}",
                      f"  SubArrayName=Field {parent}", "  Children=Start"])
        for (key, parallel), repeats in groupby(layout):
            branch = _branch(identifiers[key], parallel, sum(1 for _ in repeats), ports == 1)
            nodes.extend(_nested(branch, 4))
        nodes.extend(["  Children=End", "InverterNode End;"])
        for key, identifier in identifiers.items():
            plane, module, series = key
            orientation = orientations[plane]
            strings = quantity * sum(size for kind, size in layout if kind == key)
            channels = 1 if ports == 1 else quantity * trackers[key]
            arrays.extend(_subarray(identifier, orientation, series, strings, quantity, channels,
                                    start if shared else -1, rating / ports, losses, iam))
        start += len(identifiers)
    return ["  PVObject_PVMainArray=pvMainArray", "    Flags=$00100400", "  Flags2=$082A", "  UFactor=20.0",
            "  Alpha=0.9", "  UFAverEffic=18.4", "  MVNbTransfos=1", "  UseSpectralCorr=False",
            *_circuit(nodes), "  SubArrays=Start", *arrays, "  EndTags", "  End of PVObject pvMainArray"]


def _subarray(identifier, orientation, series, strings, devices, channels, sharing, rating, losses, iam):
    flags = "$001A0402" if sharing >= 0 else "$001A0002"
    mismatch = losses["mismatch"] * 100
    wiring = losses["dc_wiring"] * 100
    return ["    PVObject_=pvSubArray", f"      Comment=Field {identifier}",
            "      Version=8.1.7", f"      Flags={flags}", "      Flags2=$0020", f"      SubArrayId={identifier}",
            "      PVModule=Panel.PAN", "      GInverter=Grid.OND", f"      NModSerie={series}",
            f"      NStringCh={strings}", f"      NStrOrient1={strings}", f"      NoOrientation={orientation}",
            f"      NInverter={devices}", f"      NInvMPPT={channels}", "      SEIsHeterogeneousString=False,",
            f"      PowerSharingInverterId={sharing}", f"      PNomAC_InMPPT={rating:.6f}", "      PQualityModU=0.00",
            "      PQualityModI=0.00", "      PQualityModP=0.00", f"      PMismMPP={mismatch:f}",
            "      PMismUFixe=2.50", "      LIDLoss=0.00", "      LightSoaking=0.00", "      RSCablageCh=0.000",
            f"      RSCablagePC={wiring:f}", "      VDiodeSerie=0.00", "      PVObject_IAM=pvIAM",
            *_nested(iam, 8), "      End of PVObject pvIAM",
            "      WiringResistance=TWiringResistance", "        TypeLayout=1", "        TypeMetal=1",
            "        NGroupS=1", "        NGroupP=1", "        NChamp=1", "        Resistivity=18.800",
            f"        TargetLoss={losses['dc_wiring']:f}", "        NoSect=1,1,1,", "      EndTags",
            "      ACWireNoSect=0", "      ACWireLength=0.0", "    End of PVObject pvSubArray"]


def _table(index, orientation, origin, field, panel):
    point = ",".join(f"{coordinate:.6f}" for coordinate in origin)
    return [f"      PVObject_{index}=pvShdArrayTable", "        Version=8.1.7", "        Flags=$02200024",
            f"        NoObjCreated={index + 1}", "        NPElemRes=10", "        ColorTechn=$00FF0000",
            "        ColorSurf=$00FF9999", "        ColorBord=$00505050", f"        DOrigine={point}",
            f"        DInclin={_angle(field.tilt_deg)}", "        BaseSlope=0.000000", f"        DAzimut={_angle(field.azimuth_deg)}",
            "        Source=osPVCollada", "      NElemChamps=1", f"      NoOrient={orientation}",
            f"      PanneauPVName={panel};{field.module_width_m:.15g};{field.module_length_m:.15g}",
            "      ModSpacingX=0.000", "      ModSpacingY=0.000", f"      NModInHeight={field.rows}",
            f"      NModInWidth={field.columns}", "      ModuleOrient=moPortrait",
            f"        LongShed={field.columns * field.module_width_m:.6f}",
            f"        LargShed={field.rows * field.module_length_m:.6f}", "        Cadre=0.000000,0.000000,0.000000,0.000000,",
            "      TypeOrigine=1", "      End of PVObject pvShdArrayTable"]


def _scene(groups, fields, panel):
    require(re.fullmatch(r"[\w. -]+", panel), "invalid scene component name")
    tables, objects = [], []
    for orientation, (origins, field) in enumerate(zip(groups, fields, strict=True), 1):
        for origin in origins:
            tables.extend(_table(len(objects) + 1, orientation, origin, field, panel))
            objects.append(str(len(objects) + 2))
    return ["  PVObject_Ombrage=pvShading", "    Comment=Survey", "    Flags=$20000100", "    Precision=1",
            "    FracOmbreMod=1.000", "    FracOmbreThin=0.400", "    DisplayedRef=refGeographical",
            f"    ListeObjets, list of={len(objects)} TShdObject", *tables, "    End of ListeObjets",
            "    ObjectsGroups, list of=1 TGroupeObjetsOmbrage", "      ObjectsGroup=1",
            "        PVObject_=pvShdObjectGroup", "          Comment=Survey", "          Version=8.1.7",
            "          Flags=$00", f"          Objects={','.join(objects)},", "        End of PVObject pvShdObjectGroup",
            "    End of List ObjectsGroups", "  End of PVObject pvShading"]


def _orientation(index, field):
    return ["    PVObject_=pvOrient", f"      Comment=Field {index}", "      Version=8.1.7", "      Flags=$00",
            f"    NoOrient={index}", "    FieldType=FixedPlane", f"    FieldTilt={_angle(field.tilt_deg)}",
            f"    FieldAzim={_angle(field.azimuth_deg)}", "    BaseSlope=0.0", "    UsesTiltAver=False",
            "    UsesAzimAver=False", "    UsesSlopeAver=False", "    BTNoTrackers=-1,-1,", "    End of TOrientGroup"]


def _variant(site, meteo, fields, array, scene, limit):
    orientations = [row for index, field in enumerate(fields, 1) for row in _orientation(index, field)]
    control = ["    Flags=$00"] if limit is None else ["    Flags=$05000000", f"    PLimGrid={Decimal(str(limit)):f}"]
    return _encoded(["PVObject_=pvVCalcul", "  Comment=Fixed field", "  Version=8.1.7", "  Flags=$00100001",
                     "  SystemKindCustom=False", "  PRCorrTemp=False", "  PVObject_SiteSimul=pvSite",
                     *_nested(site, 4), "  End of PVObject pvSite", *meteo,
                     f"  Orientations, list of={len(fields)} TOrientGroup", *orientations,
                     "  End of Orientations", "  PerezUsedInSimul=True",
                     "  TranspositionAlgorithm=CircSolSeparate", "  ACLossesRef=STC", *array,
                     "  PVObject_System=pvSystem", *control, "    SystemType=Grid", "  End of PVObject pvSystem",
                     *scene, "End of PVObject pvVCalcul"])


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
    _check_limit(own_fields(single(body, "pvSystem")), model.spec.intent.export_limit_kw)
    rows = single(body, "pvShading")
    require(rows == single(lines(scene), "pvShading"), "saved scene differs from bound SHD")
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


@dataclass(frozen=True)
class Compilation:
    dependencies: tuple[Dependency, ...]
    output: OutputContract
    inputs: tuple[tuple[str, bytes], ...]

    @property
    def materialization_sha256(self):
        return materialization_digest(self.dependencies)


def compile_field(model, field, origins, station, weather, met, sit, panel, inverter, *, parent_variant=None):
    site = single(lines(sit), "pvSite")
    require(bool(parent_variant) == (model.spec.parent is not None), "missing or unexpected parent variant")
    require(digest(met) == model.spec.intent.weather_sha256, "weather changed after solving")
    require(value(site, "Site") == model.spec.intent.site == station.site, "unrelated site")
    require(len(weather.timestamps_utc) == 8760 and weather.cadence_seconds == 3600, "annual hourly inputs required")
    output = OutputContract(digest(met), model.required_observations, "gregorian", weather.timestamps_utc[0],
                            weather.cadence_seconds, len(weather.timestamps_utc), weather.wind_m_s is not None)
    rating = number(lines(inverter), "PNomConv")
    require(rating > 0, "invalid nominal inverter power")
    require({device.mppt_count for device in model.inverters} == {count(lines(inverter), "NbMPPT")},
            "physical MPPT count differs from OND")
    fields = (field,) if len(model.spec.planes) == 1 else field
    groups = (origins,) if len(model.spec.planes) == 1 else origins
    for plane, survey in zip(model.spec.planes, fields, strict=True):
        citation = model.spec.ledger.cite(plane.geometry_fact_id, "geometry")
        require(canonical_bytes(survey).decode() == citation.normalized, "survey changed after solving")
    require({item.kind: item.sha256 for item in model.spec.equipment} ==
            {"module": digest(panel), "inverter": digest(inverter)}, "component changed after solving")
    limit = model.spec.intent.export_limit_kw
    scene = _scene(groups, fields, model.spec.wiring.topology.strings[0].module_model)
    variant = _variant(site, _meteo(met, station, weather), fields, _array(model, rating, panel), scene, limit)
    verify_scene(variant, _encoded(scene), model, origins)
    assets = [("PRJ", "Field.PRJ", _project(site)), ("variant", "Field.VC1" if parent_variant else "Field.VC0", variant),
              ("PAN", "Panel.PAN", panel), ("OND", "Grid.OND", inverter), ("MET", "Station.MET", met),
              ("SIT", "Station.SIT", sit), ("scene", "Field.SHD", _encoded(scene)), ("SFI", "Field.SFI", emit_sfi(output))]
    if parent_variant:
        assets.append(("parent_variant", "Field.VC0", parent_variant))
    dependencies = tuple(Dependency(role, name, digest(data), True) for role, name, data in assets)
    return Compilation(dependencies, output, tuple((name, data) for _, name, data in assets))

"""PVsyst 8.1 fixed-plane projects with one homogeneous string group and explicit tables."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import re

from ..domain import Dependency, OutputContract, require
from .materialize import digest, materialization_digest
from .outputs import emit_sfi
from .variant import blocks, count, lines, number, single, value


def _encoded(rows):
    return ("\r\n".join(rows) + "\r\n").encode("utf-8-sig")


def _nested(rows, indent):
    return [" " * indent + row for row in rows]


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


def _circuit(devices, strings):
    return ["  PVObject_SystemCircuit=pvCircuit", "    Version=8.1.7", "    Flags=$00", "    PaperOrient=poPortrait",
            "    ShowLegend=True", "    BaseNode=Start", "      InjectionPointNode Start;", "        NElements=1",
            "        Children=Start", "          InverterNode Start;", f"            NElements={devices}",
            "            SubArrayId=1", "            SubArrayName=Fixed", "            Children=Start",
            "              StringNode Start;", f"                NElements={strings}", "                SubArrayId=1",
            "                SubArrayName=Fixed", "              StringNode End;", "            Children=End",
            "          InverterNode End;", "        Children=End", "      InjectionPointNode End;", "    BaseNode=End",
            "  End of PVObject pvCircuit"]


def _array(model, field, rating, panel):
    strings = model.spec.wiring.topology.strings
    series = {item.module_count for item in strings}
    parallel = set(Counter(item.inverter_id for item in strings).values())
    require(len(series) == len(parallel) == 1 and all(item.mppt == 1 for item in strings)
            and all(item.mppt_count == 1 for item in model.inverters), "require uniform single-tracker circuits")
    devices = len(model.inverters)
    return ["  PVObject_PVMainArray=pvMainArray", "    Flags=$00100400", "  Flags2=$082A", "  UFactor=20.0",
            "  Alpha=0.9", "  UFAverEffic=18.4", "  MVNbTransfos=1", "  UseSpectralCorr=False",
            *_circuit(devices, parallel.pop()), "  SubArrays=Start", "    PVObject_=pvSubArray", "      Comment=Fixed",
            "      Version=8.1.7", "      Flags=$001A0002", "      Flags2=$0020", "      SubArrayId=1",
            "      PVModule=Panel.PAN", "      GInverter=Grid.OND", f"      NModSerie={series.pop()}",
            f"      NStringCh={len(strings)}", f"      NStrOrient1={len(strings)}", "      NoOrientation=1",
            f"      NInverter={devices}", "      NInvMPPT=1", "      SEIsHeterogeneousString=False,",
            "      PowerSharingInverterId=-1", f"      PNomAC_InMPPT={rating:.2f}", "      PQualityModU=0.00",
            "      PQualityModI=0.00", "      PQualityModP=0.00", f"      PMismMPP={field.mismatch * 100:.2f}",
            "      PMismUFixe=2.50", "      LIDLoss=0.00", "      LightSoaking=0.00", "      RSCablageCh=0.000",
            f"      RSCablagePC={field.wiring_loss * 100:.2f}", "      VDiodeSerie=0.00", "      PVObject_IAM=pvIAM",
            *_nested(single(lines(panel), "pvIAM"), 8), "      End of PVObject pvIAM",
            "      WiringResistance=TWiringResistance", "        TypeLayout=1", "        TypeMetal=1",
            "        NGroupS=1", "        NGroupP=1", "        NChamp=1", "        Resistivity=18.800",
            f"        TargetLoss={field.wiring_loss}", "        NoSect=1,1,1,", "      EndTags",
            "      ACWireNoSect=0", "      ACWireLength=0.0", "    End of PVObject pvSubArray", "  EndTags",
            "  End of PVObject pvMainArray"]


def _table(index, origin, field, panel):
    point = ",".join(f"{coordinate:.6f}" for coordinate in origin)
    return [f"      PVObject_{index}=pvShdArrayTable", "        Version=8.1.7", "        Flags=$02200024",
            f"        NoObjCreated={index + 1}", "        NPElemRes=10", "        ColorTechn=$00FF0000",
            "        ColorSurf=$00FF9999", "        ColorBord=$00505050", f"        DOrigine={point}",
            f"        DInclin={field.tilt_deg:.6f}", "        BaseSlope=0.000000", f"        DAzimut={field.azimuth_deg:.6f}",
            "        Source=osPVCollada", "      NElemChamps=1", "      NoOrient=1",
            f"      PanneauPVName={panel};{field.module_width_m:g};{field.module_length_m:g}",
            "      ModSpacingX=0.000", "      ModSpacingY=0.000", f"      NModInHeight={field.rows}",
            f"      NModInWidth={field.columns}", "      ModuleOrient=moPortrait",
            f"        LongShed={field.columns * field.module_width_m:.6f}",
            f"        LargShed={field.rows * field.module_length_m:.6f}", "        Cadre=0.000000,0.000000,0.000000,0.000000,",
            "      TypeOrigine=1", "      End of PVObject pvShdArrayTable"]


def _scene(origins, field, panel):
    require(re.fullmatch(r"[\w. -]+", panel), "invalid scene component name")
    tables = [line for index, origin in enumerate(origins, 1) for line in _table(index, origin, field, panel)]
    objects = ",".join(str(index + 2) for index in range(len(origins)))
    return ["  PVObject_Ombrage=pvShading", "    Comment=Survey", "    Flags=$20000100", "    Precision=1",
            "    FracOmbreMod=1.000", "    FracOmbreThin=0.400", "    DisplayedRef=refGeographical",
            f"    ListeObjets, list of={len(origins)} TShdObject", *tables, "    End of ListeObjets",
            "    ObjectsGroups, list of=1 TGroupeObjetsOmbrage", "      ObjectsGroup=1",
            "        PVObject_=pvShdObjectGroup", "          Comment=Survey", "          Version=8.1.7",
            "          Flags=$00", f"          Objects={objects},", "        End of PVObject pvShdObjectGroup",
            "    End of List ObjectsGroups", "  End of PVObject pvShading"]


def _variant(site, meteo, field, array, scene):
    return _encoded(["PVObject_=pvVCalcul", "  Comment=Fixed field", "  Version=8.1.7", "  Flags=$00100001",
                     "  SystemKindCustom=False", "  PRCorrTemp=False", "  PVObject_SiteSimul=pvSite",
                     *_nested(site, 4), "  End of PVObject pvSite", *meteo, "  Orientations, list of=1 TOrientGroup",
                     "    PVObject_=pvOrient", "      Comment=Fixed", "      Version=8.1.7", "      Flags=$00",
                     "    NoOrient=1", "    FieldType=FixedPlane", f"    FieldTilt={field.tilt_deg:.2f}",
                     f"    FieldAzim={field.azimuth_deg:.2f}", "    BaseSlope=0.0", "    UsesTiltAver=False",
                     "    UsesAzimAver=False", "    UsesSlopeAver=False", "    BTNoTrackers=-1,-1,",
                     "    End of TOrientGroup", "  End of Orientations", "  PerezUsedInSimul=True",
                     "  TranspositionAlgorithm=CircSolSeparate", "  ACLossesRef=STC", *array,
                     "  PVObject_System=pvSystem", "    Flags=$00", "    SystemType=Grid", "  End of PVObject pvSystem",
                     *scene, "End of PVObject pvVCalcul"])


def verify_scene(variant, scene, model, origins):
    rows = single(lines(variant), "pvShading")
    require(rows == single(lines(scene), "pvShading"), "saved scene differs from bound SHD")
    tables = blocks(rows, "pvShdArrayTable")
    plane, = model.spec.planes
    total = 0
    for table, point in zip(tables, origins, strict=True):
        require(count(table, "NoOrient") == 1 and float(number(table, "DInclin")) == plane.tilt_deg
                and float(number(table, "DAzimut")) == plane.azimuth_deg, "saved table orientation mismatch")
        require(value(table, "DOrigine") == ",".join(f"{coordinate:.6f}" for coordinate in point), "table moved")
        total += count(table, "NModInHeight") * count(table, "NModInWidth")
    require(total == model.spec.intent.module_count, "saved scene module count mismatch")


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
    require(value(site, "Site") == model.spec.intent.site == station.site, "unrelated site")
    require(len(weather.timestamps_utc) == 8760 and weather.cadence_seconds == 3600, "annual hourly inputs required")
    output = OutputContract(digest(met), model.required_observations, "gregorian", weather.timestamps_utc[0],
                            weather.cadence_seconds, len(weather.timestamps_utc), weather.wind_m_s is not None)
    rating = number(lines(inverter), "PNomConv")
    scene = _scene(origins, field, model.spec.wiring.topology.strings[0].module_model)
    variant = _variant(site, _meteo(met, station, weather), field, _array(model, field, rating, panel), scene)
    verify_scene(variant, _encoded(scene), model, origins)
    assets = [("PRJ", "Field.PRJ", _project(site)), ("variant", "Field.VC1" if parent_variant else "Field.VC0", variant),
              ("PAN", "Panel.PAN", panel), ("OND", "Grid.OND", inverter), ("MET", "Station.MET", met),
              ("SIT", "Station.SIT", sit), ("scene", "Field.SHD", _encoded(scene)), ("SFI", "Field.SFI", emit_sfi(output))]
    if parent_variant:
        assets.append(("parent_variant", "Field.VC0", parent_variant))
    dependencies = tuple(Dependency(role, name, digest(data), True) for role, name, data in assets)
    return Compilation(dependencies, output, tuple((name, data) for _, name, data in assets))

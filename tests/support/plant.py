"""Synthetic source documents. These values are not measurements or production forecasts."""

from datetime import datetime, timedelta
from hashlib import sha256
import math
from typing import NamedTuple

from pvsyst_auto.domain import NativeComponentSnapshot, NativeField, canonical_bytes
from pvsyst_auto.intake.packet import Document, Station
from pvsyst_auto.modeling.project import Field


PANEL = b"""PVObject_=pvModule
  Comment=Survey Mono361
  Version=8.1.7
  Flags=$00
  PVObject_Commercial=pvCommercial
    Flags=$0041
    Manufacturer=Survey
    Model=Mono361
    DataSource=Synthetic engineering sample
    Width=1.000
    Height=1.800
    Depth=0.035
  End of PVObject pvCommercial
  Technol=mtSiMono
  NCelS=60
  NCelP=1
  NDiode=3
  SubModuleLayout=slInLength
  LargApp=1.000
  LongApp=1.800
  GRef=1000
  TRef=25.0
  PNom=361
  Absorb=0.900
  VMaxIEC=1500
  ISC=10.000
  Voc=45.00
  Imp=9.500
  Vmp=38.00
  MuISC=5.000
  muVocSpec=-135.0
  muPmpReq=-0.380
  RShunt=500.0
  Rp_0=2000.0
  Rp_Exp=5.5
  RSerie=0.200
  Gamma=1.04977
  muGamma=-0.0004
  PVObject_IAM=pvIAM
    Flags=$00
    IAMMode=FresnelAR
    N_Glass=1.526
    N_EVA=1.490
    N_ARCoating=1.290
    DGlass=4.00
    DArCoating=0.100
    IAMProfile=TCubicProfile
      NPtsMax=9
      NPtsEff=9
      LastCompile=$B18D
      Mode=3
      Point_1=0.0,1.00000
      Point_2=30.0,0.99896
      Point_3=50.0,0.98727
      Point_4=60.0,0.96252
      Point_5=70.0,0.89160
      Point_6=75.0,0.81433
      Point_7=80.0,0.67885
      Point_8=85.0,0.43754
      Point_9=90.0,0.00000
    End of TCubicProfile
  End of PVObject pvIAM
End of PVObject pvModule
"""

INVERTER = b"""PVObject_=pvGInverter
  Comment=Survey Grid20
  Version=8.1.7
  Flags=$0570
  PVObject_Commercial=pvCommercial
    Flags=$0041
    Manufacturer=Survey
    Model=Grid20
    DataSource=Synthetic engineering sample
  End of PVObject pvCommercial
  Transfo=Without
  Converter=TConverter
    PNomConv=20.000
    PMaxOUT=20.000
    VOutConv=400.0
    VMppMin=200
    VMPPMax=950
    VAbsMax=1100
    PSeuil=95.0
    EfficMax=98.00
    EfficEuro=97.10
    FResNorm=3.00
    ModeOper=MPPT
    CompPMax=Lim
    CompVMax=Lim
    MonoTri=Tri
    ModeAffEnum=Efficf_PIn
    UnitAffEnum=kW
    IDCMax=40.000
    INomAC=28.868
    TPNom=50.0
    TPMax=60.0
    TPLim1=60.0
    PInEffMax=12000.000
    PThreshEff=95.00
    ProfilPIO=TCubicProfile
      NPtsMax=11
      NPtsEff=8
      Mode=1
      Point_1=95,0
      Point_2=600,550
      Point_3=1000,945
      Point_4=2000,1930
      Point_5=4000,3900
      Point_6=6000,5870
      Point_7=12000,11760
      Point_8=20500,20000
    End of TCubicProfile
  End of TConverter
  NbInputs=3
  NbMPPT=1
  IscMax=48.0
  MasterSlave=No_M_S
  Night_Loss=3.0
End of PVObject pvGInverter
"""


class ComponentSample(NamedTuple):
    data: bytes
    snapshot: NativeComponentSnapshot


def panel_sample(model, width="1.000", length="1.800", *, omit_length=False):
    data = PANEL.replace(b"Mono361", model.encode()).replace(b"=1.000\n", f"={width}\n".encode())
    data = data.replace(b"=1.800\n", f"={length}\n".encode())
    ratings = dict(Technol="mtSiMono", NCelS="60", LargApp=width, GRef="1000", TRef="25.0", PNom="361",
                   VMaxIEC="1500", ISC="10.000", Voc="45.00", Imp="9.500", Vmp="38.00", MuISC="5.000",
                   RShunt="500.0", Rp_0="2000.0", Rp_Exp="5.5", RSerie="0.200", Gamma="1.04977", muGamma="-0.0004")
    if omit_length:
        data = data.replace(f"  LongApp={length}\n".encode(), b"")
    else:
        ratings["LongApp"] = length
    fields = tuple(NativeField(("pvModule",), key, raw) for key, raw in ratings.items())
    snapshot = NativeComponentSnapshot("PAN", sha256(data).hexdigest(), fields, model,
                                       operating_current_a=9.5, short_circuit_current_a=10)
    return ComponentSample(data, snapshot)


def inverter_sample(model, *, roof=False):
    data = INVERTER.replace(b"Grid20", model.encode())
    trackers, terminals = (3, 2) if roof else (1, 3)
    if roof:
        data = data.replace(b"NbInputs=3", b"NbInputs=6").replace(b"NbMPPT=1", b"NbMPPT=3")
    converter = dict(PNomConv="20.000", PMaxOUT="20.000", VMppMin="200", VMPPMax="950", VAbsMax="1100",
                     ModeOper="MPPT", IDCMax="40.000")
    root = dict(NbInputs=str(trackers * terminals), NbMPPT=str(trackers), IscMax="48.0")
    fields = tuple(NativeField(("pvGInverter", "Converter"), key, raw) for key, raw in converter.items())
    fields += tuple(NativeField(("pvGInverter",), key, raw) for key, raw in root.items())
    snapshot = NativeComponentSnapshot("OND", sha256(data).hexdigest(), fields, model, trackers, terminals, 40, 48)
    return ComponentSample(data, snapshot)


def station():
    rows = ["timestamp,temperature_c,ghi_w_m2,dhi_w_m2,wind_m_s"]
    latitude = math.radians(35)
    for index in range(8760):
        stamp = datetime(2025, 1, 1) + timedelta(hours=index)
        declination = math.radians(23.44) * math.sin(2 * math.pi * (index // 24 - 80) / 365)
        angle = math.radians((stamp.hour - 11.5) * 15)
        height = math.sin(latitude) * math.sin(declination) + math.cos(latitude) * math.cos(declination) * math.cos(angle)
        clarity = 1080 if index // 24 % 5 == 0 else 795
        global_watts = round(clarity * max(0, height) ** 1.12)
        rows.append(f"{stamp:%Y-%m-%dT%H:%M},{15 + global_watts // 60},{global_watts},{global_watts // 4},{2 + index % 3}")
    return ("\n".join(rows) + "\n").encode()


def documents(*, roof=False, parent=None, sensitivity=False, authorization=None):
    devices = 2 if roof else 54
    tilt = 10 if roof else 20 if parent else 18
    field = Field("ci_roof" if roof else "fixed_ground", tilt, 0, 18.1, 10.7 if roof else 540,
                  8 if roof else 0.8, 10, 1, 1.8, 18, 6 if roof else 3, 0.015, 0.01)
    revision = "B" if parent else "A"
    if authorization is None:
        authorization = f"Tilt {tilt} deg retain circuits {parent.spec_id}" if parent else "Owner approval signed 25A"
    survey = ["Plane: South", "Geometry: " + canonical_bytes(field).decode()]
    if roof:
        survey.append("Study only authority: Owner study permit S-14" if sensitivity else "Roof section: Section A-12")
    ownership = ["Site: Mesa", f"Total modules: {devices * 54}", "Module model: Mono361", "Inverter model: Grid20",
                 f"Authorization: {authorization}", f"Approved capacity: {devices * 20} kW",
                 "Zero loss comparison basis: Compare metered export independently of clipping"]
    circuits = ["string,plane,module,count,inverter,mppt"]
    for device in range(devices):
        for slot in range(3):
            circuits.append(f"S{device:03d}-{slot},South,Mono361,18,INV{device:03d},1")
    return (Document("Survey.txt", "text", revision, "\n".join(survey).encode()),
            Document("Permit.txt", "text", revision, "\n".join(ownership).encode()),
            Document("Rates.txt", "commercial", "A", b"Export rate: 0.08 USD/kWh\nImport rate: 0.18 USD/kWh"),
            Document("Wiring.csv", "proposal" if roof or parent else "installed", revision, "\n".join(circuits).encode()),
            Document("Panel.PAN", "PAN", "A", PANEL), Document("Grid.OND", "OND", "A", INVERTER),
            Document("Station.json", "station", "A", canonical_bytes(Station("Mesa", 35, -105, 1500, "US", -420))),
            Document("Weather.csv", "weather", "A", station()))


def comparison_documents(scope, parent):
    sources = documents(parent=parent)
    survey = (f"Layout survey\nProject: {scope}\nRevision: B\nFamily: fixed ground\nPlane ID: South\n"
              "Width: 18.1 m; Depth: 540 m; Elevation: 0.8 m\nRow pitch: 10 m; Tilt: 20 deg; Azimuth: 0 deg\n"
              "Columns: 18; Rows: 3; Module width: 1 m; Module length: 1.8 m\nWiring loss: 1.5 %; Mismatch: 1 %")
    owner = (f"Signed owner instruction\nProject: {scope}\nRevision: B\nSigned by: North Estate\n"
             "Compare proposed designs candidate-1 and candidate-2 and authorize proposed wiring.\n"
             "Candidates: candidate-1, candidate-2; Reference candidate: candidate-1\n"
             "Authorized changes: candidate-2 changes wiring loss of South to 4 %.\n"
             "Authorized changes: candidate-2 changes tilt of South to 8 deg.\n"
             "Maximize annual grid energy. At most 2 native simulations.")
    permit = next(item for item in sources if item.name == "Permit.txt")
    terms = b"\n".join(line for line in permit.data.splitlines() if not line.startswith(b"Authorization:"))
    shared = tuple(item for item in sources if item.name not in ("Permit.txt", "Survey.txt"))
    return (*shared, Document("Permit.txt", "text", "B", terms), Document("Options.txt", "authority", "B", owner.encode()),
            Document("Layout.txt", "survey", "B", survey.encode()))


def components(service, inspection):
    return tuple(service.prepare_component(inspection.document(kind)) for kind in ("PAN", "OND"))

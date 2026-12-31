"""Synthetic source documents. These values are not measurements or production forecasts."""

from functools import cache
from datetime import datetime, timedelta
from hashlib import sha256
import math
from typing import NamedTuple

from pvsyst_auto.domain import DirectDesignSpec, GeometrySpec, NativeComponentSnapshot, NativeField, SiteSpec, canonical_bytes
from pvsyst_auto.intake import Document, Station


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


@cache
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


def design(*, roof=False):
    plane = GeometrySpec("South", 18.1, 10.7 if roof else 540, 10 if roof else 18, pitch_m=10,
                         elevation_m=8 if roof else 0.8, module_rows=6 if roof else 3, table_columns=18)
    return DirectDesignSpec("Mesa", "ci_roof" if roof else "fixed_ground",
                            site=SiteSpec("Mesa", 35, -105, 1500, -420, "US"), geometry=(plane,))


def documents(*, roof=False) -> tuple[Document, ...]:
    circuits = ["string,plane,module,count,inverter,mppt"]
    for device in range(2 if roof else 54):
        for slot in range(3):
            circuits.append(f"S{device:03d}-{slot},South,Mono361,18,INV{device:03d},1")
    site = Station("Mesa", 35, -105, 1500, -420, country="US")
    return (Document("Wiring.csv", "proposal" if roof else "installed", "A", "\n".join(circuits).encode()),
            Document("Panel.PAN", "PAN", "A", PANEL), Document("Grid.OND", "OND", "A", INVERTER),
            Document("Station.json", "station", "A", canonical_bytes(site)),
            Document("Weather.csv", "weather", "A", station()))

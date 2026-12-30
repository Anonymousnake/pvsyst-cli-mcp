"""Synthetic source documents. These values are not measurements or production forecasts."""

from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import math
from typing import NamedTuple

from pvsyst_auto.domain import NativeComponentSnapshot, NativeField, NativeReceipt, canonical_bytes
from pvsyst_auto.intake import Document, Inspection, Station, apply_review, bind_submission, inspect_documents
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


_RATES = (("export", "0.08"), ("import", "0.18"))
_OPTIONS = ("candidate-1", "candidate-2")


def _devices(roof):
    return 2 if roof else 54


def _field(roof, parent):
    tilt = 10 if roof else 20 if parent else 18
    return Field("ci_roof" if roof else "fixed_ground", tilt, 0, 18.1, 10.7 if roof else 540,
                 8 if roof else 0.8, 10, 1, 1.8, 18, 6 if roof else 3, 0.015, 0.01)


def _parent_spec(parent):
    return parent.execution.model.spec if isinstance(parent, NativeReceipt) else parent


def documents(*, roof=False, parent=None, sensitivity=False, authorization=None) -> tuple[Document, ...]:
    """Issue the same Mesa equipment and station for an installation, design or revision."""
    devices = _devices(roof)
    field = _field(roof, parent)
    revision = "B" if parent else "A"
    survey = ["Mesa survey schedule", "South " + canonical_bytes(field).decode(),
              f"Installer inventory: {devices * 54} modules"]
    if roof:
        survey.append("South: owner study permit S-14 only" if sensitivity else "South: roof section A-12")
    if authorization is None:
        authorization = "Owner 25A grants launch, comparison, recommendation, construction and quotation."
        if parent:
            authorization += f" Retain wiring of {_parent_spec(parent).spec_id}. Set South tilt to {field.tilt_deg} deg."
    permit = f"Mesa grid approval: {devices * 20} kW AC at Yard\n{authorization}"
    rates = "\n".join(f"Yard {direction}: {rate} USD/kWh" for direction, rate in _RATES)
    circuits = ["string,plane,module,count,inverter,mppt"]
    for device in range(devices):
        for slot in range(3):
            circuits.append(f"S{device:03d}-{slot},South,Mono361,18,INV{device:03d},1")
    site = Station("Mesa", 35, -105, 1500, -420, country="US")
    return (Document("Survey.txt", "text", revision, "\n".join(survey).encode()),
            Document("Permit.txt", "text", revision, permit.encode()),
            Document("Rates.txt", "commercial", "A", rates.encode()),
            Document("Wiring.csv", "proposal" if roof or parent else "installed", revision, "\n".join(circuits).encode()),
            Document("Panel.PAN", "PAN", "A", PANEL), Document("Grid.OND", "OND", "A", INVERTER),
            Document("Station.json", "station", "A", canonical_bytes(site)),
            Document("Weather.csv", "weather", "A", station()))


def _anchors(*blocks):
    return [dict(block=b.block_id) for b in blocks]


def _instrument(role, issuer, *blocks):
    return dict(id=role, role=role, issuer=issuer, revision=blocks[0].revision,
                state="issued", signed=True, at=_anchors(*blocks))


def _plane(field, value, condition="declared"):
    return dict(kind="datum", subject="South", scope="plane", condition=condition, field=field, value=value)


def _survey_claims(inspection, field, survey, sensitivity):
    roof = field.family == "ci_roof"
    yield dict(id="geometry", instrument="surveyor", at=_anchors(survey[1]),
               body=_plane("geometry", canonical_bytes(field).decode()))
    yield dict(id="inventory", instrument="installer", at=_anchors(survey[2]),
               body=dict(kind="datum", field="total_quantity", subject=inspection.scope, scope="project",
                         condition="declared", value=_devices(roof) * 54, unit="count"))
    if roof and sensitivity:
        yield dict(id="study", instrument="owner", at=_anchors(survey[3]),
                   body=_plane("study_only_authority", "S-14", "study_only"))
        yield dict(id="study-limit", instrument="owner", at=_anchors(survey[3]),
                   body=dict(kind="restrict", subject="South", scope="plane", code="sensitivity_only",
                             prohibited_uses=["recommend", "construct", "quote"]))
    elif roof:
        yield dict(id="section", instrument="surveyor", at=_anchors(survey[3]), body=_plane("roof_section", "A-12"))


def _revision(parent, field, candidate):
    prior = _parent_spec(parent)
    before = next(plane.tilt_deg for plane in prior.planes if plane.plane_id == "South")
    operations = [dict(op="keep", target="wiring")]
    if before != field.tilt_deg:
        operations.append(dict(op="adjust", target="South", field="tilt_deg", before_value=before,
                               after_value=field.tilt_deg, unit="deg"))
    base = ("run", parent.run_id) if isinstance(parent, NativeReceipt) else ("survey", "Survey.txt")
    return dict(option=candidate, base_type=base[0], base_ref=base[1], operations=operations)


def _grant(purpose, uses, candidates, **terms):
    body = dict(kind="grant", purpose=purpose, disposition="grant", uses=list(uses))
    if candidates:
        body["candidates"] = list(candidates)
    body.update((key, value) for key, value in terms.items() if value is not None)
    return body


def _owner_claims(kind, entries, owner):
    """Accept claim bodies with optional id, option and at, or complete wire claims."""
    for index, entry in enumerate(entries, 1):
        claim = dict(id=f"{kind}-{index}", instrument="owner", at=_anchors(*owner))
        if "body" in entry:
            claim.update(entry)
        else:
            body = dict(entry)
            for key in ("id", "instrument", "at", "option", "supersedes"):
                if key in body:
                    claim[key] = body.pop(key)
            claim["body"] = {"kind": kind, **body}
        if claim["body"]["kind"] != kind:
            raise ValueError(f"expected {kind} claim")
        yield claim


def _remaining(inspection, claims, heading):
    covered = {a["block"] for claim in claims for a in claim["at"]}
    machine = {part.block_id for part in inspection.dispositions if part.kind == "machine_decoded"}
    for block in inspection.blocks:
        if block.block_id in covered or block.block_id in machine:
            continue
        if block == heading:
            yield dict(at=_anchors(block), state="background", reason="Survey schedule title")
        else:
            yield dict(at=_anchors(block), state="unresolved", reason="Outside the Mesa schedule")


def bind_payload(inspection, *, roof=False, parent=None, sensitivity=False, purpose=None,
                 granted_uses=("launch", "compare", "recommend", "construct", "quote"), start_limit=None,
                 candidates=(), reference_candidate=None, objective=None, loss_channel=None, zero_loss_basis=None,
                 deltas=(), restrictions=()) -> dict:
    """Bind the Mesa rows using the inspection's block IDs.

    Deltas and restrictions may be wire claims or body dictionaries with an
    optional id, option and at. By default they cite the owner approval.
    """
    survey = [b for b in inspection.blocks if b.source_id == "Survey.txt"]
    grid, *owner = (b for b in inspection.blocks if b.source_id == "Permit.txt")
    rates = [b for b in inspection.blocks if b.source_id == "Rates.txt"]
    instruments = [_instrument("owner", "North Estate", *owner), _instrument("grid", "Mesa Grid", grid),
                   _instrument("commercial", "Yard Retail", *rates), _instrument("surveyor", "Mesa Survey", survey[1]),
                   _instrument("installer", "Mesa Electrical", survey[2])]
    field = _field(roof, parent)
    purpose = purpose or ("revision" if parent else "design" if roof else "as_built")
    if purpose == "revision" and parent and not deltas:
        candidates = candidates or ("revision-1",)
        deltas = (_revision(parent, field, candidates[0]),)
    grant = _grant(purpose, granted_uses, candidates, start_limit=start_limit, reference_candidate=reference_candidate,
                   objective=objective, loss_channel=loss_channel, zero_loss_basis=zero_loss_basis)
    # Intake cites the issuing instrument on deltas. Modeling checks the corresponding grant ID.
    claims = [dict(id="owner", instrument="owner", at=_anchors(*owner), body=grant),
              dict(id="capacity", instrument="grid", at=_anchors(grid),
                   body=dict(kind="grid", field="approved_capacity", meter="Yard", direction="export",
                             value=_devices(roof) * 20, unit="kW")),
              *_survey_claims(inspection, field, survey, sensitivity)]
    for block, (direction, rate) in zip(rates, _RATES, strict=True):
        claims.append(dict(id=direction, instrument="commercial", at=_anchors(block),
                           body=dict(kind="band", account="Yard", direction=direction, currency="USD", rate=rate)))
    claims.extend(_owner_claims("delta", deltas, owner))
    claims.extend(_owner_claims("restrict", restrictions, owner))
    return dict(version="bind.v1", instruments=instruments, claims=claims,
                remaining=list(_remaining(inspection, claims, survey[0])))


def review_payload(inspection, *, uses=("recommend", "construct", "quote"), method="engineer", verdict="agree",
                   proof_ref="signed-review-record") -> dict:
    return dict(version="review.v1", target_sha256=inspection.review_target, uses=list(uses), method=method,
                verdict=verdict, proof_ref=proof_ref)


def bound_inspection(scope, docs, *, reviewed=False, reviewer_id="engineer-1", **bind_kwargs) -> Inspection:
    read = inspect_documents(scope, docs)
    bound = bind_submission(read, bind_payload(read, **bind_kwargs))
    if reviewed:
        return apply_review(bound, review_payload(bound), trusted=True, reviewer_id=reviewer_id)
    return bound


def comparison_documents(scope, parent):
    reference, alternative = _OPTIONS
    field = _field(False, parent)
    authorization = (f"North Estate authorizes launch, comparison, recommendation, construction and quotation "
                     f"for {reference} and {alternative} at {scope}. Use {reference} as the reference. "
                     "Maximize E_Grid with at most two starts.\n"
                     f"Retain the South survey for {reference}. For {alternative} change South wiring loss "
                     f"from 1.5% to 4% and tilt from {field.tilt_deg} to 8 degrees.")
    sources = documents(parent=parent, authorization=authorization)
    return tuple(replace(doc, kind="proposal") if doc.kind == "installed" else doc for doc in sources)


def comparison_bind_payload(inspection, scope, parent) -> dict:
    if scope != inspection.scope:
        raise ValueError("comparison scope differs from inspection")
    reference, alternative = _OPTIONS
    field = _field(False, parent)
    changed = replace(field, wiring_loss=0.04, tilt_deg=8)
    operations = [dict(op="adjust", target="South", field=key, before_value=getattr(field, key),
                       after_value=getattr(changed, key), unit=unit)
                  for key, unit in (("wiring_loss", "fraction"), ("tilt_deg", "deg"))]
    deltas = (dict(id="retain", option=reference, base_type="survey", base_ref="Survey.txt",
                   operations=[dict(op="keep", target="South")]),
              dict(id="adjust", option=alternative, base_type="option", base_ref=reference, operations=operations))
    payload = bind_payload(inspection, parent=parent, purpose="design", candidates=_OPTIONS,
                           reference_candidate=reference, objective="E_Grid", start_limit=2, deltas=deltas)
    # The second geometry cites both the common survey and the signed adjustments.
    by_id = {claim["id"]: claim for claim in payload["claims"]}
    citations = [*by_id["geometry"]["at"], *by_id["adjust"]["at"]]
    payload["claims"].append(dict(id="alternate-geometry", instrument="surveyor", option=alternative,
                                  at=citations, body=_plane("geometry", canonical_bytes(changed).decode())))
    return payload


def components(service, inspection):
    return tuple(service.prepare_component(inspection.document(kind)) for kind in ("PAN", "OND"))

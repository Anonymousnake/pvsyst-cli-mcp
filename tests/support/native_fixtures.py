"""Synthetic text bindings and readback samples, not simulator-ready files."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from tests.support.weather_fixtures import weather_csv
from tests.support.workspace import Workspace


def write_native_inputs(
    workspace: Workspace, *, wind: bool = False, fault: str | None = None
) -> Path:
    """Create a new self-contained input set, returning the synthetic project path."""
    if fault not in (None, "missing_sfi", "missing_component", "duplicate_wind"):
        raise ValueError(f"Unknown input fault: {fault}")
    if fault == "duplicate_wind" and not wind:
        raise ValueError("Duplicate wind requires mapped wind")
    (workspace.root / "native").mkdir()
    project = workspace.write_text(
        "native/Demo.PRJ", "[Synthetic]\nVariant=Demo.VC0\nSite=Demo.SIT\nWeather=Demo.MET\n"
    )
    workspace.write_text("native/Demo.SIT", "Latitude=35\nLongitude=0\nUTCOffset=0\n")
    workspace.write_text("native/Demo.MET", weather_csv(wind=wind))
    workspace.write_text(
        "native/Demo.VC0", "Module=Demo.PAN\nInverter=Demo.OND\nOutputs=Demo.SFI\n"
    )
    if fault != "missing_component":
        workspace.write_text("native/Demo.PAN", "Name=Synthetic module\nPower_W=400\n")
    workspace.write_text("native/Demo.OND", "Name=Synthetic inverter\nPower_kW=3\n")
    if fault != "missing_sfi":
        channels = ["viE_Grid", "viIL_Imax", "viIL_Pmax"]
        if wind:
            channels.append("viWindVel")
        if fault == "duplicate_wind":
            channels.append("viWindVel")
        workspace.write_text("native/Demo.SFI", "\n".join(channels) + "\n")
    return project


def results_csv(*, wind: bool = False, fault: str | None = None) -> str:
    """One day of observations: positive daytime energy and observed zero clipping."""
    if fault not in (None, "missing_channel", "negative_loss", "wind_unit"):
        raise ValueError(f"Unknown readback fault: {fault}")
    if fault == "wind_unit" and not wind:
        raise ValueError("A wind unit fault requires mapped wind")
    names = ["timestamp", "E_Grid", "IL_Pmax"]
    units = ["ISO8601", "kWh", "kWh"]
    if fault != "missing_channel":
        names.append("IL_Imax")
        units.append("kWh")
    if wind:
        names.append("WindVel")
        units.append("km/h" if fault == "wind_unit" else "m/s")
    lines = [";".join(names), ";".join(units)]
    for hour in range(24):
        energy = "1.5" if 7 <= hour <= 17 else "0"
        loss = "-1" if fault == "negative_loss" and hour == 12 else "0"
        row = [f"2025-01-01T{hour:02}:00:00", energy, loss]
        if fault != "missing_channel":
            row.append("0")
        if wind:
            row.append("2.5")
        lines.append(";".join(row))
    return "\n".join(lines) + "\n"


def detailed_field(met, wiring):
    """Resolved native coordinates with two chords on one plane and a paired roof."""
    from pvsyst_auto import domain
    from pvsyst_auto.modeling import Field
    from tests.support.plant import inverter_sample, panel_sample

    base = panel_sample("Base").data.replace(b"Flags=$00\n", b"Flags=$00800000\n  BifacialityFactor=0.8\n", 1)
    components = (("PAN", "Wide", panel_sample("Wide", "1.1", "2.0").data.replace(b"PNom=361", b"PNom=400")),
                  ("OND", "Twin", inverter_sample("Twin", roof=True).data),
                  ("PAN", "Base", base),
                  ("OND", "Solo", inverter_sample("Solo").data.replace(b"PNomConv=20", b"PNomConv=15")))
    mounts = (domain.PlaneMount("Roof", "landscape", .03, .04, "raised", parapet_height_m=1),
              domain.PlaneMount("Yard", "portrait", .02, .03, "tracking",
                                tracking=domain.TrackingSpec(8, -55, 60, False, 3, .2),
                                partition=domain.PartitionSpec(3, 2, .7)),
              domain.PlaneMount("Ridge", "portrait", 0, 0, "dome", dome=domain.DomeSpec(.1, wiring)))
    arrays = (domain.ArrayBinding("east", 1, "Yard", "Base", "Solo", ("a",), ("K1",), (1,)),
              domain.ArrayBinding("west", 2, "Yard", "Wide", "Solo", ("b",), ("K2",), (2,)),
              domain.ArrayBinding("pair", 3, "Ridge", "Base", "Twin", ("c", "d"), ("K3",), (3, 4)),
              domain.ArrayBinding("top", 4, "Roof", "Wide", "Solo", ("e",), ("K4",), (5,)))
    tables = (domain.TablePlacement("east", 1, (-2, 4, 3), 2, 6, 6.1, 3.83),
              domain.TablePlacement("west", 2, (-8, 4, 3), 2, 6, 6.7, 4.23),
              *(domain.TablePlacement("pair", i, (12, 3, 6), 1, 12, 12, 1.8) for i in (3, 4)),
              domain.TablePlacement("top", 5, (30, 0, 6), 3, 4, 8.09, 3.38))
    wall = domain.Mesh("Roof:parapet:1", ((30, 0, 6), (38, 0, 6), (38, 0, 7), (30, 0, 7)),
                       ((0, 1, 2), (2, 3, 0)))
    tree = domain.Tree("oak", (3, -4, 0), 7, 5, 4, 2, 3, .5, 14)
    horizon = domain.HorizonProfile("Hill", ((-180, 2), (-90, 5), (0, 8), (180, 2)))
    rear = domain.ResolvedBifacial(1, "Trackers2D", "RegularSheds", .8, .3, .05, .1, 3)
    plant = domain.ResolvedPlant(mounts, (wall, tree), horizon, arrays, tables, (rear,), domain.ResolvedEffects())
    strings = tuple(domain.StringAssignment(key, a.plane_id, a.module_model, 12, a.inverter_ids[0], port)
                    for a in arrays for port, key in enumerate(a.string_ids, 1))
    devices = tuple(domain.Inverter(a.inverter_ids[0], a.inverter_model, 3 if a.id == "pair" else 1) for a in arrays)
    intent = domain.DetailedIntent("Harbor Mill", "site", sha256(met).hexdigest(), 60, "count", False, plant=plant)
    facts = []

    def cite(key, field, value, scope, subject):
        facts.append(domain.CandidateFact(key, key, "survey", "1", field, str(value), value,
                                          domain.FIELD_SPECS[field].unit, field, "declared", subject, scope))
        return key

    cite("site", "site", intent.site, "project", "port")
    cite("count", "total_quantity", 60, "project", "port")
    fields, planes, equipment = [], [], []
    for name, tilt, azimuth, quantity in (("Yard", 0, 8, 24), ("Ridge", 10, 90, 24), ("Roof", 15, 0, 12)):
        field = Field("ci_roof", tilt, azimuth, 30, 15, 0, 6, 1, 1.8, 6, 2, .012, .008)
        fields.append(field)
        fact = cite(name, "geometry", domain.canonical_bytes(field).decode(), "plane", name)
        planes.append(domain.Plane(name, tilt, azimuth, quantity, fact))
    for role, name, data in components:
        kind = "module" if role == "PAN" else "inverter"
        equipment.append(domain.Equipment(kind, name, sha256(data).hexdigest(), cite(name, "equipment", name, kind, name)))
    clear = domain.HoldSet(())
    source = domain.Source("survey", "1", "3" * 64, "4" * 64)
    ledger = domain.EvidenceLedger((source,), tuple(facts), "design", "port", tuple(f.fact_id for f in facts), clear)
    spec = domain.ProjectSpec(ledger, "ci_roof", intent, tuple(planes), tuple(equipment),
                              domain.ProposedWiring(domain.Topology("port", strings)), None, clear)
    losses = domain.Loss("dc_wiring", .012), domain.Loss("mismatch", .008)
    model = domain.ModelPlan(spec, devices, losses, ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc"),
                             (domain.Finding("pass", "port", ("count",), "Survey"),), clear)
    return model, tuple(fields), components

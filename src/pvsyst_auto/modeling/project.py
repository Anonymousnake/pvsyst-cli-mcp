"""Solve a documented single-orientation fixed field with identical strings."""

from dataclasses import dataclass, replace
import json
import math
from typing import Literal

from .. import domain
from ..domain.values import Value, require
from .electrical import validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .reconcile import ReconciliationIntent, reconcile
from .roof import RoofOptions, plan_roof_layout, roof_holds
from .wiring import propose_wiring


@dataclass(frozen=True, slots=True)
class Field(Value):
    family: Literal["fixed_ground", "ci_roof"]
    tilt_deg: float
    azimuth_deg: float
    width_m: float
    depth_m: float
    elevation_m: float
    pitch_m: float
    module_width_m: float
    module_length_m: float
    columns: int
    rows: int
    wiring_loss: float
    mismatch: float

    def _check(self):
        require(self.columns > 0 and self.rows > 0 and self.azimuth_deg == 0, "require south-facing table dimensions")
        require(min(self.width_m, self.depth_m, self.module_width_m, self.module_length_m) > 0, "invalid field extent")


def fact(batch, name, *, scope=None, optional=False):
    matches = [item for item in batch.facts if item.field == name and (not scope or item.scope == scope)]
    if not matches and optional:
        return None
    require(len(matches) == 1, "missing or ambiguous source field: " + name)
    return matches[0]


def field_geometry(batch):
    raw = fact(batch, "geometry").normalized
    field = domain.decode_value(Field, json.loads(raw))
    require(domain.canonical_bytes(field).decode() == raw, "ambiguous survey geometry")
    return field


def _equipment(batch, components):
    entries = []
    for kind, snapshot in zip(("module", "inverter"), components, strict=True):
        citation = fact(batch, "equipment", scope=kind)
        require(snapshot.model == citation.normalized, "equipment document does not match native identity")
        entries.append(domain.Equipment(kind, snapshot.model, snapshot.sha256, citation.fact_id))
    return tuple(entries)


def _circuit(batch, purpose, topology, parent, authorization, planes):
    if purpose == "as_built":
        wiring = domain.InstalledWiring(topology, (fact(batch, "installed_wiring").fact_id,))
        return wiring, None, ()
    original = parent.execution.model.spec if parent else None
    wiring = propose_wiring(topology, authorization_ids=(authorization.fact_id,),
                            parent=original.wiring if original else None)
    if not original:
        return wiring, None, ()
    require(original.wiring.topology.strings == topology.strings, "tilt revision must preserve string assignments")
    previous, = original.planes
    plane, = planes
    require(plane.plane_id == previous.plane_id and plane.tilt_deg != previous.tilt_deg, "expected changed tilt")
    require(authorization.normalized == f"Tilt {plane.tilt_deg:g} deg retain circuits {original.spec_id}",
            "missing exact tilt and circuit authority")
    lineage = domain.ParentLineage(original.spec_id, original.wiring.topology.topology_id)
    changes = (domain.AuthorizedChange("wiring", authorization.fact_id, topology.topology_id),
               domain.AuthorizedChange("geometry", authorization.fact_id, domain.fingerprint("geometry", planes)))
    return wiring, lineage, changes


def solve(batch, *, scope, purpose, components, topology, weather_digest, mapped_wind, budget,
          parent=None, loss_channel=None, basis=None):
    require(not batch.diagnostics, "resolve extraction diagnostics before planning")
    require((purpose == "revision") == bool(parent), "provide a baseline only for a revision")
    field = field_geometry(batch)
    site, total = fact(batch, "site"), fact(batch, "total_quantity")
    physical = domain.PhysicalIntent(site.normalized, site.fact_id, weather_digest, total.normalized,
                                     total.fact_id, mapped_wind)
    geometry = fact(batch, "geometry")
    section = fact(batch, "roof_section", optional=True)
    study = fact(batch, "study_only_authority", optional=True)
    require(not (study and section), "conflicting roof authority")
    authority = study or section
    plane = domain.Plane(geometry.applicability, field.tilt_deg, field.azimuth_deg, total.normalized,
                         geometry.fact_id, authority.fact_id if authority else None)
    owner = fact(batch, "authorization")
    wiring, lineage, changes = _circuit(batch, purpose, topology, parent, owner, (plane,))
    citations = tuple(item.fact_id for item in (owner, study, fact(batch, "zero_loss_comparison_basis", optional=True))
                      if item is not None)
    required = ("native_readback", loss_channel) if loss_channel else ("native_readback",)
    intent = ReconciliationIntent(purpose, scope, field.family,
                                  tuple((source.source_id, source.revision) for source in batch.sources),
                                  budget, ("field",), physical, (plane,), _equipment(batch, components), wiring,
                                  lineage, citations, changes=changes, required_evidence=required,
                                  zero_loss_comparison_basis=basis)
    ledger, spec, policy = reconcile(batch, intent, ())
    require(spec is not None, "; ".join(hold.remedy for hold in ledger.holds.holds))
    if field.family == "ci_roof":
        restrictions = roof_holds(ledger, spec.planes)
        spec = replace(spec, holds=restrictions)
        policy = replace(policy, holds=restrictions)
    require(not policy.holds.prohibits("launch"), "roof_authority_missing: document the exact selected section")
    return policy, _model(spec, components, field), field, owner.fact_id


def _model(spec, components, field):
    _, inverter = components
    ids = sorted({item.inverter_id for item in spec.wiring.topology.strings})
    power, = [float(item.raw) for item in inverter.fields if item.key == "PMaxOUT"]
    require(0 < power * len(ids) <= fact(spec.ledger, "approved_capacity").normalized,
            "grid_authority: inverter capacity exceeds permit")
    devices = tuple(domain.Inverter(name, inverter.model, inverter.mppt_count) for name in ids)
    findings = validate_electrical(spec, devices, components=components)
    failures = [item.detail for item in findings if item.status == "hard_infeasible"]
    require(not failures, "hard_infeasible: " + "; ".join(failures))
    variables = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if spec.intent.mapped_wind:
        variables += ("WindVel",)
    losses = (domain.Loss("dc_wiring", field.wiring_loss), domain.Loss("mismatch", field.mismatch))
    return domain.ModelPlan(spec, devices, losses, variables, findings, spec.holds)


def approval(model, policy, owner, execution, parent):
    require(model == execution.model, "model changed after compilation")
    if parent:
        prior = parent.execution.model
        require(prior.spec.family == model.spec.family == "fixed_ground", "only fixed tilt revision supported")
        before, after = field_geometry(prior.spec.ledger), field_geometry(model.spec.ledger)
        require(replace(before, tilt_deg=after.tilt_deg) == after, "unapproved survey change")
        original = dict(prior.physical_inputs())
        revised = dict(model.physical_inputs())
        require(all(original[key] == revised[key] for key in ("equipment", "weather")),
                "unapproved component or weather change")
    physical = domain.fingerprint("physical-request", model.model_id, execution.execution_id,
                                  policy.ledger.purpose, policy.scope, owner)
    return domain.StudyPlan(physical, policy, (domain.CandidatePlan("field", execution),), owner, parent)


def placement(model, field):
    plane, = model.spec.planes
    boundary = ((0., 0.), (field.width_m, 0.), (field.width_m, field.depth_m), (0., field.depth_m))
    if field.family == "ci_roof":
        options = RoofOptions(field.module_width_m, field.module_length_m, 0, 0, 0, 0, field.elevation_m, "flush")
        panels = plan_roof_layout(boundary, (), plane=plane, options=options)
        require(len(panels) == field.columns * field.rows == model.spec.intent.module_count, "roof capacity mismatch")
        starts = [panel[0] for panel in panels]
        origin = min(starts, key=lambda point: (point[1], point[0]))
        require(len({round(point[0], 6) for point in starts}) == field.columns, "roof columns mismatch")
        return (origin,)
    options = GroundOptions(plane.tilt_deg, plane.azimuth_deg, field.pitch_m, field.module_width_m,
                            field.module_length_m, field.rows, field.elevation_m, max_table_columns=field.columns)
    tables = plan_ground_layout(boundary, (), options=options)
    require(len(tables) * field.columns * field.rows == model.spec.intent.module_count, "ground capacity mismatch")
    require(all(math.isclose(max(point[0] for point in table) - min(point[0] for point in table),
                             field.columns * field.module_width_m) for table in tables), "partial ground table")
    return tuple((min(point[0] for point in table), -max(point[1] for point in table), field.elevation_m)
                 for table in tables)

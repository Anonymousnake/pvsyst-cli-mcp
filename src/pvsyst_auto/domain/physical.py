"""Physical intent, authorization boundaries and solved plans, without a solver."""

from dataclasses import dataclass, field
import json
from typing import Literal

from .evidence import ISOLATED, EvidenceLedger
from .values import Digest, HoldSet, Use, Value, Version, distinct, fingerprint, finite_number, require


Variable = Literal["E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "WindVel", "GlobInc", "T_Amb"]
ChangeField = Literal["equipment", "geometry", "wiring", "weather", "losses", "capacity", "export_limit"]
Requirement = Literal["native_readback", "IL_Imax", "IL_Pmax", "settlement", "incremental_npv"]


@dataclass(frozen=True, slots=True)
class StringAssignment(Value):
    string_id: str
    plane_id: str
    module_model: str
    module_count: int
    inverter_id: str
    mppt: int

    def _check(self):
        require(self.module_count > 0 and self.mppt > 0, "invalid string assignment")


@dataclass(frozen=True, slots=True)
class Topology(Value):
    name: str
    strings: tuple[StringAssignment, ...]

    def _check(self):
        distinct((item.string_id for item in self.strings), "string IDs")

    @property
    def topology_id(self) -> str:
        return fingerprint("topology", self)


@dataclass(frozen=True, slots=True)
class InstalledWiring(Value):
    topology: Topology
    supporting_fact_ids: tuple[str, ...]

    def _check(self):
        distinct(self.supporting_fact_ids, "installed wiring evidence")


@dataclass(frozen=True, slots=True)
class ProposedWiring(Value):
    topology: Topology
    authorization_ids: tuple[str, ...]
    parent_topology_id: Digest | None

    def _check(self):
        distinct(self.authorization_ids, "proposal authority")
        require(self.parent_topology_id != self.topology.topology_id, "proposal must be a child")


@dataclass(frozen=True, slots=True)
class ParentLineage(Value):
    spec_id: Digest
    topology_id: Digest


@dataclass(frozen=True, slots=True)
class Plane(Value):
    plane_id: str
    tilt_deg: float
    azimuth_deg: float
    module_capacity: int
    geometry_fact_id: str
    roof_authority_id: str | None = None

    def _check(self):
        require(0 <= self.tilt_deg <= 90 and -180 <= self.azimuth_deg <= 180, "invalid orientation")
        require(self.module_capacity > 0, "invalid plane capacity")


@dataclass(frozen=True, slots=True)
class Equipment(Value):
    kind: Literal["module", "inverter"]
    model: str
    sha256: Digest
    fact_id: str


@dataclass(frozen=True, slots=True)
class PhysicalIntent(Value):
    site: str
    site_fact_id: str
    weather_sha256: Digest
    module_count: int
    quantity_fact_id: str
    mapped_wind: bool
    export_limit_kw: float | None = None
    export_fact_id: str | None = None

    def _check(self):
        require(self.module_count > 0, "invalid module quantity")
        require((self.export_limit_kw is None) == (self.export_fact_id is None), "uncited export limit")
        if self.export_limit_kw is not None:
            require(self.export_limit_kw >= 0, "negative export limit")


@dataclass(frozen=True, slots=True)
class ProjectSpec(Value):
    ledger: EvidenceLedger
    family: Literal["fixed_ground", "ci_roof"]
    intent: PhysicalIntent
    planes: tuple[Plane, ...]
    equipment: tuple[Equipment, ...]
    wiring: InstalledWiring | ProposedWiring
    parent: ParentLineage | None
    holds: HoldSet
    schema_version: Literal[1] = field(default=1, kw_only=True)

    @property
    def purpose(self):
        return self.ledger.purpose

    @property
    def spec_id(self) -> str:
        return fingerprint("project-spec", self)

    def _check(self):
        self.holds.includes(self.ledger.holds)
        distinct((plane.plane_id for plane in self.planes), "planes")
        distinct(((item.kind, item.model) for item in self.equipment), "equipment")
        require({item.kind for item in self.equipment} == {"module", "inverter"}, "missing equipment")
        for component in self.equipment:
            citation = self.ledger.cite(component.fact_id, "equipment")
            require(citation.scope == component.kind and citation.normalized == component.model,
                    "equipment identity mismatch")
        self._check_intent()
        for plane in self.planes:
            self._check_plane(plane)
        self._check_wiring()

    def _check_intent(self):
        intent = self.intent
        bindings = [(intent.site_fact_id, "site", intent.site),
                    (intent.quantity_fact_id, "total_quantity", intent.module_count)]
        if intent.export_fact_id:
            bindings.append((intent.export_fact_id, "export_limit", intent.export_limit_kw))
        for citation, key, expected in bindings:
            fact = self.ledger.cite(citation, key)
            require(fact.normalized == expected and fact.applicability == self.ledger.scope,
                    "physical intent mismatch")

    def _check_plane(self, plane):
        geometry = self.ledger.cite(plane.geometry_fact_id, "geometry")
        require(geometry.applicability == plane.plane_id, "geometry applies to another plane")
        if self.family == "fixed_ground":
            require(plane.roof_authority_id is None, "unexpected roof authority")
            return
        if not plane.roof_authority_id:
            require(any(hold.code == "roof_authority_missing" and hold.subject == plane.plane_id
                        and hold.scope == "plane" for hold in self.holds.holds),
                    "roof_authority_missing: document the section or cite explicit study-only authority")
            return
        fact = self.ledger.cite(plane.roof_authority_id, "roof_section", "study_only_authority")
        require(fact.applicability == plane.plane_id, "roof authority does not cover plane")
        if fact.field == "study_only_authority":
            require(fact.fact_id in self.ledger.authority_ids, "unauthorized study plane")
            require(any(hold.code == "sensitivity_only" and hold.subject == plane.plane_id
                        and hold.scope == "plane" and fact.fact_id in hold.evidence_ids
                        for hold in self.holds.holds), "study-only plane requires sensitivity holds")

    def _check_installed(self):
        topology = self.wiring.topology
        assignments = {item.string_id: (item.inverter_id, str(item.mppt)) for item in topology.strings}
        resolved = set(self.ledger.resolved_ids)
        claims = {fact.fact_id: fact for fact in self.ledger.facts if fact.fact_id in resolved
                  and fact.field == "installed_wiring" and fact.applicability == self.ledger.scope}
        citations = set(self.wiring.supporting_fact_ids)
        require(citations <= claims.keys(), "unrelated installed wiring")
        require(any(claims[key].condition == "installed" and not claims[key].endpoint for key in citations),
                "require installed topology evidence")
        sockets = {}
        runs = {}
        for fact in claims.values():
            require(fact.condition not in ISOLATED, "isolated wiring cannot be energized")
            endpoint = fact.endpoint
            if not endpoint:
                require(fact.normalized == topology.topology_id, "installed topology changed")
                continue
            run, socket = endpoint[0], endpoint[1:]
            require(assignments.get(run) == socket[:2], "installed endpoint changed")
            require(runs.setdefault(run, socket) == socket, "conflicting installed endpoints")
            require(sockets.setdefault(socket, run) == run, "double-booked installed socket")

    def _check_wiring(self):
        if self.purpose == "as_built":
            require(type(self.wiring) is InstalledWiring and self.parent is None, "require installed wiring")
            self._check_installed()
            return
        require(type(self.wiring) is ProposedWiring, "require authorized proposal")
        for citation in self.wiring.authorization_ids:
            require(citation in self.ledger.authority_ids, "unknown proposal authority")
            fact = self.ledger.cite(citation, "authorization")
            require(fact.applicability == self.ledger.scope, "unrelated proposal authority")
        if self.purpose == "revision":
            require(self.parent and self.parent.topology_id == self.wiring.parent_topology_id,
                    "revision needs matching parent topology")
        else:
            require(self.parent is None and self.wiring.parent_topology_id is None, "unexpected parent")


@dataclass(frozen=True, slots=True)
class AuthorizedChange(Value):
    """For wiring, change_sha256 identifies one exact authorized child topology."""

    key: ChangeField
    authorization_id: str
    change_sha256: Digest


@dataclass(frozen=True, slots=True)
class ZeroLossBasis(Value):
    authority_id: str
    rationale: str


@dataclass(frozen=True, slots=True)
class ConstraintPolicy(Value):
    wire_defaults = frozenset(("granted_uses", "reviewed_uses", "accountable_uses", "disclosure_sha256"))

    ledger: EvidenceLedger
    locked_fields: tuple[ChangeField, ...]
    changes: tuple[AuthorizedChange, ...]
    required_evidence: tuple[Requirement, ...]
    budget: int
    allowed_candidates: tuple[str, ...]
    zero_loss_comparison_basis: ZeroLossBasis | None
    holds: HoldSet
    granted_uses: tuple[Use, ...] = ()
    reviewed_uses: tuple[Use, ...] = ()
    accountable_uses: tuple[Use, ...] = ()
    disclosure_sha256: Digest | None = None
    schema_version: Literal[1] = field(default=1, kw_only=True)

    @property
    def scope(self):
        return self.ledger.scope

    def _check(self):
        self.holds.includes(self.ledger.holds)
        self._check_permissions()
        distinct(self.locked_fields, "locked fields", required=False)
        distinct(((change.key, change.change_sha256 if change.key == "wiring" else None)
                  for change in self.changes), "changes", required=False)
        distinct(self.required_evidence, "required evidence")
        distinct(self.allowed_candidates, "allowed candidates")
        require("native_readback" in self.required_evidence, "mandatory_readback")
        if "incremental_npv" in self.required_evidence:
            require("settlement" in self.required_evidence, "incremental NPV requires settlement")
        require(self.budget >= 0, "negative budget")
        for change in self.changes:
            require(change.key not in self.locked_fields and self.ledger.purpose != "as_built", "locked change")
            require(change.authorization_id in self.ledger.authority_ids, "uncited change")
            fact = self.ledger.cite(change.authorization_id, "authorization")
            require(fact.applicability == self.scope, "wrong change scope")
        if self.zero_loss_comparison_basis:
            citation = self.zero_loss_comparison_basis.authority_id
            require(citation in self.ledger.authority_ids, "uncited zero-loss basis")
            fact = self.ledger.cite(citation, "zero_loss_comparison_basis")
            require(fact.applicability == self.scope and all(link.fact_id != citation
                    for link in self.ledger.derivations), "independent zero-loss authority required")

    def _check_permissions(self):
        distinct(self.granted_uses, "granted uses", required=False)
        distinct(self.reviewed_uses, "reviewed uses", required=False)
        distinct(self.accountable_uses, "accountable uses", required=False)
        granted = set(self.granted_uses)
        require(set(self.accountable_uses) <= granted, "accountability outside grant")
        require(set(self.reviewed_uses) <= granted, "review outside grant")
        require(set(self.reviewed_uses) <= self.ledger.trusted_uses, "untrusted review")
        if self.ledger.grants:
            issued = {item.instrument_id for item in self.ledger.instruments
                      if item.signed and item.state == "issued" and item.project_id == self.scope}
            authorized = set()
            for claim in self.ledger.active_grants:
                if (claim.disposition == "grant" and claim.instrument_id in issued
                        and claim.project_id == self.scope and claim.purpose == self.ledger.purpose
                        and (not claim.candidates or set(claim.candidates) == set(self.allowed_candidates))
                        and (claim.start_limit is None or self.budget <= claim.start_limit)):
                    authorized.update(claim.granted_uses)
            require(granted <= authorized, "missing applicable positive grant")


@dataclass(frozen=True, slots=True)
class Inverter(Value):
    inverter_id: str
    model: str
    mppt_count: int

    def _check(self):
        require(self.mppt_count > 0, "invalid MPPT count")


@dataclass(frozen=True, slots=True)
class Loss(Value):
    kind: Literal["dc_wiring", "ac_wiring", "transformer", "soiling", "availability", "mismatch"]
    fraction: float

    def _check(self):
        require(0 <= self.fraction <= 1, "invalid loss fraction")


@dataclass(frozen=True, slots=True)
class Finding(Value):
    status: Literal["pass", "review", "hard_infeasible"]
    subject: str
    evidence_ids: tuple[str, ...]
    detail: str

    def _check(self):
        distinct(self.evidence_ids, "finding evidence")


@dataclass(frozen=True, slots=True)
class ModelPlan(Value):
    spec: ProjectSpec
    inverters: tuple[Inverter, ...]
    losses: tuple[Loss, ...]
    required_observations: tuple[Variable, ...]
    findings: tuple[Finding, ...]
    holds: HoldSet
    solver_version: Version = "1.0.0"
    schema_version: Literal[1] = field(default=1, kw_only=True)

    def _check(self):
        self.holds.includes(self.spec.holds)
        distinct((item.inverter_id for item in self.inverters), "physical inverters")
        distinct((loss.kind for loss in self.losses), "losses")
        distinct(self.required_observations, "required observations")
        require(self.spec.intent.mapped_wind == ("WindVel" in self.required_observations),
                "WindVel mapping mismatch")
        require(any(item.status != "review" for item in self.findings), "missing feasibility evidence")
        for finding in self.findings:
            if finding.status == "hard_infeasible":
                require(any(hold.code == "hard_infeasible" and hold.subject == finding.subject
                            and set(finding.evidence_ids) <= set(hold.evidence_ids) for hold in self.holds.holds),
                        "missing infeasibility hold")
        self._check_inventory()

    def _check_inventory(self):
        models = {(item.kind, item.model) for item in self.spec.equipment}
        physical = {item.inverter_id: item for item in self.inverters}
        counts = {plane.plane_id: 0 for plane in self.spec.planes}
        strings = self.spec.wiring.topology.strings
        require({item.inverter_id for item in strings} == physical.keys(), "inverter inventory mismatch")
        for item in strings:
            inverter = physical[item.inverter_id]
            require(("inverter", inverter.model) in models and ("module", item.module_model) in models,
                    "unknown component")
            require(item.mppt <= inverter.mppt_count, "unknown MPPT")
            require(item.plane_id in counts, "unknown plane")
            counts[item.plane_id] += item.module_count
        require(sum(counts.values()) == self.spec.intent.module_count, "module inventory mismatch")
        require(all(0 < counts[plane.plane_id] <= plane.module_capacity for plane in self.spec.planes),
                "plane inventory mismatch")

    @property
    def feasible(self) -> bool:
        return not any(item.status == "hard_infeasible" for item in self.findings)

    def _plane_inputs(self, plane):
        orientation = (plane.plane_id, plane.tilt_deg, plane.azimuth_deg, plane.module_capacity)
        survey = self.spec.ledger.cite(plane.geometry_fact_id, "geometry").normalized
        if not survey.startswith("{"):
            return orientation
        layout = json.loads(survey)
        require(layout.get("type") == "Field", "unknown survey layout")
        dimensions = ("width_m", "depth_m", "elevation_m", "pitch_m", "module_width_m", "module_length_m",
                      "columns", "rows")
        return orientation + tuple((key, finite_number(layout.get(key))) for key in dimensions)

    def physical_inputs(self) -> tuple:
        intent = self.spec.intent
        geometry = tuple(self._plane_inputs(plane) for plane in self.spec.planes)
        equipment = tuple((item.kind, item.model, item.sha256) for item in self.spec.equipment)
        return (("geometry", (self.spec.family, geometry)), ("equipment", (equipment, self.inverters)),
                ("capacity", intent.module_count), ("export_limit", intent.export_limit_kw),
                ("weather", (intent.weather_sha256, intent.mapped_wind)), ("wiring", self.spec.wiring.topology),
                ("losses", self.losses))

    @property
    def model_id(self) -> str:
        return fingerprint("physical-model", self.schema_version, self.solver_version,
                           self.spec.intent.site, self.physical_inputs())

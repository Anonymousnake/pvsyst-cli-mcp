"""Direct engineering inputs, physical intent and solved plans."""

from collections import Counter
from dataclasses import dataclass, field
import json
from typing import Literal

from .evidence import ISOLATED, EvidenceLedger
from .values import (
    Digest, HoldSet, Purpose, Value, Version, decode_value, distinct, fingerprint, finite_number,
    logical_name_key, require,
)


Variable = Literal["E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "WindVel", "GlobInc", "T_Amb"]
Family = Literal["fixed_ground", "ci_roof"]
Objective = Literal["E_Grid", "year1_revenue", "npv", "incremental_npv"]
ProvenanceKind = Literal["document_fact", "user_assumption", "system_default"]
Point = tuple[float, float]
Polygon = tuple[Point, ...]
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
class InputProvenance(Value):
    parameter: str
    value: str
    kind: ProvenanceKind
    source: str
    note: str | None = None


@dataclass(frozen=True, slots=True)
class SiteSpec(Value):
    name: str
    latitude: float
    longitude: float
    elevation_m: float
    utc_offset_minutes: int
    country: str | None = None
    calendar: Literal["standard", "gregorian", "no_leap"] = "standard"
    cadence_seconds: int = 3600

    def _check(self):
        require(-90 <= self.latitude <= 90 and -180 <= self.longitude <= 180, "invalid coordinates")
        require(-500 <= self.elevation_m <= 9000, "invalid elevation")
        require(-720 <= self.utc_offset_minutes <= 840, "invalid UTC offset")
        require(self.cadence_seconds in (300, 600, 900, 1800, 3600), "invalid cadence")
        if self.country is not None:
            require(len(self.country) == 2 and self.country.isascii() and self.country.isalpha()
                    and self.country.isupper(), "invalid country code")


@dataclass(frozen=True, slots=True)
class GeometrySpec(Value):
    plane_id: str = "plane-1"
    width_m: float | None = None
    depth_m: float | None = None
    tilt_deg: float = 0.0
    azimuth_deg: float = 0.0
    pitch_m: float | None = None
    elevation_m: float | None = None
    module_rows: int | None = None
    table_columns: int | None = None
    setback_m: float = 0.0
    clearance_m: float = 0.0
    origin_m: Point | None = None
    boundary: Polygon = ()
    exclusions: tuple[Polygon, ...] = ()
    source_file: str | None = None
    layer: str | None = None

    def _check(self):
        require(0 <= self.tilt_deg <= 90 and -180 <= self.azimuth_deg <= 180, "invalid orientation")
        for size in (self.width_m, self.depth_m, self.table_columns, self.module_rows):
            require(size is None or size > 0, "invalid geometry size")
        for length in (self.pitch_m, self.elevation_m, self.setback_m, self.clearance_m):
            require(length is None or length >= 0, "negative geometry distance")
        if self.source_file is not None:
            require("/" not in self.source_file, "expected a drawing filename")
            logical_name_key(self.source_file)
        for ring in ((self.boundary,) if self.boundary else ()) + self.exclusions:
            require(len(set(ring)) >= 3, "invalid polygon")


@dataclass(frozen=True, slots=True)
class WiringSpec(Value):
    modules_per_string: int | None = None
    strings_per_mppt: int | None = None
    string_count: int | None = None
    inverter_count: int | None = None
    target_kwp: float | None = None
    topology: Topology | None = None

    def _check(self):
        for quantity in (self.modules_per_string, self.strings_per_mppt, self.string_count,
                         self.inverter_count, self.target_kwp):
            require(quantity is None or quantity > 0, "nonpositive wiring quantity")
        if self.topology is not None:
            strings = self.topology.strings
            if self.string_count is not None:
                require(len(strings) == self.string_count, "string count mismatch")
            if self.inverter_count is not None:
                require(len({s.inverter_id for s in strings}) == self.inverter_count, "inverter count mismatch")
            if self.strings_per_mppt is not None:
                counts = Counter((s.inverter_id, s.mppt) for s in strings)
                require(max(counts.values()) <= self.strings_per_mppt, "strings per MPPT exceeded")
            if self.modules_per_string is not None:
                require(all(s.module_count == self.modules_per_string for s in strings), "string length mismatch")

    @property
    def module_count(self) -> int | None:
        if self.topology is not None:
            return sum(s.module_count for s in self.topology.strings)
        if self.modules_per_string is not None and self.string_count is not None:
            return self.modules_per_string * self.string_count
        return None


@dataclass(frozen=True, slots=True)
class TariffPeriodSpec(Value):
    months: tuple[int, ...] = ()
    start_hour: int = 0
    end_hour: int = 24
    day_type: Literal["all", "weekday", "weekend"] = "all"
    import_rate: float | None = None
    export_rate: float | None = None

    def _check(self):
        distinct(self.months, "tariff months", required=False)
        require(all(1 <= month <= 12 for month in self.months), "invalid month")
        require(0 <= self.start_hour < self.end_hour <= 24, "invalid tariff period")
        for rate in (self.import_rate, self.export_rate):
            require(rate is None or rate >= 0, "negative tariff")


@dataclass(frozen=True, slots=True)
class PricingSpec(Value):
    currency: str = "CNY"
    mode: str = "export"
    export_rate: float | None = None
    import_rate: float | None = None
    periods: tuple[TariffPeriodSpec, ...] = ()
    demand_rate_per_kw: float | None = None
    cost_per_w: float | None = None
    capex: float | None = None
    annual_opex: float | None = None
    discount_rate: float = 0.08
    study_years: int = 25
    degradation: float = 0.005
    tariff_escalation: float = 0.0
    opex_escalation: float = 0.0

    def _check(self):
        require(len(self.currency) == 3 and all("A" <= c <= "Z" for c in self.currency), "invalid currency")
        for value in (self.export_rate, self.import_rate, self.demand_rate_per_kw, self.cost_per_w,
                      self.capex, self.annual_opex, self.discount_rate):
            require(value is None or value >= 0, "negative price or cost")
        require(1 <= self.study_years <= 100 and 0 <= self.degradation <= 1, "invalid study horizon or degradation")
        require(min(self.tariff_escalation, self.opex_escalation) >= -1, "invalid escalation")


@dataclass(frozen=True, slots=True)
class DirectDesignSpec(Value):
    scope: str
    family: Family
    purpose: Purpose = "design"
    site: SiteSpec | None = None
    geometry: tuple[GeometrySpec, ...] = ()
    wiring: WiringSpec = WiringSpec()
    total_quantity: int | None = None
    export_limit_kw: float | None = None
    approved_capacity_kw: float | None = None
    wiring_loss: float | None = None
    mismatch: float | None = None
    min_cell_c: float | None = None
    max_cell_c: float | None = None
    imax_mppt_a: float | None = None
    isc_max_mppt_a: float | None = None
    provenance: tuple[InputProvenance, ...] = ()
    unverified_items: tuple[str, ...] = ()

    def _check(self):
        require(self.scope == self.scope.strip(), "invalid scope")
        distinct((plane.plane_id for plane in self.geometry), "plane IDs", required=False)
        if self.total_quantity is not None:
            require(self.total_quantity > 0, "invalid module quantity")
            require(self.wiring.module_count in (None, self.total_quantity), "module quantity mismatch")
        for power in (self.export_limit_kw, self.approved_capacity_kw):
            require(power is None or power >= 0, "negative grid limit")
        for loss in (self.wiring_loss, self.mismatch):
            require(loss is None or 0 <= loss <= 1, "invalid loss fraction")
        for current in (self.imax_mppt_a, self.isc_max_mppt_a):
            require(current is None or current > 0, "expected a positive MPPT current in A")
        for temperature in (self.min_cell_c, self.max_cell_c):
            require(temperature is None or temperature >= -273.15, "invalid cell temperature")
        if self.min_cell_c is not None and self.max_cell_c is not None:
            require(self.min_cell_c <= self.max_cell_c, "reversed cell temperatures")


@dataclass(frozen=True, slots=True)
class InstalledWiring(Value):
    topology: Topology
    supporting_fact_ids: tuple[str, ...]

    def _check(self):
        distinct(self.supporting_fact_ids, "installed wiring evidence")


@dataclass(frozen=True, slots=True)
class ProposedWiring(Value):
    topology: Topology
    parent_topology_id: Digest | None = None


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
    family: Family
    intent: PhysicalIntent
    planes: tuple[Plane, ...]
    equipment: tuple[Equipment, ...]
    wiring: InstalledWiring | ProposedWiring
    parent: ParentLineage | None
    holds: HoldSet
    schema_version: Literal[2] = field(default=2, kw_only=True)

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
        require(type(self.wiring) is ProposedWiring, "require proposed wiring")
        if self.purpose == "revision":
            require(self.parent and self.parent.topology_id == self.wiring.parent_topology_id,
                    "revision needs matching parent topology")
        else:
            require(self.parent is None and self.wiring.parent_topology_id is None, "unexpected parent")


@dataclass(frozen=True, slots=True)
class ConstraintPolicy(Value):
    ledger: EvidenceLedger
    candidate_ids: tuple[str, ...]
    holds: HoldSet
    objective: Objective = "E_Grid"
    reference_candidate: str | None = None
    absolute_tolerance: float = 0.0
    relative_tolerance: float = 0.0
    required_evidence: tuple[Requirement, ...] = ("native_readback",)
    schema_version: Literal[2] = field(default=2, kw_only=True)

    @property
    def scope(self):
        return self.ledger.scope

    def _check(self):
        self.holds.includes(self.ledger.holds)
        distinct(self.candidate_ids, "candidate IDs")
        if self.reference_candidate is not None:
            require(self.reference_candidate in self.candidate_ids, "unknown reference candidate")
        require(self.absolute_tolerance >= 0 and 0 <= self.relative_tolerance <= 1, "invalid tolerance")
        distinct(self.required_evidence, "required evidence")
        require("native_readback" in self.required_evidence, "mandatory_readback")
        if "incremental_npv" in self.required_evidence:
            require("settlement" in self.required_evidence, "incremental NPV requires settlement")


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
    schema_version: Literal[2] = field(default=2, kw_only=True)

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
        if layout.get("type") == "GeometrySpec":
            geometry = decode_value(GeometrySpec, layout)
            require(geometry.plane_id == plane.plane_id, "wrong survey plane")
            return orientation + (geometry.width_m, geometry.depth_m, geometry.elevation_m, geometry.pitch_m,
                                  geometry.module_rows, geometry.table_columns, geometry.setback_m,
                                  geometry.clearance_m, geometry.origin_m, geometry.boundary, geometry.exclusions)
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

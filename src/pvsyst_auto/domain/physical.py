"""Direct engineering inputs, physical intent and solved plans."""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
import json
from types import MappingProxyType
from typing import Literal

from .evidence import ISOLATED, EvidenceLedger
from .values import (
    Digest, HoldSet, Purpose, Value, Version, decode_value, distinct, fingerprint, finite_number,
    logical_name_key, require,
)


Variable = Literal[
    "E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "WindVel", "GlobInc", "T_Amb",
    "GlobShd", "ShdElec", "GlobSlg", "SlgLoss", "GlobBak", "PhiAng", "PlTilt", "EACOhmL", "EMVTrfL",
    "EHVTrfL", "EMVOhmL", "EHVOhmL", "GlobHrz",
    "E_User", "EFrGrid", "EDirUse", "E_Miss", "EBatCh", "EBatDis", "SOC_End", "CL_Chrg", "CL_InvB",
]
XYZ = tuple[float, float, float]
Face = tuple[int, int, int]
Months = tuple[float, ...]
SeriesValue = float | Months
Mounting = Literal["fixed", "flush", "raised", "tracking", "dome"]
Metal = Literal["copper", "aluminium"]
ISO60228_SECTIONS = MappingProxyType({area: index for index, area in enumerate(
    (10, 16, 25, 35, 50, 70, 95, 120, 150, 185, 240, 300, 400, 500, 630, 800, 1000, 1200), 5
)})
Family = Literal["fixed_ground", "ci_roof"]
Objective = Literal["E_Grid", "year1_revenue", "npv", "incremental_npv"]
ProvenanceKind = Literal["document_fact", "user_assumption", "system_default"]
Point = tuple[float, float]
Polygon = tuple[Point, ...]
Requirement = Literal["native_readback", "IL_Imax", "IL_Pmax", "settlement", "incremental_npv"]
StorageStrategy = Literal["self_consumption", "peak_shaving", "power_shift", "weak_grid"]
NativeStorageStrategy = Literal["SelfConsumption", "PeakShaving", "PowerShift", "WeakGrid"]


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
class Building(Value):
    id: str
    origin_m: XYZ
    length_m: float
    width_m: float
    height_m: float
    rotation_deg: float = 0

    def _check(self):
        require(min(self.length_m, self.width_m, self.height_m) > 0, "invalid building dimensions")


@dataclass(frozen=True, slots=True)
class Wall(Value):
    id: str
    start_m: XYZ
    end_m: XYZ
    height_m: float
    thickness_m: float = 0.2

    def _check(self):
        require(self.start_m != self.end_m, "coincident wall endpoints")
        require(min(self.height_m, self.thickness_m) > 0, "invalid wall dimensions")


@dataclass(frozen=True, slots=True)
class Tree(Value):
    id: str
    origin_m: XYZ
    top_height_m: float
    middle_height_m: float
    bottom_height_m: float
    trunk_height_m: float
    crown_diameter_m: float
    trunk_diameter_m: float
    rotation_deg: float = 0

    def _check(self):
        require(min(self.top_height_m, self.middle_height_m, self.bottom_height_m,
                    self.trunk_height_m, self.crown_diameter_m, self.trunk_diameter_m) > 0,
                "invalid tree dimensions")


@dataclass(frozen=True, slots=True)
class Mesh(Value):
    id: str
    vertices_m: tuple[XYZ, ...]
    triangles: tuple[Face, ...]

    def _check(self):
        require(self.triangles, "missing mesh triangles")
        # A valid face can collapse when written to the six-decimal native scene.
        native = tuple(tuple(Decimal(f"{x:.6f}") for x in point) for point in self.vertices_m)
        for face in self.triangles:
            require(len(set(face)) == 3 and min(face) >= 0 and max(face) < len(native),
                    "invalid triangle indices")
            for vertices in (self.vertices_m, native):
                a, b, c = (vertices[index] for index in face)
                u = tuple(y - x for x, y in zip(a, b))
                v = tuple(z - x for x, z in zip(a, c))
                require(any(u[i] * v[i - 1] != v[i] * u[i - 1] for i in range(3)), "degenerate triangle")


Obstacle = Building | Wall | Tree | Mesh


@dataclass(frozen=True, slots=True)
class HorizonProfile(Value):
    name: str
    points_deg: tuple[Point, ...]

    def _check(self):
        require(len(self.name.encode("utf-8")) <= 80, "horizon name exceeds 80 bytes")
        require(4 <= len(self.points_deg) <= 100, "invalid horizon point count")
        previous = -181
        for azimuth, elevation in self.points_deg:
            require(-180 <= azimuth <= 180 and previous < azimuth and 0 <= elevation <= 90,
                    "invalid horizon angles")
            require(azimuth == round(azimuth, 1) and elevation == round(elevation, 1),
                    "expected horizon angles in tenths of a degree")
            previous = azimuth


@dataclass(frozen=True, slots=True)
class HorizonDEM(Value):
    points_m: tuple[XYZ, ...]
    origin_m: XYZ
    sectors: int = 36
    min_radius_m: float = 50
    max_radius_m: float = 50000
    earth_curvature: bool = True

    def _check(self):
        require(len(self.points_m) >= 3 and 4 <= self.sectors <= 96, "invalid DEM sampling")
        require(0 <= self.min_radius_m < self.max_radius_m, "invalid DEM radii")


@dataclass(frozen=True, slots=True)
class TrackingSpec(Value):
    axis_azimuth_deg: float = 0
    min_phi_deg: float = -60
    max_phi_deg: float = 60
    backtracking: bool = True
    axis_height_m: float = 2.5
    central_gap_m: float = 0
    pitch_slope_deg: float = 0

    def _check(self):
        require(-180 <= self.axis_azimuth_deg <= 180 and -45 <= self.pitch_slope_deg <= 45,
                "invalid tracking axis or slope")
        require(-90 <= self.min_phi_deg <= 0 <= self.max_phi_deg <= 90 and self.min_phi_deg < self.max_phi_deg,
                "invalid tracking range")
        require(self.axis_height_m > 0 and self.central_gap_m >= 0, "invalid tracker dimensions")


@dataclass(frozen=True, slots=True)
class DomeSpec(Value):
    top_spacing_m: float = 0
    wiring: Literal["dual_mppt", "mixed"] = "dual_mppt"

    def _check(self):
        require(self.top_spacing_m >= 0, "negative dome spacing")


@dataclass(frozen=True, slots=True)
class PartitionSpec(Value):
    partitions_x: int
    partitions_y: int
    electrical_effect_fraction: float = 1

    def _check(self):
        require(min(self.partitions_x, self.partitions_y) > 0, "invalid partition count")
        require(0 <= self.electrical_effect_fraction <= 1, "invalid electrical shading fraction")


@dataclass(frozen=True, slots=True)
class PlaneMount(Value):
    plane_id: str
    orientation: Literal["portrait", "landscape"]
    spacing_x_m: float
    spacing_y_m: float
    mounting: Mounting
    parapet_height_m: float = 0
    parapet_thickness_m: float = 0.2
    tracking: TrackingSpec | None = None
    dome: DomeSpec | None = None
    partition: PartitionSpec | None = None

    def _check(self):
        require(min(self.spacing_x_m, self.spacing_y_m, self.parapet_height_m) >= 0
                and self.parapet_thickness_m > 0, "invalid spacing or parapet dimensions")
        require((self.mounting == "tracking") == (self.tracking is not None)
                and (self.mounting == "dome") == (self.dome is not None), "mounting mismatch")


@dataclass(frozen=True, slots=True)
class ComponentRef(Value):
    kind: Literal["PAN", "OND", "BTR"]
    source_id: str
    imax_mppt_a: float | None = None
    isc_max_mppt_a: float | None = None

    def _check(self):
        for current in (self.imax_mppt_a, self.isc_max_mppt_a):
            require(current is None or (self.kind == "OND" and current > 0), "invalid inverter MPPT current")


def _check_storage_soc(spec):
    require(0 <= spec.soc_min < spec.soc_max <= 1, "invalid SOC bounds")
    require(spec.soc_min <= spec.soc_init <= spec.soc_max, "invalid initial SOC")
    require(spec.soc_min <= spec.reserve_soc <= spec.soc_max, "invalid reserve SOC")


def _check_storage_efficiencies(spec):
    for euro, maximum in ((spec.charger_euro_efficiency_pct, spec.charger_max_efficiency_pct),
                          (spec.inverter_euro_efficiency_pct, spec.inverter_max_efficiency_pct)):
        require(50 <= euro <= maximum <= 100, "invalid storage efficiency")


def _check_storage_schedule(spec):
    start, end = spec.discharge_start_hour, spec.discharge_end_hour
    require((start is None) == (end is None), "incomplete discharge window")
    if start is not None:
        require(0 <= start <= 23 and 0 <= end <= 23 and start != end, "invalid discharge window")


@dataclass(frozen=True, slots=True)
class GridOutage(Value):
    start_hour: int
    duration_hours: int

    def _check(self):
        require(0 <= self.start_hour < 8760, "invalid grid outage start hour")
        require(1 <= self.duration_hours <= 8760 - self.start_hour, "invalid grid outage duration")


@dataclass(frozen=True, slots=True)
class StorageSpec(Value):
    battery: ComponentRef | None = None
    strategy: StorageStrategy = "self_consumption"
    energy_kwh: float | None = None
    series_count: int | None = None
    parallel_count: int | None = None
    max_charge_kw: float | None = None
    max_discharge_kw: float | None = None
    soc_min: float = 0.10
    soc_max: float = 0.95
    soc_init: float = 0.50
    reserve_soc: float = 0.10
    charger_max_efficiency_pct: float = 97.0
    charger_euro_efficiency_pct: float = 96.0
    inverter_max_efficiency_pct: float = 97.0
    inverter_euro_efficiency_pct: float = 96.0
    grid_limit_kw: float | None = None
    charging_strategy: str | None = None
    discharging_strategy: str | None = None
    discharge_start_hour: int | None = None
    discharge_end_hour: int | None = None
    charging_power_kw: float | None = None
    discharging_power_kw: float | None = None
    charging_pv_fraction: float | None = None
    temperature_c: float = 20.0
    unavailability_periods: tuple[GridOutage, ...] = ()

    def _check(self):
        if self.battery is not None:
            require(self.battery.kind == "BTR", "storage requires a BTR battery")
        for value in (self.energy_kwh, self.series_count, self.parallel_count,
                      self.max_charge_kw, self.max_discharge_kw, self.discharging_power_kw):
            require(value is None or value > 0, "invalid storage positive value")
        require(self.grid_limit_kw is None or self.grid_limit_kw >= 0, "invalid storage grid limit")
        require(self.charging_power_kw is None or self.charging_power_kw >= 0, "invalid storage charging power")
        require(self.charging_pv_fraction is None or 0 < self.charging_pv_fraction <= 1,
                "invalid PV charging fraction")
        require(-30 <= self.temperature_c <= 60, "invalid storage temperature")
        require(len(self.unavailability_periods) <= 1000, "too many grid unavailability periods")
        require(not self.unavailability_periods or self.strategy == "weak_grid",
                "unavailability_periods requires weak_grid storage")
        _check_storage_soc(self)
        _check_storage_efficiencies(self)
        _check_storage_schedule(self)


@dataclass(frozen=True, slots=True)
class BifacialSpec(Value):
    enabled: bool
    bifaciality_factor: float | None
    ground_albedo: float | None
    rear_shading_factor: float
    mismatch_loss_factor: float
    height_above_ground_m: float | None

    def _check(self):
        _check_bifacial(self)


def _check_bifacial(spec):
    require(spec.bifaciality_factor is None or 0 < spec.bifaciality_factor <= 1, "invalid bifaciality")
    require(spec.height_above_ground_m is None or spec.height_above_ground_m > 0, "invalid bifacial height")
    for value in (spec.ground_albedo, spec.rear_shading_factor, spec.mismatch_loss_factor):
        require(value is None or 0 <= value <= 1, "invalid bifacial fraction")


@dataclass(frozen=True, slots=True)
class SubarraySpec(Value):
    id: str
    plane_id: str
    module: ComponentRef
    inverter: ComponentRef
    wiring: WiringSpec
    total_quantity: int | None = None
    face: Literal["front", "back"] | None = None
    bifacial: BifacialSpec | None = None
    inverter_group: str | None = None

    def _check(self):
        require(self.module.kind == "PAN" and self.inverter.kind == "OND", "wrong subarray components")
        if self.total_quantity is not None:
            require(self.total_quantity > 0 and self.wiring.module_count in (None, self.total_quantity),
                    "subarray quantity mismatch")
        if self.wiring.topology:
            require(all(s.plane_id == self.plane_id for s in self.wiring.topology.strings),
                    "subarray string on another plane")


@dataclass(frozen=True, slots=True)
class CableSpec(Value):
    length_m: float
    material: Metal
    section_mm2: int

    def _check(self):
        require(self.length_m > 0 and self.length_m == round(self.length_m, 1),
                "expected positive cable length in tenths of a metre")
        require(self.section_mm2 in ISO60228_SECTIONS, "unsupported cable section")


@dataclass(frozen=True, slots=True)
class ACLossTarget(Value):
    loss_fraction: float

    def _check(self):
        require(0 <= self.loss_fraction <= 1, "invalid AC loss fraction")


@dataclass(frozen=True, slots=True)
class SubarrayResistanceSpec(Value):
    subarray_id: str
    resistance_mohm: float
    stc_loss_fraction: float

    def _check(self):
        require(self.resistance_mohm >= 0 and 0 <= self.stc_loss_fraction <= 1,
                "invalid subarray DC resistance specification")


@dataclass(frozen=True, slots=True)
class InverterCableSpec(Value):
    inverter_id: str
    cable: CableSpec
    parallel_runs: int = 1

    def _check(self):
        require(1 <= self.parallel_runs <= 16, "invalid parallel cable runs")


@dataclass(frozen=True, slots=True)
class TransformerSpec(Value):
    count: int
    output_voltage_kv: float
    nominal_power_kva: float
    iron_loss_kw: float | None
    copper_loss_kw: float | None
    iron_loss_fraction: float | None
    copper_loss_fraction: float | None
    night_disconnect: bool
    cable: CableSpec | None

    def _check(self):
        require(1 <= self.count <= 200 and self.nominal_power_kva > 0 and 1 <= self.output_voltage_kv <= 500,
                "invalid transformer rating")
        if self.iron_loss_kw is not None or self.copper_loss_kw is not None:
            require(self.iron_loss_fraction is None and self.copper_loss_fraction is None,
                    "mixed transformer loss units")
            require(all(v is not None and v > 0 for v in (self.iron_loss_kw, self.copper_loss_kw)),
                    "expected positive iron and copper losses in kW")
        else:
            fractions = (self.iron_loss_fraction, self.copper_loss_fraction)
            require(all(v is not None and 0 <= v <= 1 for v in fractions), "expected iron and copper loss fractions")


@dataclass(frozen=True, slots=True)
class Transformers(Value):
    mv: TransformerSpec
    hv: TransformerSpec | None = None

    def _check(self):
        require(self.mv.output_voltage_kv <= 66, "invalid MV voltage")
        if self.hv:
            require(self.hv.count == 1 and self.hv.output_voltage_kv >= max(30, self.mv.output_voltage_kv),
                    "invalid HV transformer")


@dataclass(frozen=True, slots=True)
class PhysicalLossSpec(Value):
    albedo: SeriesValue = 0.2
    u_const: float = 20
    u_wind: float | None = None
    soiling: SeriesValue | None = None
    lid_loss: float = 0
    module_quality_loss: float = 0
    ac_wiring: CableSpec | ACLossTarget | tuple[InverterCableSpec, ...] | None = None
    transformers: Transformers | None = None
    dc_wiring_mohm: tuple[SubarrayResistanceSpec, ...] = ()

    def _check(self):
        for value in (self.albedo, self.soiling):
            if isinstance(value, tuple):
                require(len(value) == 12, "expected twelve monthly values")
                require(all(0 <= v <= 1 for v in value), "invalid monthly fraction")
            elif value is not None:
                require(0 <= value <= 1, "invalid albedo or soiling fraction")
        require(15 <= self.u_const <= 100 and (self.u_wind is None or 0 <= self.u_wind <= 50),
                "invalid thermal coefficients")
        require(0 <= self.lid_loss <= 1,
                "invalid module loss: lid_loss must be a decimal fraction in [0, 1] (e.g. 0.02 for 2%)")
        require(-0.05 <= self.module_quality_loss <= 0.20,
                "invalid module loss: module_quality_loss must be a decimal fraction in [-0.05, 0.20] "
                "(e.g. -0.008 for +0.8% gain or 0.02 for 2% loss)")
        if isinstance(self.ac_wiring, tuple):
            distinct((item.inverter_id for item in self.ac_wiring), "inverter AC cables")
        distinct((item.subarray_id for item in self.dc_wiring_mohm), "subarray DC resistance", required=False)


@dataclass(frozen=True, slots=True)
class DesignFeatures(Value):
    mounts: tuple[PlaneMount, ...]
    obstacles: tuple[Obstacle, ...]
    horizon: HorizonProfile | HorizonDEM | None
    bifacial: BifacialSpec | None
    subarrays: tuple[SubarraySpec, ...]
    losses: PhysicalLossSpec
    storage: StorageSpec | None = None

    def _check(self):
        distinct((m.plane_id for m in self.mounts), "mounted planes", required=False)
        distinct((o.id for o in self.obstacles), "obstacles", required=False)
        distinct((a.id for a in self.subarrays), "subarrays", required=False)
        mounts = {m.plane_id: m for m in self.mounts}
        for array in self.subarrays:
            require(array.plane_id in mounts, "unknown subarray plane")
            require(array.face is None or mounts[array.plane_id].dome, "face requires a dome")


@dataclass(frozen=True, slots=True)
class DetailedDesignSpec(DirectDesignSpec):
    features: DesignFeatures = field(kw_only=True)

    def _check(self):
        DirectDesignSpec._check(self)
        planes = {p.plane_id: p for p in self.geometry}
        require(planes.keys() == {m.plane_id for m in self.features.mounts}, "mounts must cover geometry")
        for mount in self.features.mounts:
            if mount.tracking:
                pitch = planes[mount.plane_id].pitch_m
                require(pitch is not None and pitch > 0, "tracking requires pitch")
            require(not mount.parapet_height_m or self.family == "ci_roof", "parapet requires roof")
        arrays = self.features.subarrays
        if self.wiring.topology:
            require(all(a.wiring.topology is None for a in arrays), "competing project and subarray topologies")
        if arrays and self.total_quantity is not None:
            counts = tuple(a.total_quantity if a.total_quantity is not None else a.wiring.module_count
                           for a in arrays)
            require(None in counts or sum(counts) == self.total_quantity, "subarray quantity mismatch")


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
    kind: Literal["module", "inverter", "battery"]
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
class ArrayBinding(Value):
    id: str
    native_id: int
    plane_id: str
    module_model: str
    inverter_model: str
    string_ids: tuple[str, ...]
    inverter_ids: tuple[str, ...]
    orientation_ids: tuple[int, ...]
    power_sharing_id: int | None = None

    def _check(self):
        distinct(self.string_ids, "array strings")
        distinct(self.inverter_ids, "array inverters")
        distinct(self.orientation_ids, "array orientations")
        require(self.native_id > 0 and min(self.orientation_ids) > 0, "invalid native array or orientation ID")
        require(self.power_sharing_id is None or self.power_sharing_id >= 0, "invalid power sharing ID")


@dataclass(frozen=True, slots=True)
class TablePlacement(Value):
    array_id: str
    orientation_id: int
    origin_m: XYZ
    rows: int
    columns: int
    width_m: float
    depth_m: float

    def _check(self):
        require(min(self.orientation_id, self.rows, self.columns, self.width_m, self.depth_m) > 0,
                "invalid table orientation or dimensions")


@dataclass(frozen=True, slots=True)
class ResolvedBifacial(Value):
    orientation_id: int
    model: Literal["Sheds2D", "Trackers2D"]
    param_origin: Literal["RegularSheds", "UnlimSheds"]
    bifaciality_factor: float
    ground_albedo: float
    rear_shading_factor: float
    mismatch_loss_factor: float
    height_above_ground_m: float

    def _check(self):
        require(self.orientation_id > 0, "invalid bifacial orientation")
        _check_bifacial(self)


@dataclass(frozen=True, slots=True)
class ResolvedCable(Value):
    """One physical inverter lead, including all subarrays sharing it."""

    inverter_id: str
    array_ids: tuple[str, ...]
    cable: CableSpec
    parallel_runs: int = 1
    reference_power_kw: float | None = None
    resistivity_ohm_mm2_m: float | None = None
    reference_temperature_c: float | None = None
    actual_loss_fraction: float | None = None

    def _check(self):
        distinct(self.array_ids, "AC cable arrays")
        require(1 <= self.parallel_runs <= 16, "invalid parallel cable runs")
        for value in (self.reference_power_kw, self.resistivity_ohm_mm2_m):
            require(value is None or value > 0, "invalid cable reference power or resistivity")
        require(self.reference_temperature_c is None or self.reference_temperature_c >= -273.15,
                "invalid cable temperature")
        require(self.actual_loss_fraction is None or 0 <= self.actual_loss_fraction <= 1,
                "invalid realized AC loss")


@dataclass(frozen=True, slots=True)
class ResolvedTransformer(Value):
    """Circuit STC values, MV main-array fractions and per-transformer datasheet values."""

    stage: Literal["mv", "hv"]
    nominal_power_kva: float
    loss_basis_power_kw: float
    stc_ref_power_kw: float
    stc_iron_loss_kw: float
    stc_iron_loss_fraction: float
    stc_copper_loss_fraction: float
    main_iron_loss_fraction: float | None = None
    main_copper_loss_fraction: float | None = None
    iron_loss_kw: float | None = None
    copper_loss_kw: float | None = None

    def _check(self):
        require(min(self.nominal_power_kva, self.loss_basis_power_kw, self.stc_ref_power_kw) > 0,
                "invalid transformer power basis")
        require(self.stc_iron_loss_kw >= 0, "negative transformer iron loss")
        for fraction in (self.stc_iron_loss_fraction, self.stc_copper_loss_fraction):
            require(0 <= fraction <= 1, "invalid STC loss fraction")
        for value in (self.main_iron_loss_fraction, self.main_copper_loss_fraction):
            require((value is not None) == (self.stage == "mv"), "expected main loss fractions for MV only")
            require(value is None or 0 <= value <= 1, "invalid transformer loss fraction")
        require((self.iron_loss_kw is None) == (self.copper_loss_kw is None), "incomplete datasheet losses")
        if self.iron_loss_kw is not None:
            require(min(self.iron_loss_kw, self.copper_loss_kw) > 0, "invalid datasheet losses")


@dataclass(frozen=True, slots=True)
class ResolvedStorage(Value):
    battery_model: str
    battery_file: str
    series_count: int
    parallel_count: int
    nominal_voltage_v: float
    nominal_energy_kwh: float
    usable_energy_kwh: float
    strategy: NativeStorageStrategy
    charging_strategy: str
    discharging_strategy: str
    max_charge_kw: float
    max_discharge_kw: float
    soc_min: float
    soc_max: float
    soc_init: float
    reserve_soc: float
    charger_max_efficiency_pct: float
    charger_euro_efficiency_pct: float
    inverter_max_efficiency_pct: float
    inverter_euro_efficiency_pct: float
    has_load: bool = False
    grid_limit_kw: float | None = None
    discharge_start_hour: int | None = None
    discharge_end_hour: int | None = None
    charging_power_kw: float | None = None
    discharging_power_kw: float | None = None
    charging_pv_fraction: float | None = None
    temperature_c: float = 20.0
    unavailability_periods: tuple[GridOutage, ...] = ()

    def _check(self):
        require(self.battery_file.lower().endswith(".btr"), "expected BTR battery file")
        require(min(self.series_count, self.parallel_count, self.nominal_voltage_v,
                    self.nominal_energy_kwh, self.usable_energy_kwh, self.max_charge_kw,
                    self.max_discharge_kw) > 0, "invalid resolved storage rating")
        require(self.grid_limit_kw is None or self.grid_limit_kw >= 0, "invalid storage grid limit")
        require(self.charging_power_kw is None or self.charging_power_kw >= 0, "invalid storage charging power")
        require(self.discharging_power_kw is None or self.discharging_power_kw > 0, "invalid storage discharge power")
        require(self.charging_pv_fraction is None or 0 < self.charging_pv_fraction <= 1,
                "invalid PV charging fraction")
        require(-30 <= self.temperature_c <= 60, "invalid storage temperature")
        require(len(self.unavailability_periods) <= 1000, "too many grid unavailability periods")
        require(not self.unavailability_periods or self.strategy == "WeakGrid",
                "unavailability_periods requires WeakGrid storage")
        _check_storage_soc(self)
        _check_storage_efficiencies(self)
        _check_storage_schedule(self)


@dataclass(frozen=True, slots=True)
class ResolvedEffects(Value):
    losses: PhysicalLossSpec = PhysicalLossSpec()
    cables: tuple[ResolvedCable, ...] = ()
    transformers: tuple[ResolvedTransformer, ...] = ()

    def _check(self):
        distinct((c.inverter_id for c in self.cables), "AC cable owners", required=False)
        wiring = self.losses.ac_wiring
        if isinstance(wiring, CableSpec):
            require(self.cables and all(c.cable == wiring for c in self.cables), "AC cable mismatch")
        elif isinstance(wiring, tuple):
            by_inv = {item.inverter_id: item for item in wiring}
            require(self.cables and {c.inverter_id for c in self.cables} == by_inv.keys(), "AC cable mismatch")
            for cable in self.cables:
                spec = by_inv[cable.inverter_id]
                require(cable.cable == spec.cable and cable.parallel_runs == spec.parallel_runs, "AC cable mismatch")
        elif isinstance(wiring, ACLossTarget) and wiring.loss_fraction > 0:
            require(self.cables, "missing equivalent cable")
            for cable in self.cables:
                require(None not in (cable.reference_power_kw, cable.resistivity_ohm_mm2_m,
                                     cable.reference_temperature_c, cable.actual_loss_fraction),
                        "missing equivalent cable basis")
        else:
            require(not self.cables, "unexpected AC cable")
        self._check_transformers()

    def _check_transformers(self):
        distinct((t.stage for t in self.transformers), "transformer stages", required=False)
        stages = self.losses.transformers
        expected = {}
        if stages:
            expected["mv"] = stages.mv
            if stages.hv:
                expected["hv"] = stages.hv
        require({t.stage for t in self.transformers} == expected.keys(), "transformer stage mismatch")
        for unit in self.transformers:
            spec = expected[unit.stage]
            require(unit.nominal_power_kva == spec.nominal_power_kva, "transformer rating mismatch")
            if spec.iron_loss_kw is not None:
                require((unit.iron_loss_kw, unit.copper_loss_kw) == (spec.iron_loss_kw, spec.copper_loss_kw),
                        "transformer datasheet mismatch")
            elif unit.stage == "hv":
                require(unit.iron_loss_kw is not None, "missing HV datasheet losses")


@dataclass(frozen=True, slots=True)
class ResolvedPlant(Value):
    mounts: tuple[PlaneMount, ...]
    obstacles: tuple[Mesh | Tree, ...]
    horizon: HorizonProfile | None
    arrays: tuple[ArrayBinding, ...]
    tables: tuple[TablePlacement, ...]
    bifacial: tuple[ResolvedBifacial, ...]
    effects: ResolvedEffects
    storage: ResolvedStorage | None = None

    def _check(self):
        distinct((m.plane_id for m in self.mounts), "mounted planes")
        distinct((o.id for o in self.obstacles), "obstacles", required=False)
        distinct((a.id for a in self.arrays), "arrays")
        distinct((a.native_id for a in self.arrays), "native arrays")
        distinct((s for a in self.arrays for s in a.string_ids), "bound strings")
        distinct((b.orientation_id for b in self.bifacial), "bifacial orientations", required=False)
        self._check_orientations()
        self._check_inverters()

    def _check_orientations(self):
        mounts = {m.plane_id: m for m in self.mounts}
        require({a.plane_id for a in self.arrays} == mounts.keys(), "array plane mismatch")
        expected = {(a.id, o) for a in self.arrays for o in a.orientation_ids}
        require({(t.array_id, t.orientation_id) for t in self.tables} == expected, "table orientation mismatch")
        models = {b.orientation_id: b.model for b in self.bifacial}
        require(models.keys() <= {o for _, o in expected}, "unknown bifacial orientation")
        for array in self.arrays:
            mount = mounts[array.plane_id]
            model = "Trackers2D" if mount.tracking else "Sheds2D"
            for orientation in array.orientation_ids:
                if orientation in models:
                    require(not mount.dome and models[orientation] == model, "incompatible bifacial model")

    def _check_inverters(self):
        models = {}
        for array in self.arrays:
            for key in array.inverter_ids:
                require(models.setdefault(key, array.inverter_model) == array.inverter_model,
                        "conflicting inverter models")
        if self.effects.cables:
            owners = {(i, a.id) for a in self.arrays for i in a.inverter_ids}
            require({(c.inverter_id, a) for c in self.effects.cables for a in c.array_ids} == owners,
                    "AC cable ownership mismatch")


@dataclass(frozen=True, slots=True)
class DetailedIntent(PhysicalIntent):
    plant: ResolvedPlant = field(kw_only=True)

    def _check(self):
        PhysicalIntent._check(self)
        require(sum(t.rows * t.columns for t in self.plant.tables) == self.module_count,
                "table inventory mismatch")


@dataclass(frozen=True, slots=True)
class ProjectSpec(Value):
    ledger: EvidenceLedger
    family: Family
    intent: PhysicalIntent | DetailedIntent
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
        require({"module", "inverter"} <= {item.kind for item in self.equipment}, "missing equipment")
        for component in self.equipment:
            citation = self.ledger.cite(component.fact_id, "equipment")
            require(citation.scope == component.kind and citation.normalized == component.model,
                    "equipment identity mismatch")
        self._check_intent()
        for plane in self.planes:
            self._check_plane(plane)
        self._check_wiring()
        if isinstance(self.intent, DetailedIntent):
            self._check_plant(self.intent.plant)

    def _check_plant(self, plant):
        require({p.plane_id for p in self.planes} == {m.plane_id for m in plant.mounts}, "mount plane mismatch")
        strings = {s.string_id: s for s in self.wiring.topology.strings}
        require({key for a in plant.arrays for key in a.string_ids} == strings.keys(), "array string coverage")
        models = {(e.kind, e.model) for e in self.equipment}
        self._check_plant_storage(plant, models)
        modules = Counter()
        for table in plant.tables:
            modules[table.array_id] += table.rows * table.columns
        ports = {}
        for array in plant.arrays:
            require(("module", array.module_model) in models and ("inverter", array.inverter_model) in models,
                    "unknown array equipment")
            runs = tuple(strings[key] for key in array.string_ids)
            require(all(s.plane_id == array.plane_id and s.module_model == array.module_model for s in runs),
                    "array string mismatch")
            require({s.inverter_id for s in runs} == set(array.inverter_ids), "array inverter mismatch")
            require(sum(s.module_count for s in runs) == modules[array.id], "array table inventory mismatch")
            for run in runs:
                rating = (run.module_model, run.module_count)
                require(ports.setdefault((run.inverter_id, run.mppt), rating) == rating,
                        "incompatible modules or string lengths on one MPPT")

    def _check_plant_storage(self, plant, models):
        if plant.storage is not None:
            require(("battery", plant.storage.battery_model) in models, "unknown storage battery")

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
        if isinstance(self.spec.intent, DetailedIntent):
            for array in self.spec.intent.plant.arrays:
                require(all(physical[key].model == array.inverter_model for key in array.inverter_ids),
                        "physical inverter model mismatch")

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
        inputs = (
            ("geometry", (self.spec.family, geometry)), ("equipment", (equipment, self.inverters)),
            ("capacity", intent.module_count), ("export_limit", intent.export_limit_kw),
            ("weather", (intent.weather_sha256, intent.mapped_wind)), ("wiring", self.spec.wiring.topology),
            ("losses", self.losses),
        )
        if isinstance(intent, DetailedIntent):
            return inputs + (("plant", intent.plant),)
        return inputs

    @property
    def model_id(self) -> str:
        return fingerprint("physical-model", self.schema_version, self.solver_version,
                           self.spec.intent.site, self.physical_inputs())

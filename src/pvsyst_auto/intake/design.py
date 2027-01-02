"""Decode shallow design objects into the frozen physical input types."""

from dataclasses import MISSING, asdict, fields, is_dataclass, replace
from datetime import date, datetime
import json
import math

from .. import domain
from ..domain import require
from ..domain.values import finite_number


MOUNT_KEYS = {"orientation", "spacing_x_m", "spacing_y_m", "mounting", "parapet_height_m",
              "parapet_thickness_m", "tracking", "dome", "electrical_shading"}
DC_KEYS = {"wiring_loss", "mismatch"}
_OBSTACLES = {"building": domain.Building, "wall": domain.Wall, "tree": domain.Tree, "mesh": domain.Mesh}
_CURRENTS = ("imax_mppt_a", "isc_max_mppt_a")


def _object(value, path, allowed=None):
    require(type(value) is dict, f"{path} must be an object")
    if allowed is not None:
        extra = value.keys() - allowed
        if extra:
            bad = sorted(extra)
            detail = f" (unknown fields: {', '.join(bad)})" if len(bad) > 1 else ""
            raise ValueError(f"{path}.{bad[0]} is unknown{detail}; allowed: {', '.join(sorted(allowed))}")
    return value.copy()


def _array(value, path):
    require(type(value) in (list, tuple), f"{path} must be an array")
    return value


def _immutable(value):
    if isinstance(value, (list, tuple)):
        return tuple(_immutable(v) for v in value)
    return value


def _record(cls, value, path, **defaults):
    members = fields(cls)
    params = _object(value, path, {f.name for f in members})
    for field in members:
        if field.default is MISSING and field.name not in defaults and field.name not in params:
            raise ValueError(f"{path}.{field.name} is required")
    try:
        return cls(**{**defaults, **{k: _immutable(v) for k, v in params.items()}})
    except (TypeError, ValueError) as exc:
        if len(params) == 1 and cls is not domain.TransformerSpec:
            path += "." + next(iter(params))
        raise ValueError(f"{path}: {exc}") from exc


def parse_geometry(planes):
    return tuple(_record(domain.GeometrySpec, {k: v for k, v in plane.items() if k not in MOUNT_KEYS},
                         f"geometry[{i}]") for i, plane in enumerate(planes))


def parse_wiring(value, path="wiring", target_kwp=None):
    wiring = _object(value, path)
    if target_kwp is not None:
        require(type(wiring.get("target_kwp", target_kwp)) in (int, float)
                and wiring.get("target_kwp", target_kwp) == target_kwp, f"{path}: conflicting target_kwp")
        wiring["target_kwp"] = target_kwp
    if wiring.get("topology") is not None:
        key = path + ".topology"
        raw = _object(wiring["topology"], key, {"name", "strings"})
        items = _array(raw.get("strings"), key + ".strings")
        strings = tuple(_record(domain.StringAssignment, item, f"{key}.strings[{i}]")
                        for i, item in enumerate(items))
        wiring["topology"] = _record(domain.Topology, dict(raw, strings=strings), key, name="layout")
    return _record(domain.WiringSpec, wiring, path)


def _obstacle(value, index):
    path = f"obstacles[{index}]"
    params = _object(value, path)
    kind = params.pop("kind", None)
    require(type(kind) is str and kind in _OBSTACLES, f"{path}.kind must be building, wall, tree or mesh")
    return _record(_OBSTACLES[kind], params, path)


def _horizon(value):
    if isinstance(value, dict) and value.get("provider") == "pvgis":
        raise ValueError("resolve online horizon provider before parse_features")
    if isinstance(value, dict) and value.get("provider") == "dem":
        raise ValueError('use horizon={"dem": {...}} for DEM terrain profiles or horizon={"provider": "pvgis"}')
    raw = _object(value, "horizon", {"enabled", "points_deg", "dem", "name"})
    if "enabled" in raw:
        require(len(raw) == 1 and raw["enabled"] is False, "horizon.enabled must be false and used alone")
        return None
    require(("dem" in raw) != ("points_deg" in raw), "horizon requires either points_deg or dem")
    if "dem" in raw:
        name = raw.get("name", "Custom Horizon")
        require(type(name) is str and name.strip() and len(name.encode()) <= 80, "invalid horizon.name")
        return _record(domain.HorizonDEM, raw["dem"], "horizon.dem")
    return _record(domain.HorizonProfile, raw, "horizon", name="Custom Horizon")


def _partition(value, path):
    raw = _object(value, path)
    mode = raw.pop("mode", "linear")
    if mode == "linear":
        require(not raw, f"{path} requires mode=partition for partition parameters")
        return None
    require(mode == "partition", f"{path}.mode must be linear or partition")
    return _record(domain.PartitionSpec, raw, path)


def _mount(plane, raw, family):
    path = f"geometry.{plane.plane_id}"
    params = {k: raw[k] for k in MOUNT_KEYS if k in raw}
    default = "fixed" if family == "fixed_ground" else "flush"
    for key, cls in (("tracking", domain.TrackingSpec), ("dome", domain.DomeSpec)):
        if key in params or params.get("mounting") == key:
            params.setdefault("mounting", key)
            params[key] = _record(cls, params.get(key, {}), path + "." + key)
    require(not ("tracking" in params and "dome" in params), f"{path}: tracking and dome are mutually exclusive")
    if "tracking" in params:
        require(plane.pitch_m is not None and plane.pitch_m > 0, f"{path}.pitch_m required for tracking")
    if "electrical_shading" in params:
        params["partition"] = _partition(params.pop("electrical_shading"), path + ".electrical_shading")
    return _record(domain.PlaneMount, params, path, plane_id=plane.plane_id, orientation="portrait",
                   mounting=default, spacing_x_m=0, spacing_y_m=0)


def _bifacial(value, path):
    return _record(domain.BifacialSpec, value, path, enabled=True, bifaciality_factor=None,
                   ground_albedo=None, rear_shading_factor=0.05, mismatch_loss_factor=0.10,
                   height_above_ground_m=None)


def _transformer(value, stage):
    path = "losses.transformers." + stage
    raw = _object(value, path)
    if "cable" in raw:
        raw["cable"] = _record(domain.CableSpec, raw["cable"], path + ".cable", material="copper")
    return _record(domain.TransformerSpec, raw, path, count=1, output_voltage_kv=20 if stage == "mv" else 110,
                   iron_loss_kw=None, copper_loss_kw=None, iron_loss_fraction=None, copper_loss_fraction=None,
                   night_disconnect=False, cable=None)


def _inverter_cable(item, path):
    raw = _object(item, path)
    owner = {key: raw.pop(key) for key in ("inverter_id", "parallel_runs") if key in raw}
    return _record(domain.InverterCableSpec, owner, path, cable=_record(domain.CableSpec, raw, path))


def _ac_wiring(value):
    path = "losses.ac_wiring"
    if isinstance(value, (list, tuple)):
        require(value, f"{path} requires at least one inverter cable")
        return tuple(_inverter_cable(item, f"{path}[{i}]") for i, item in enumerate(value))
    cable = _object(value, path)
    if "loss_fraction" in cable:
        return _record(domain.ACLossTarget, cable, path)
    return _record(domain.CableSpec, cable, path, material="copper")


def _losses(raw, family="fixed_ground"):
    params = {k: v for k, v in raw.items() if k not in DC_KEYS}
    if "dc_wiring_mohm" in params:
        path = "losses.dc_wiring_mohm"
        items = _array(params["dc_wiring_mohm"], path)
        params["dc_wiring_mohm"] = tuple(_record(domain.SubarrayResistanceSpec, item, f"{path}[{i}]")
                                        for i, item in enumerate(items))
    if "ac_wiring" in params:
        params["ac_wiring"] = _ac_wiring(params["ac_wiring"])
    if "transformers" in params:
        path = "losses.transformers"
        stages = _object(params["transformers"], path, {"mv", "hv"})
        params["transformers"] = _record(domain.Transformers, {k: _transformer(v, k) for k, v in stages.items()}, path)
    default_uc = 29.0 if family == "fixed_ground" else 20.0
    return _record(domain.PhysicalLossSpec, params, "losses", u_const=default_uc)


def component_reference(value, kind, path, *, source_id=None):
    """Keep the selected document identity separate from per-OND study limits."""
    params = {}
    if isinstance(value, dict):
        selectors = {"path", "file", "model"}
        allowed = selectors | (set(_CURRENTS) if kind == "OND" else set())
        if "path" in value and "model" in value:  # A catalog entry also carries preview ratings.
            allowed.update(("name", "source", "kind", "manufacturer", "rated_power_w", "rated_power_kw",
                            "voc_v", "isc_a", "vmp_v", "imp_a", "vmin_mppt_v", "vmax_mppt_v", "mppt_count",
                            "vmax_abs_v", "batt_technol", "nominal_voltage_v", "capacity_ah", "energy_kwh"))
        _object(value, path, allowed)
        require(not ("path" in value and "file" in value), f"{path}: choose path or file")
        params = {k: value[k] for k in _CURRENTS if k in value}
        value = value.get("path", value.get("file", value.get("model")))
    require(type(value) is str and value.strip(), f"{path} requires a file or model")
    return _record(domain.ComponentRef, params, path, kind=kind, source_id=source_id or value)


def _with_limits(ref, supplied, path):
    limits = {}
    for field in _CURRENTS:
        value = getattr(supplied, field)
        if value is not None:
            require(getattr(ref, field) in (None, value), f"{path}: conflicting {field}")
            limits[field] = value
    return replace(ref, **limits) if limits else ref


def _subarray(item, i, data, references):
    path = f"subarrays[{i}]"
    raw = _object(item, path)
    for key, kind in (("module", "PAN"), ("inverter", "OND")):
        ref = component_reference(raw.get(key, data.get(key)), kind, path + "." + key)
        if references:
            bound = references.get((kind, ref.source_id))
            require(bound is not None, f"{path}.{key}: unknown {kind} source")
            ref = _with_limits(bound, ref, path + "." + key)
        raw[key] = ref
    if "bifacial" in raw:
        raw["bifacial"] = _bifacial(raw["bifacial"], path + ".bifacial")
    raw["wiring"] = parse_wiring(raw.get("wiring", {}), path + ".wiring", raw.pop("target_kwp", None))
    return _record(domain.SubarraySpec, raw, path)


def _storage_fields(value):
    raw = _object(value, "storage")
    if "power_kw" in raw:
        power = finite_number(raw.pop("power_kw"))
        require(power > 0, "storage.power_kw must be positive")
        for key in ("max_charge_kw", "max_discharge_kw"):
            limit = raw.get(key, power)
            require(type(limit) in (int, float) and limit == power,
                    "storage.power_kw conflicts with max_charge_kw/max_discharge_kw")
            raw[key] = power
    return raw


def _outage(value, index):
    path = f"storage.unavailability_periods[{index}]"
    raw = _object(value, path, {"start_hour", "date_beg", "start", "duration_hours"})
    selectors = [key for key in ("start_hour", "date_beg", "start") if key in raw]
    require(len(selectors) == 1, f"{path} requires exactly one start selector")
    duration = raw.get("duration_hours")
    valid_duration = ((type(duration) is int and 1 <= duration <= 8760)
                      or (type(duration) is float and math.isfinite(duration)
                          and duration.is_integer() and 1 <= duration <= 8760))
    require(valid_duration,
            f"{path}.duration_hours must be a positive whole number in 1..8760")
    duration = int(duration)
    selector = selectors[0]
    if selector == "start_hour":
        start_hour = raw[selector]
        require(type(start_hour) is int and 0 <= start_hour < 8760,
                f"{path}.start_hour must be an integer in 0..8759")
    else:
        text = raw[selector]
        require(type(text) is str, f"{path}.{selector} must be a date-time string")
        parsed = None
        for pattern in ("%m-%d %H:%M", "%Y-%m-%d %H:%M", "%d/%m/%y %H:%M"):
            try:
                candidate = datetime.strptime(text, pattern)
            except ValueError:
                continue
            if candidate.strftime(pattern) != text:
                continue
            try:
                parsed = datetime.combine(date(2001, candidate.month, candidate.day), candidate.time())
            except ValueError:
                parsed = None
            if parsed is not None:
                break
        require(parsed is not None and parsed.minute == 0 and parsed.second == 0,
                f"{path}.{selector} must use MM-DD HH:00, YYYY-MM-DD HH:00, or DD/MM/YY HH:00")
        start_hour = (parsed.date().timetuple().tm_yday - 1) * 24 + parsed.hour
    require(start_hour + duration <= 8760, f"{path}: start_hour + duration_hours exceeds 8760")
    return domain.GridOutage(start_hour, duration)


def _storage(value, references) -> domain.StorageSpec:
    raw = _storage_fields(value)
    if "unavailability_periods" in raw:
        periods = raw["unavailability_periods"]
        require(type(periods) is list, "storage.unavailability_periods must be a list")
        raw["unavailability_periods"] = tuple(_outage(item, i) for i, item in enumerate(periods))
    if raw.get("battery") is not None:
        ref = component_reference(raw["battery"], "BTR", "storage.battery")
        if any(kind == "BTR" for kind, _ in references):
            ref = references.get(("BTR", ref.source_id))
            require(ref is not None, "storage.battery: unknown BTR source")
        raw["battery"] = ref
    return _record(domain.StorageSpec, raw, "storage")


def _planes(data, geometry):
    raw = data.get("geometry", [{} for _ in geometry])
    return [raw] if isinstance(raw, dict) else _array(raw, "geometry")


def parse_features(data: dict[str, object], *, geometry: tuple[domain.GeometrySpec, ...],
                   references: tuple[domain.ComponentRef, ...]) -> domain.DesignFeatures | None:
    planes = _planes(data, geometry)
    valid = MOUNT_KEYS | {field.name for field in fields(domain.GeometrySpec)}
    for index, plane in enumerate(planes):
        _object(plane, f"geometry[{index}]", valid)
    loss_keys = DC_KEYS | {field.name for field in fields(domain.PhysicalLossSpec)}
    losses = _object(data.get("losses", {}), "losses", loss_keys)
    if not (data.keys() & {"obstacles", "horizon", "bifacial", "subarrays", "storage"} or losses.keys() - DC_KEYS
            or any(MOUNT_KEYS.intersection(plane) for plane in planes)):
        return None
    refs = {}
    for ref in references:
        key = ref.kind, ref.source_id
        refs[key] = _with_limits(refs[key], ref, ref.source_id) if key in refs else ref
    family = data.get("family", "fixed_ground")
    mounts = tuple(_mount(plane, raw, family)
                   for plane, raw in zip(geometry, planes, strict=True))
    obstacles = tuple(_obstacle(v, i) for i, v in enumerate(_array(data.get("obstacles", []), "obstacles")))
    horizon = _horizon(data["horizon"]) if "horizon" in data else None
    bifacial = _bifacial(data["bifacial"], "bifacial") if "bifacial" in data else None
    arrays = tuple(_subarray(v, i, data, refs) for i, v in enumerate(_array(data.get("subarrays", []), "subarrays")))
    storage = _storage(data["storage"], refs) if "storage" in data else None
    features = domain.DesignFeatures(mounts, obstacles, horizon, bifacial, arrays, _losses(losses, family),
                                     storage=storage)
    _check_bifacial_inputs(features)
    return features


def _check_bifacial_inputs(features):
    overrides = {a.plane_id: [] for a in features.subarrays}
    for array in features.subarrays:
        overrides[array.plane_id].append(array.bifacial or features.bifacial)
    for mount in features.mounts:
        for spec in overrides.get(mount.plane_id, (features.bifacial,)):
            if spec and spec.enabled:
                require(not mount.dome, f"geometry.{mount.plane_id}: dome cannot use 2D bifacial shading")
                require(spec.ground_albedo is not None or not isinstance(features.losses.albedo, tuple),
                        f"geometry.{mount.plane_id}: supply bifacial.ground_albedo with monthly losses.albedo")


def _origin_record(item):
    if isinstance(item, domain.InverterCableSpec):
        return dict(inverter_id=item.inverter_id, **asdict(item.cable), parallel_runs=item.parallel_runs)
    return asdict(item)


def _origin(path, value, supplied, source=None):
    text = value if type(value) is str else json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=_origin_record
    )
    if supplied:
        return domain.InputProvenance(path, text, "user_assumption", "user_input")
    return domain.InputProvenance(path, text, "system_default", source or "default_" + path.rsplit(".", 1)[-1])


def _properties(record, path, raw, *, default_overrides=None):
    identifiers = ("id", "plane_id") if isinstance(record, domain.PlaneMount) else ("id",)
    overrides = default_overrides or {}
    for member in fields(record):
        key = member.name
        value = getattr(record, key)
        if key in identifiers or isinstance(value, domain.ComponentRef):
            continue
        if key == "partition":
            key = "electrical_shading"
            supplied = "mode" in raw.get(key, {}) if raw is not None else value is not None
            yield _origin(path + "." + key + ".mode", "partition" if value else "linear", supplied)
        name = path + "." + key
        if isinstance(value, domain.Topology):
            yield _origin(name, f"{value.name} ({len(value.strings)} strings)", True)
        elif is_dataclass(value):
            child = raw.get(key, {}) if raw is not None else None
            yield from _properties(value, name, child)
        elif value is not None:
            default_value = overrides.get(key, member.default)
            supplied = key in raw if raw is not None else value != default_value
            yield _origin(name, value, supplied)
        elif isinstance(record, domain.PhysicalLossSpec):
            yield _origin(name, "off", False)
        elif isinstance(record, domain.BifacialSpec) and record.enabled:
            source = {"ground_albedo": "losses.albedo", "bifaciality_factor": "PAN",
                      "height_above_ground_m": "mounting"}[key]
            yield _origin(name, "inherited", False, source)


def feature_origins(features, data=None, *, family=None):
    """Use key presence for JSON inputs and declared defaults for typed inputs."""
    has_data = data is not None
    planes = _planes(data, features.mounts) if has_data else [None] * len(features.mounts)
    data = data or {}
    eff_family = family or data.get("family", "fixed_ground")
    for mount, raw in zip(features.mounts, planes, strict=True):
        yield from _properties(mount, "geometry." + mount.plane_id, raw)
    for i, obstacle in enumerate(features.obstacles):
        raw = data["obstacles"][i] if "obstacles" in data else None
        path = "obstacles." + obstacle.id
        yield _origin(path + ".kind", type(obstacle).__name__.lower(), True)
        yield from _properties(obstacle, path, raw)
    horizon = data.get("horizon", {})
    if isinstance(features.horizon, domain.HorizonDEM):
        yield _origin("horizon.name", horizon.get("name", "Custom Horizon"), "name" in horizon)
        yield from _properties(features.horizon, "horizon.dem", horizon.get("dem"))
    elif features.horizon:
        yield from _properties(features.horizon, "horizon", data.get("horizon"))
    else:
        yield _origin("horizon.enabled", False, "enabled" in horizon)
    if features.bifacial:
        yield from _properties(features.bifacial, "bifacial", data.get("bifacial"))
    else:
        yield _origin("bifacial.enabled", False, False)
    for i, array in enumerate(features.subarrays):
        raw = data["subarrays"][i] if "subarrays" in data else None
        if raw is not None and "target_kwp" in raw:
            raw = dict(raw, wiring=dict(raw.get("wiring", {}), target_kwp=raw["target_kwp"]))
        yield from _properties(array, "subarrays." + array.id, raw)
    if features.storage:
        raw = _storage_fields(data["storage"]) if "storage" in data else None
        battery = features.storage.battery
        yield _origin("storage.battery", battery.source_id if battery else "auto-LFP", battery is not None)
        yield from _properties(features.storage, "storage", raw)
    raw_losses = data.get("losses", {}) if has_data else None
    default_uc = 29.0 if eff_family == "fixed_ground" else 20.0
    yield from _properties(features.losses, "losses", raw_losses, default_overrides={"u_const": default_uc})

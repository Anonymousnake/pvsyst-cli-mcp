"""Resolve typed physical loss inputs into native-ready effect records."""

from collections import defaultdict
from math import isfinite, sqrt

from .. import domain
from ..domain import NativeComponentSnapshot


_RESISTIVITY = {"copper": 0.0175, "aluminium": 0.028264}


def _number(component, *names, default=None):
    if component is None:
        return default
    for name in names:
        value = _field_value(component, name)
        if value is not None:
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = None
            if value is not None and isfinite(value):
                return value
        attributes = {
            "INomAC": ("operating_current_a",), "IscMax": ("short_circuit_current_a",),
            "PNomConv": ("nominal_power_kw", "nominal_power_w", "rated_power_kw"),
            "PMaxOUT": ("rated_power_kw", "rated_power_w", "nominal_power_kw"),
            "Pnom": ("rated_power_w", "rated_power_kw", "nominal_power_kw"),
            "Pmax": ("rated_power_w", "rated_power_kw", "pmax_w"),
            "Pmpp": ("rated_power_w", "rated_power_kw", "pmpp_w"),
        }.get(name, (name, name.lower()))
        value = next((component[key] for key in attributes
                      if isinstance(component, dict) and key in component), None)
        if value is None:
            value = next((getattr(component, key, None) for key in attributes
                          if hasattr(component, key)), None)
        try:
            if value is not None and isfinite(float(value)):
                return float(value)
        except (TypeError, ValueError):
            pass
    return default


def _field_value(snapshot, key):
    if type(snapshot) is NativeComponentSnapshot:
        fields = defaultdict(list)
        for field in snapshot.fields:
            fields[field.key.casefold()].append(field.raw.strip())
        raw = next(iter(fields.get(key.casefold(), ())), None)
        if raw is not None:
            if key == "MonoTri":
                token = raw.casefold()
                if token == "tri":
                    return 3
                if token == "mono":
                    return 1
            try:
                return float(raw)
            except (TypeError, ValueError):
                return raw
    values = snapshot if isinstance(snapshot, dict) else None
    if values is not None and key in values:
        value = values[key]
    else:
        value = getattr(snapshot, key, None)
    if key == "MonoTri" and isinstance(value, str):
        token = value.strip().casefold()
        if token == "tri":
            return 3
        if token == "mono":
            return 1
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
    return value


def _components(components, kind):
    if isinstance(components, dict):
        if components.get("kind"):
            return (components,) if components.get("kind") == kind else ()
        values = components.get(kind) or components.get(kind.upper()) or ()
        return tuple(values) if isinstance(values, (tuple, list)) else (values,)
    return tuple(item for item in components if getattr(item, "kind", None) == kind
                 or isinstance(item, dict) and item.get("kind") == kind)


def _component(components, kind):
    return next(iter(_components(components, kind)), None)


def _component_model(component):
    if isinstance(component, dict):
        return component.get("model")
    return getattr(component, "model", None)


def _by_model(components, kind, model):
    items = _components(components, kind)
    match = next((item for item in items if _component_model(item) == model), None)
    return match if match is not None or len(items) != 1 else items[0]


def _attribute_number(component, keys):
    for key in keys:
        value = component.get(key) if isinstance(component, dict) else getattr(component, key, None)
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if isfinite(value):
            return value
    return None


def _power_kw(component, native_key=None):
    if native_key == "PNom":
        value = _field_value(component, native_key)
        if value is not None and not isinstance(value, str):
            return float(value) / 1000
        value = _attribute_number(component, ("nominal_power_w", "rated_power_w", "pmax_w", "pmpp_w"))
        if value is not None:
            return value / 1000
        value = _attribute_number(component, ("nominal_power_kw", "rated_power_kw"))
        if value is not None:
            return value
        return 0
    if native_key:
        value = _field_value(component, native_key)
        if value is not None and not isinstance(value, str):
            return float(value)
    value = _attribute_number(component, ("nominal_power_kw", "rated_power_kw"))
    if value is not None:
        return value
    value = _attribute_number(component, ("nominal_power_w", "rated_power_w"))
    if value is not None:
        return value / 1000
    value = _number(component, "PNomConv", "PMaxOUT", "Pnom", "Pmax", "Pmpp", default=0) or 0
    return value / 1000


def _stc_power(design, topology, components):
    total = sum(item.module_count * _power_kw(_by_model(components, "PAN", item.module_model), "PNom")
                for item in topology.strings
                if _by_model(components, "PAN", item.module_model) is not None)
    if total > 0:
        return total
    return float(getattr(design, "target_kwp", None) or 0)


def _ac_power(inverters, components, fallback):
    values = [_power_kw(_by_model(components, "OND", item.model), "PNomConv")
              for item in inverters]
    values = [value for value in values if value > 0]
    return sum(values) if values else fallback


def _array_owners(topology, features):
    if not features or not features.subarrays:
        result = {}
        for item in topology.strings:
            result.setdefault(item.inverter_id, set()).add(item.plane_id)
        return {key: tuple(sorted(value)) for key, value in result.items()}
    result = {item.inverter_id: set() for item in topology.strings}
    for array in features.subarrays:
        inverter_ids = {item.inverter_id for item in topology.strings if item.plane_id == array.plane_id}
        if array.wiring.topology:
            inverter_ids = {item.inverter_id for item in array.wiring.topology.strings}
        for inverter_id in inverter_ids:
            result.setdefault(inverter_id, set()).add(array.id)
    return {key: tuple(sorted(value)) for key, value in result.items()}


def _equivalent_cable(target, inverter, components, owners=None):
    section = 50
    resistivity = _RESISTIVITY["copper"]
    ond = _by_model(components, "OND", inverter.model)
    power_kw = _power_kw(ond, "PNomConv") if ond is not None else 0
    voltage = _number(ond, "VOutConv", "VOutAC", default=400) or 400
    phases = _number(ond, "MonoTri", default=3) or 3
    factor = 3 if phases >= 3 else 2
    current = _number(ond, "INomAC", default=None)
    if current is None and power_kw > 0:
        current = power_kw * 1000 / (sqrt(3) * voltage if factor == 3 else voltage)
    if not current or power_kw <= 0:
        power_kw, current = 1.0, 1.0
    resistance = target.loss_fraction * power_kw * 1000 / (factor * current ** 2)
    length = max(0.1, round(resistance * section / resistivity, 1))
    actual = resistivity * length / section * factor * current ** 2 / (power_kw * 1000)
    cable = domain.CableSpec(length, "copper", section)
    return cable, power_kw, resistivity, 20.0, actual


def _transformer(spec, stage, stc, ac_power):
    count = spec.count
    reference = stc / count
    nominal = spec.nominal_power_kva
    if spec.iron_loss_kw is not None:
        iron = spec.iron_loss_kw
        copper = spec.copper_loss_kw
        iron_fraction = iron / reference
        copper_fraction = copper * reference / nominal ** 2
        basis = ac_power / count if stage == "mv" and ac_power > 0 else reference
        main_iron = iron / basis if stage == "mv" else None
        main_copper = copper * basis / nominal ** 2 if stage == "mv" else None
        return domain.ResolvedTransformer(
            stage, nominal, count * nominal, stc, iron * count, iron_fraction, copper_fraction,
            main_iron, main_copper, iron_loss_kw=iron, copper_loss_kw=copper,
        )
    main_iron = spec.iron_loss_fraction
    main_copper = spec.copper_loss_fraction
    if stage == "hv":
        iron = stc * main_iron
        copper = main_copper * nominal ** 2 / stc
        iron_fraction = iron / reference
        copper_fraction = copper * reference / nominal ** 2
        return domain.ResolvedTransformer(
            stage, nominal, stc, stc, iron * count, iron_fraction, copper_fraction,
            iron_loss_kw=iron, copper_loss_kw=copper,
        )
    iron_total = ac_power * main_iron
    return domain.ResolvedTransformer(
        stage, nominal, ac_power, stc, iron_total, iron_total / stc,
        main_copper * stc / ac_power if ac_power else main_copper,
        main_iron_loss_fraction=main_iron, main_copper_loss_fraction=main_copper,
    )


def _resolved_cables(wiring, owners, inverters, components):
    if wiring is None or isinstance(wiring, domain.ACLossTarget) and wiring.loss_fraction == 0:
        return
    if isinstance(wiring, tuple):
        by_id = {spec.inverter_id: spec for spec in wiring}
        missing = owners.keys() - by_id.keys()
        unknown = by_id.keys() - owners.keys()
        if missing or unknown:
            raise ValueError(f"AC wiring inverter IDs: missing {sorted(missing)}, unknown {sorted(unknown)}")
    for inverter in inverters:
        key = inverter.inverter_id
        if isinstance(wiring, tuple):
            spec = by_id[key]
            yield domain.ResolvedCable(key, owners[key], spec.cable, parallel_runs=spec.parallel_runs)
        elif isinstance(wiring, domain.CableSpec):
            yield domain.ResolvedCable(key, owners[key], wiring)
        else:
            cable, power, resistivity, temperature, actual = _equivalent_cable(wiring, inverter, components)
            yield domain.ResolvedCable(key, owners[key], cable, reference_power_kw=power,
                                       resistivity_ohm_mm2_m=resistivity, reference_temperature_c=temperature,
                                       actual_loss_fraction=actual)


def resolve_effects(design, *, components, topology, inverters) -> domain.ResolvedEffects:
    features = getattr(design, "features", None)
    losses = features.losses if features else domain.PhysicalLossSpec()
    owners = _array_owners(topology, features)
    cables = tuple(_resolved_cables(losses.ac_wiring, owners, inverters, components))
    transformers = []
    if losses.transformers:
        stc = _stc_power(design, topology, components) or 1.0
        ac_power = _ac_power(inverters, components, stc)
        transformers.append(_transformer(losses.transformers.mv, "mv", stc, ac_power))
        if losses.transformers.hv:
            transformers.append(_transformer(losses.transformers.hv, "hv", stc, ac_power))
    return domain.ResolvedEffects(losses, cables, tuple(transformers))


def _loss_variables(effects):
    variables = []
    losses = getattr(effects, "losses", None)
    if losses and losses.soiling is not None:
        variables.extend(("GlobSlg", "SlgLoss"))
    if effects:
        if effects.cables:
            variables.append("EACOhmL")
        for transformer in effects.transformers:
            variables.append("EMVTrfL" if transformer.stage == "mv" else "EHVTrfL")
        if losses and losses.transformers:
            if losses.transformers.mv.cable:
                variables.append("EMVOhmL")
            if losses.transformers.hv and losses.transformers.hv.cable:
                variables.append("EHVOhmL")
    return variables


def _storage_variables(storage):
    if storage is None:
        return ()
    battery = ("EBatCh", "EBatDis", "SOC_End", "CL_Chrg", "CL_InvB")
    return battery + (("E_User", "EFrGrid", "EDirUse", "E_Miss") if storage.has_load else ())


def required_variables(plant, *, mapped_wind, export_limit_kw) -> tuple[domain.Variable, ...]:
    storage = getattr(plant, "storage", None)
    variables = ["E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc"]
    if storage is None and export_limit_kw is not None:
        variables.append("EGrdLim")
    if mapped_wind:
        variables.append("WindVel")
    mounts = getattr(plant, "mounts", ())
    if getattr(plant, "obstacles", ()) or getattr(plant, "tables", ()):
        variables.append("GlobShd")
    if any(getattr(mount, "partition", None) for mount in mounts):
        variables.append("ShdElec")
    if getattr(plant, "horizon", None) is not None:
        variables.append("GlobHrz")
    if any(getattr(mount, "tracking", None) for mount in mounts):
        variables.extend(("PhiAng", "PlTilt"))
    if getattr(plant, "bifacial", ()):
        variables.append("GlobBak")
    variables.extend(_loss_variables(getattr(plant, "effects", None)))
    variables.extend(_storage_variables(storage))
    return tuple(dict.fromkeys(variables))

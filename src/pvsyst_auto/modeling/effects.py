"""Resolve typed physical loss inputs into native-ready effect records."""

from math import isfinite, sqrt

from .. import domain


_RESISTIVITY = {"copper": 0.0175, "aluminium": 0.028264}


def _number(component, *names, default=None):
    if component is None:
        return default
    for name in names:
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
        if value is not None and isfinite(value):
            return value
    return default


def _component(components, kind):
    if isinstance(components, dict):
        return components.get(kind) or components.get(kind.upper())
    return next((item for item in components if getattr(item, "kind", None) == kind), None)


def _power_kw(component):
    for key in ("nominal_power_kw", "rated_power_kw"):
        value = component.get(key) if isinstance(component, dict) else getattr(component, key, None)
        if value is not None and isfinite(value):
            return value
    for key in ("nominal_power_w", "rated_power_w"):
        value = component.get(key) if isinstance(component, dict) else getattr(component, key, None)
        if value is not None and isfinite(value):
            return value / 1000
    value = _number(component, "PNomConv", "PMaxOUT", "Pnom", "Pmax", "Pmpp", default=0) or 0
    return value / 1000


def _stc_power(design, topology, pan):
    rating = _power_kw(pan) * 1000
    quantity = sum(item.module_count for item in topology.strings)
    if rating > 0 and quantity > 0:
        return rating * quantity / 1000
    return float(getattr(design, "target_kwp", None) or 0)


def _ac_power(inverters, ond, fallback):
    value = _power_kw(ond)
    values = [value for _ in inverters if value > 0]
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


def _equivalent_cable(target, inverters, ond, owners):
    section = 50
    resistivity = _RESISTIVITY["copper"]
    power_kw = _ac_power(inverters, ond, 0)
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


def resolve_effects(design, *, components, topology, inverters) -> domain.ResolvedEffects:
    features = getattr(design, "features", None)
    losses = features.losses if features else domain.PhysicalLossSpec()
    owners = _array_owners(topology, features)
    cables = []
    if losses.ac_wiring is not None and (not isinstance(losses.ac_wiring, domain.ACLossTarget)
                                         or losses.ac_wiring.loss_fraction > 0):
        ond = _component(components, "OND")
        if isinstance(losses.ac_wiring, domain.CableSpec):
            cable = losses.ac_wiring
            reference = resistance = temperature = actual = None
        else:
            cable, reference, resistance, temperature, actual = _equivalent_cable(
                losses.ac_wiring, inverters, ond, owners)
        for inverter in inverters:
            cables.append(domain.ResolvedCable(inverter.inverter_id, owners.get(inverter.inverter_id, ()),
                                               cable, reference, resistance, temperature, actual))
    transformers = []
    if losses.transformers:
        pan = _component(components, "PAN")
        ond = _component(components, "OND")
        stc = _stc_power(design, topology, pan) or 1.0
        ac_power = _ac_power(inverters, ond, stc)
        transformers.append(_transformer(losses.transformers.mv, "mv", stc, ac_power))
        if losses.transformers.hv:
            transformers.append(_transformer(losses.transformers.hv, "hv", stc, ac_power))
    return domain.ResolvedEffects(losses, tuple(cables), tuple(transformers))


def required_variables(plant, *, mapped_wind, export_limit_kw) -> tuple[domain.Variable, ...]:
    variables = ["E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc"]
    if export_limit_kw is not None:
        variables.append("EGrdLim")
    if mapped_wind:
        variables.append("WindVel")
    mounts = getattr(plant, "mounts", ())
    if getattr(plant, "obstacles", ()):
        variables.append("GlobShd")
    if any(getattr(mount, "partition", None) for mount in mounts):
        variables.append("ShdElec")
    if getattr(plant, "horizon", None) is not None:
        variables.append("GlobHrz")
    if any(getattr(mount, "tracking", None) for mount in mounts):
        variables.extend(("PhiAng", "PlTilt"))
    if getattr(plant, "bifacial", ()):
        variables.append("GlobBak")
    effects = getattr(plant, "effects", None)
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
    return tuple(dict.fromkeys(variables))

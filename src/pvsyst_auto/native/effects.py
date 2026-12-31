"""Serialize and verify physical effects at the native text boundary."""

from .. import domain


def _months(value):
    return value if isinstance(value, tuple) else (value,) * 12


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str):
        return value
    return "\n".join(map(str, value))


def _cable_lines(cable):
    material = cable.material.title()
    return (
        "CableDefinition=Start",
        "CustomResistance=False",
        f"Length={cable.length_m:g} m",
        "CableType=Start",
        f"Material={material}",
        f"StdCrossSect=ISO60228_{cable.section_mm2}",
        "CableType=End",
        "CableDefinition=End",
    )


def project_albedo(effects) -> str:
    values = _months(effects.losses.albedo)
    return "Albedo=" + "".join(f"{value:.3f}," for value in values)


def _soiling(losses):
    value = losses.soiling
    if value is None:
        return ()
    if isinstance(value, tuple):
        return (
            "Soiling=Soiling",
            "IsYearly=False",
            "IsMonthly=True",
            "IsFromFile=False",
            "YearlyValue=0.000",
            "MonthlyValue=" + "".join(f"{item:.3f}," for item in value),
            "EndTags",
        )
    return (
        "Soiling=Soiling",
        "IsYearly=True",
        "IsMonthly=False",
        "IsFromFile=False",
        f"YearlyValue={value:.3f}",
        "EndTags",
    )


def _transformer_main(effects):
    losses = effects.losses
    if not losses.transformers:
        return ("MVNbTransfos=1",)
    mv = losses.transformers.mv
    rows = [f"VOutTransfo={mv.output_voltage_kv * 1000:g}"]
    if mv.cable:
        rows.extend((f"MVWireNoSect={domain.ISO60228_SECTIONS[mv.cable.section_mm2]}",
                     f"MVWireLength={mv.cable.length_m:.1f}", f"MVWireMetal={mv.cable.material.title()}"))
    rows.append(f"MVNbTransfos={mv.count}")
    resolved = next((item for item in effects.transformers if item.stage == "mv"), None)
    if resolved:
        iron_fraction = (resolved.main_iron_loss_fraction
                         if resolved.main_iron_loss_fraction is not None else resolved.stc_iron_loss_fraction)
        copper_fraction = (resolved.main_copper_loss_fraction
                           if resolved.main_copper_loss_fraction is not None else resolved.stc_copper_loss_fraction)
        rows.extend((f"TrfIronLossFrac={iron_fraction:.5f}",
                     f"TrfResLossFrac={copper_fraction:.5f}"))
        if resolved.iron_loss_kw is not None:
            rows.extend((f"MVTrfDSNomPower={resolved.nominal_power_kva:g}",
                         f"MVTrfDSIronLoss={resolved.iron_loss_kw:g}",
                         f"MVTrfDSCopperLoss={resolved.copper_loss_kw:g}"))
    elif mv.iron_loss_fraction is not None:
        rows.extend((f"TrfIronLossFrac={mv.iron_loss_fraction:.5f}",
                     f"TrfResLossFrac={mv.copper_loss_fraction:.5f}"))
    if losses.transformers.hv:
        hv = losses.transformers.hv
        resolved_hv = next((item for item in effects.transformers if item.stage == "hv"), None)
        rows.extend((f"VOutHVTransfo={hv.output_voltage_kv * 1000:g}",))
        if resolved_hv and resolved_hv.iron_loss_kw is not None:
            rows.extend((f"HVTrfDSNomPower={resolved_hv.nominal_power_kva:g}",
                         f"HVTrfDSIronLoss={resolved_hv.iron_loss_kw:g}",
                         f"HVTrfDSCopperLoss={resolved_hv.copper_loss_kw:g}"))
        if hv.cable:
            rows.extend((f"HVWireNoSect={domain.ISO60228_SECTIONS[hv.cable.section_mm2]}",
                         f"HVWireLength={hv.cable.length_m:.1f}", f"HVWireMetal={hv.cable.material.title()}"))
    return tuple(rows)


def main_fields(effects, *, flags, flags2) -> tuple[str, ...]:
    losses = effects.losses
    precision = ".3f" if losses.u_wind is not None else ".1f"
    rows = [f"Flags={flags}", f"Flags2={flags2}", f"UFactor={losses.u_const:{precision}}"]
    if losses.u_wind is not None:
        rows.append(f"UVFactor={losses.u_wind:.3f}")
    cable = effects.cables[0].cable if effects.cables else None
    if cable is None:
        rows.extend(("ACWireNoSect=0", "ACWireLength=0.0", "ACWireMetal=Copper"))
    else:
        rows.extend((f"ACWireNoSect={domain.ISO60228_SECTIONS[cable.section_mm2]}",
                     f"ACWireLength={cable.length_m:.1f}", f"ACWireMetal={cable.material.title()}"))
    rows.extend(_soiling(losses))
    rows.extend(_transformer_main(effects))
    return tuple(rows)


def subarray_fields(effects, array_id) -> tuple[str, ...]:
    losses = effects.losses
    quality = losses.module_quality_loss * 100
    rows = (
        f"PQualityModU={quality:.2f}",
        f"PQualityModI={quality:.2f}",
        f"PQualityModP={quality:.2f}",
        f"LIDLoss={losses.lid_loss * 100:.2f}",
        "ACWireNoSect=0",
        "ACWireLength=0.0",
    )
    for cable in effects.cables:
        if array_id in cable.array_ids:
            rows = rows[:-2] + (
                f"ACWireNoSect={domain.ISO60228_SECTIONS[cable.cable.section_mm2]}",
                f"ACWireLength={cable.cable.length_m:.1f}",
                f"ACWireMetal={cable.cable.material.title()}",
            )
            break
    return rows


def inverter_cable(effects, inverter_id) -> tuple[str, ...]:
    cable = next((item for item in effects.cables if item.inverter_id == inverter_id), None)
    return () if cable is None else _cable_lines(cable.cable)


def _node_fields(item, spec):
    rows = []
    if item.stage == "mv" and spec.count > 1:
        rows.append(f"NTransformers={spec.count}")
    rows.extend((
        f"OutputVoltage={spec.output_voltage_kv:g} kV",
        f"STCRefPower={item.stc_ref_power_kw:.5f}",
        f"STCIronLossFrac={item.stc_iron_loss_fraction:.5f}",
        f"STCIronLoss={item.stc_iron_loss_kw:.5f}",
        f"STCCopperLossFrac={item.stc_copper_loss_fraction:.5f}",
    ))
    if item.iron_loss_kw is not None:
        rows.extend((f"DSNomPower={item.nominal_power_kva:.5f}",
                     f"DSIronLoss={item.iron_loss_kw:.5f}",
                     f"DSCopperLoss={item.copper_loss_kw:.5f}"))
    rows.append(f"NightDisconnect={spec.night_disconnect}")
    rows.append(f"IsHVTransformer={item.stage == 'hv'}")
    return tuple(rows)


def _wrap_one(item, spec, children):
    rows = ["TransformerNode Start;"]
    if spec.cable:
        rows.extend(_cable_lines(spec.cable))
    rows.append("Children=Start")
    rows.extend(children)
    rows.extend(("Children=End", *_node_fields(item, spec), "TransformerNode End;"))
    return tuple(rows)


def wrap_transformers(effects, inverter_nodes) -> tuple[str, ...]:
    if not effects.transformers:
        return tuple(inverter_nodes)
    specs = {"mv": effects.losses.transformers.mv, "hv": effects.losses.transformers.hv}
    children = tuple(inverter_nodes)
    for item in effects.transformers:
        if item.stage == "hv" and specs["hv"] is not None:
            children = _wrap_one(item, specs["hv"], children)
        elif item.stage == "mv":
            children = _wrap_one(item, specs["mv"], children)
    return children


def _array_text(arrays, array_id):
    if isinstance(arrays, dict):
        return _text(arrays.get(array_id, ()))
    for item in arrays:
        if isinstance(item, tuple) and len(item) == 2 and item[0] == array_id:
            return _text(item[1])
    return _text(arrays)


def verify_effects(expected, *, project, main, arrays, circuit) -> None:
    domain.require(type(expected) is domain.ResolvedEffects, "expected resolved effects")
    domain.require(project_albedo(expected) in _text(project), "albedo readback mismatch")
    main_text = _text(main)
    for row in main_fields(expected, flags=_field(main_text, "Flags", "$"), flags2=_field(main_text, "Flags2", "$")):
        domain.require(row in main_text, "physical effect readback mismatch")
    array_ids = list(_array_ids(expected))
    if isinstance(arrays, dict):
        array_ids.extend(arrays)
    for array_id in dict.fromkeys(array_ids):
        text = _array_text(arrays, array_id)
        for row in subarray_fields(expected, array_id):
            domain.require(row in text, "subarray effect readback mismatch")
    for cable in expected.cables:
        domain.require("StdCrossSect=ISO60228_" + str(cable.cable.section_mm2) in
                       _text(circuit), "cable readback mismatch")
    if expected.transformers:
        circuit_text = _text(circuit)
        for row in wrap_transformers(expected, ()):
            if row.startswith(("TransformerNode", "NTransformers", "OutputVoltage", "STC",
                               "DS", "NightDisconnect", "IsHVTransformer")):
                domain.require(row in circuit_text, "transformer readback mismatch")


def _field(text, name, default):
    prefix = name + "="
    return next((line[len(prefix):].strip() for line in text.splitlines() if line.startswith(prefix)), default)


def _array_ids(expected):
    return tuple(dict.fromkeys(array_id for cable in expected.cables for array_id in cable.array_ids))

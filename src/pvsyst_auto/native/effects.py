"""Serialize and verify physical effects at the native text boundary."""

from decimal import Decimal, InvalidOperation

from .. import domain


_FLAG_MASK = 0x206C0000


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
    combined = _effect_flags(effects, flags)
    rows = [f"Flags=${combined:08X}", f"Flags2={flags2}", f"UFactor={losses.u_const:{precision}}"]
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
    _require_row(_text(project), project_albedo(expected), "albedo readback mismatch")
    main_text = _text(main)
    for row in main_fields(expected, flags=_field(main_text, "Flags", "$"), flags2=_field(main_text, "Flags2", "$")):
        if "=" in row:
            _require_row(main_text, row, "physical effect readback mismatch")
        else:
            domain.require(row in main_text, "physical effect readback mismatch")
    array_ids = list(_array_ids(expected))
    if isinstance(arrays, dict):
        array_ids.extend(arrays)
    for array_id in dict.fromkeys(array_ids):
        text = _array_text(arrays, array_id)
        for row in subarray_fields(expected, array_id):
            _require_row(text, row, "subarray effect readback mismatch")
    for cable in expected.cables:
        domain.require("StdCrossSect=ISO60228_" + str(cable.cable.section_mm2) in
                       _text(circuit), "cable readback mismatch")
    if expected.transformers:
        circuit_text = _text(circuit)
        for row in wrap_transformers(expected, ()):
            if row.startswith(("TransformerNode", "NTransformers", "OutputVoltage", "STC",
                               "DS", "NightDisconnect", "IsHVTransformer")):
                if "=" in row:
                    _require_row(circuit_text, row, "transformer readback mismatch")
                else:
                    domain.require(row in circuit_text, "transformer readback mismatch")


def _fields(text):
    fields = {}
    for line in text.splitlines():
        name, separator, value = line.partition("=")
        if separator:
            fields.setdefault(name.strip(), []).append(value.strip())
    return fields


def _field(text, name, default):
    values = _fields(text).get(name)
    return values[0] if values else default


def _effect_flags(effects, flags):
    token = str(flags).strip().removeprefix("$")
    try:
        combined = int(token, 16)
    except ValueError:
        combined = 0
    losses = effects.losses
    if effects.cables:
        combined |= 0x00200000
    if losses.transformers:
        combined |= 0x00400000
        if losses.transformers.mv.iron_loss_kw is not None:
            combined |= 0x00040000
        if losses.transformers.hv:
            combined |= 0x00080000
        if losses.transformers.mv.night_disconnect or (losses.transformers.hv and losses.transformers.hv.night_disconnect):
            combined |= 0x20000000
    return combined


def _flag_value(value):
    try:
        return int(str(value).strip().removeprefix("$"), 16)
    except ValueError:
        return None


def _numeric(value):
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def _values_match(expected, actual):
    expected_parts = [part for part in expected.split(",") if part != ""]
    actual_parts = [part for part in actual.split(",") if part != ""]
    if len(expected_parts) != len(actual_parts):
        return False
    for left, right in zip(expected_parts, actual_parts, strict=True):
        left_number, right_number = _numeric(left), _numeric(right)
        if left_number is None or right_number is None:
            left_token, _, left_unit = left.strip().partition(" ")
            right_token, _, right_unit = right.strip().partition(" ")
            if left_unit and left_unit == right_unit:
                left_number, right_number = _numeric(left_token), _numeric(right_token)
        if left_number is None or right_number is None:
            if left.strip() != right.strip():
                return False
        elif abs(left_number - right_number) > Decimal("0.0001"):
            return False
    return True


def _require_row(text, row, message):
    key, separator, expected = row.partition("=")
    domain.require(separator, message)
    actuals = _fields(text).get(key)
    domain.require(bool(actuals), message)
    if key == "Flags":
        expected_flags = _flag_value(expected)
        domain.require(expected_flags is not None and any(
            (actual_flags := _flag_value(actual)) is not None
            and actual_flags & _FLAG_MASK == expected_flags & _FLAG_MASK
            for actual in actuals
        ), message)
    else:
        domain.require(any(_values_match(expected, actual) for actual in actuals), message)


def _array_ids(expected):
    return tuple(dict.fromkeys(array_id for cable in expected.cables for array_id in cable.array_ids))

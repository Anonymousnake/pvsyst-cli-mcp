"""Evidence of physical responses in hourly or subhourly native PVsyst exports.

This audit does not reconcile energy accounts or certify model inputs. An observed
response means the named output moved in the export or in a caller-supplied control
comparison. The caller owns control provenance and the choice of effects to review.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import isclose, isfinite
from pathlib import Path

from pvsyst_auto.results import IRRAD_UNIT_KIND, RegularResultCsv, energy_unit_scale, iter_aligned_result_rows


# CSV identifiers and native SFI identifiers are distinct for the LV loss.
_EFFECT_COLUMNS = {
    "lv_cable": ("EACOhmL", "EOutInv"),
    "mv_cable": ("EMVOhmL", "EOutInv"),
    "mv_transformer": ("EMVTrfL", "EOutInv", "E_Grid"),
    "hv_cable": ("EHVOhmL", "EOutInv"),
    "hv_transformer": ("EHVTrfL", "EOutInv", "E_Grid"),
    "near_shading": ("GlobShd", "GlobInc", "GlobHrz"),
    "electrical_shading": ("ShdElec", "GlobInc", "GlobHrz", "GlobShd"),
    "bifacial": ("GlobBak", "GlobInc"),
    "tracking": ("PhiAng", "GlobInc"),
    "backtracking": ("PhiAng", "GlobHor"),
    "soiling": ("SlgLoss", "GlobInc", "GlobSlg"),
    "grid_limit": ("EGrdLim", "EOutInv", "PGridLim", "E_Grid", "GlobHor"),
}
_IRRADIANCE = {"GlobHor", "GlobInc", "GlobEff", "GlobHrz", "GlobSlg", "GlobShd", "GlobBak", "SlgLoss"}
_CONTROLS = {"backtracking", "grid_limit"}
_ANGLE_TOLERANCE_DEG = 0.01
_SHADING_TOLERANCE_KW_M2 = 0.001
_GRID_TOLERANCE_KW = 0.1
_SOILING_PRINT_FLOOR_KW_M2 = 0.002
_TRANSFORMER_IRON_LOSS_FLOOR_KW = 0.01
_SAMPLE_COUNT = 3


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _flag(value):
    if type(value) is bool:
        return value
    return {"True": True, "False": False}.get(value) if isinstance(value, str) else None


def _positive(value):
    number = _number(value)
    return number > 0 if number is not None else None


def _soiling_config(settings):
    if settings is None:
        return {}
    if isinstance(settings, dict):
        if settings.get("mode") == "none":
            return {"configured": False}
        settings = settings.get("monthly_loss_pct", settings.get("yearly_loss_pct"))
    values = settings if isinstance(settings, (list, tuple)) else [settings] * 12
    percentages = [_number(value) for value in values]
    if len(percentages) != 12 or any(value is None or not 0 <= value <= 100 for value in percentages):
        return {}
    return {"configured": any(percentages), "monthly_loss_pct": percentages}


def _grid_config(settings):
    settings = _mapping(settings)
    if settings.get("mode") == "none":
        return {"configured": False}
    if settings.get("mode") != "constant":
        return {}
    return {"configured": True, "limit_kw": _number(settings.get("limit_kw")),
            "point": settings.get("point"), "separate_loss": _flag(settings.get("separate_loss"))}


def physical_effect_expectations(spec: dict | None = None, *, native: dict | None = None) -> dict:
    """Adapt a design/house spec and the body of pvsyst_get_variant_parameters.

    A positive setting identifies the feature to check. Missing or unsupported
    readback leaves the corresponding design expectation in place. Native values
    take precedence where they explicitly describe a setting. Review requested
    versus saved settings separately. Add control_csv_path to backtracking or
    grid_limit only after establishing a comparable feature-off control.
    """
    spec, native = _mapping(spec), _mapping(native)
    result = {}

    def record(effect, configured, source, **details):
        if configured is not None:
            result[effect] = {"configured": configured, "source": source,
                              **{name: value for name, value in details.items() if value is not None}}

    layout = _mapping(spec.get("ground_layout"))
    changes = _mapping(spec.get("changes"))
    scope = spec.get("scope")
    if scope == "ground_tracker":
        record("tracking", True, "spec.scope")
        record("backtracking", _flag(layout.get("backtracking", True)), "spec.ground_layout")
    elif scope in ("fixed_unshaded_grid", "ground_sheds", "ground_dome", "ground_east_west") or spec.get("house"):
        record("tracking", False, "spec geometry")
        record("backtracking", False, "spec geometry")
    if scope == "fixed_unshaded_grid":
        record("near_shading", False, "spec.scope")
    elif layout or spec.get("house"):
        record("near_shading", True, "spec geometry")
    mode = spec.get("shading_mode")
    if mode in ("module_layout", "linear"):
        record("electrical_shading", mode == "module_layout", "spec.shading_mode")
    layout_shading = layout.get("electrical_shading")
    if layout_shading in ("linear", "partition") or isinstance(layout_shading, dict):
        from pvsyst_auto.scene.partition import is_partition_shading_requested
        record("electrical_shading", is_partition_shading_requested(layout_shading), "spec.ground_layout.electrical_shading")
    record("bifacial", _flag(_mapping(spec.get("bifacial")).get("enabled")), "spec.bifacial")
    ac = _mapping(spec.get("ac_cabling") or changes.get("ac_cabling"))
    record("lv_cable", _positive(ac.get("length_m")), "spec.ac_cabling")
    for level in ("mv", "hv"):
        tx = _mapping(_mapping(spec.get("transformers") or changes.get("transformers")).get(level))
        if tx:
            record(f"{level}_transformer", True, f"spec.transformers.{level}",
                   iron_loss_kw=_number(tx.get("iron_loss_kw")), night_disconnect=_flag(tx.get("night_disconnect")))
            record(f"{level}_cable", _positive(_mapping(tx.get("cable")).get("length_m")),
                   f"spec.transformers.{level}.cable")

    for effect, settings, source, adapter in (
        ("soiling", spec.get("soiling", _mapping(spec.get("losses")).get("soiling", changes.get("soiling_updates"))), "spec.soiling", _soiling_config),
        ("grid_limit", spec.get("grid_limit", changes.get("grid_limit_updates")), "spec.grid_limit", _grid_config),
        ("soiling", _mapping(native.get("main_array")).get("soiling"), "native.main_array.soiling", _soiling_config),
        ("grid_limit", native.get("grid_limit"), "native.grid_limit", _grid_config),
    ):
        if config := adapter(settings):
            record(effect, source=source, **config)

    ac_mode = _mapping(native.get("ac_cabling")).get("mode")
    if ac_mode in ("active", "none"):
        record("lv_cable", ac_mode == "active", "native.ac_cabling")
    transformers = _mapping(native.get("transformers"))
    layers = transformers.get("layers")
    if isinstance(layers, list) and not transformers.get("issues"):
        for level in ("mv", "hv"):
            fields_list = [_mapping(_mapping(layer).get("fields")) for layer in layers]
            matching = [fields for fields in fields_list if _flag(fields.get("IsHVTransformer")) == (level == "hv")]
            if matching or all(_flag(fields.get("IsHVTransformer")) is not None for fields in fields_list):
                fields = matching[0] if len(matching) == 1 else {}
                record(f"{level}_transformer", bool(matching), f"native.transformers.{level}",
                       iron_loss_kw=_number(fields.get("STCIronLoss")), night_disconnect=_flag(fields.get("NightDisconnect")))
                if not matching:
                    record(f"{level}_cable", False, f"native.transformers.{level}")

    scene = _mapping(native.get("shading_scene"))
    if scene.get("mode") == "active":
        record("near_shading", True, "native.shading_scene")
    if _flag(_mapping(scene.get("module_layout")).get("configured")) is True:
        record("electrical_shading", True, "native.shading_scene.module_layout")
    orientations = native.get("orientations")
    orientations = [_mapping(value) for value in orientations] if isinstance(orientations, list) else []
    fields = [_mapping(orientation.get("values")) for orientation in orientations]
    if fields and all(isinstance(values.get("FieldType"), str) for values in fields):
        trackers = [values for values in fields if values["FieldType"].startswith(("Track", "UnlimTracking"))]
        record("tracking", bool(trackers), "native.orientations.FieldType")
        flags = [_flag(values.get("UsesBacktracking")) for values in trackers]
        if any(flags) or None not in flags:
            record("backtracking", any(flags), "native.orientations.UsesBacktracking")
        electrical = [_flag(values.get("UsesElectricalEffect")) for values in fields]
        if any(electrical):
            record("electrical_shading", True, "native.orientations.UsesElectricalEffect")
    enabled = [_flag(_mapping(orientation.get("bifacial")).get("enabled")) for orientation in orientations]
    if enabled and (any(enabled) or None not in enabled):
        record("bifacial", any(enabled), "native.orientations.bifacial")
    horizon = _mapping(native.get("horizon")).get("mode")
    if horizon not in ("none", "profile"):
        horizon = _mapping(spec.get("horizon")).get("mode")
    if horizon in ("none", "profile"):
        for effect in ("near_shading", "electrical_shading"):
            if effect in result or horizon == "profile":
                result.setdefault(effect, {})["horizon_enabled"] = horizon == "profile"
    return result


def _settings(expectations, effect):
    value = expectations.get(effect)
    return {"configured": value} if type(value) is bool else _mapping(value)


def physical_effect_sfi_variables(expectations: dict, *, existing: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Append deduplicated native var IDs for enabled or explicitly listed effects.

    Preserve the workflow's original variables. For grid/backtracking controls,
    use the same SFI in both runs. PVsyst may omit inapplicable variables.
    """
    variables = list(existing)
    for effect, columns in _EFFECT_COLUMNS.items():
        if effect in expectations and _settings(expectations, effect).get("configured") is not False:
            variables.extend("viEAcOhmL" if column == "EACOhmL" else "vi" + column for column in columns)
    return tuple(dict.fromkeys(variables))


def _unit_scale(column, unit, dt_hours):
    if column == "PhiAng":
        return 1.0 if unit in ("°", "deg") else None
    if column in _IRRADIANCE:
        scale, is_power = IRRAD_UNIT_KIND.get(unit, (0.0, False))
    else:
        scale, is_power = energy_unit_scale(unit)
    return (scale if is_power else scale / dt_hours) if scale else None


def _read_columns(reader, columns, dt_hours):
    scales = {column: _unit_scale(column, reader.units.get(column, ""), dt_hours) for column in columns}
    return {column: (reader.idx[column], scale) for column, scale in scales.items()
            if column in reader.idx and scale is not None}


def _values(row, columns):
    return {column: row[index] * scale for column, (index, scale) in columns.items()
            if isfinite(row[index]) and isfinite(row[index] * scale)}


def _sample(stamp, row, reader, columns):
    return {"timestamp": stamp.isoformat(), "values": {
        column: (row[reader.idx[column]] if isfinite(row[reader.idx[column]]) else None)
        for column in columns if column in reader.idx}}


@dataclass
class _Evidence:
    finite_rows: int = 0
    context_rows: int = 0
    excited_rows: int = 0
    signal_rows: int = 0
    negative_rows: int = 0
    predicted_rows: int = 0
    missing_predicted_rows: int = 0
    minimum: float | None = None
    maximum: float | None = None
    samples: dict = field(default_factory=dict)

    def add(self, kind, sample):
        group = self.samples.setdefault(kind, [])
        if len(group) < _SAMPLE_COUNT:
            group.append(sample())

    def track(self, signal, sample):
        if self.minimum is None or signal < self.minimum:
            self.minimum = signal
            self.samples["minimum"] = [sample()]
        if self.maximum is None or signal > self.maximum:
            self.maximum = signal
            self.samples["maximum"] = [sample()]


def _collect(evidence, effect, values, stamp, settings, sample, shading_ref):
    signal_name, context_name, *_ = _EFFECT_COLUMNS[effect]
    signal, context = values.get(signal_name), values.get(context_name)
    if effect in ("near_shading", "electrical_shading"):
        reference, after = values.get(shading_ref), values.get("GlobShd")
        optical_loss = reference - after if reference is not None and after is not None else None
        if effect == "near_shading":
            context = reference
            signal = optical_loss if optical_loss is None or abs(optical_loss) > _SHADING_TOLERANCE_KW_M2 else 0.0
        elif optical_loss is not None:
            context = max(0.0, optical_loss - _SHADING_TOLERANCE_KW_M2)
    if signal is not None:
        evidence.finite_rows += 1
    if context is not None:
        evidence.context_rows += 1
    excited = context is not None and context > 0
    if effect == "soiling":
        percentages = settings.get("monthly_loss_pct")
        post = values.get("GlobSlg")
        if isinstance(percentages, (list, tuple)) and len(percentages) == 12:
            pct = _number(percentages[stamp.month - 1])
            excited = excited and pct != 0
            if post is not None and pct is not None and 0 < pct < 100 and post * pct / (100 - pct) >= _SOILING_PRINT_FLOOR_KW_M2:
                evidence.predicted_rows += 1
                if signal == 0:
                    evidence.missing_predicted_rows += 1
                    evidence.add("expected_signal_absent", sample)
    if effect.endswith("_transformer"):
        iron_loss_kw = _number(settings.get("iron_loss_kw"))
        if iron_loss_kw is not None and iron_loss_kw >= _TRANSFORMER_IRON_LOSS_FLOOR_KW and values.get("E_Grid", 0) > 0:
            evidence.predicted_rows += 1
            if signal == 0:
                evidence.missing_predicted_rows += 1
                evidence.add("expected_signal_absent", sample)
    if excited:
        evidence.excited_rows += 1
        evidence.add("excitation", sample)
    elif context is not None:
        evidence.add("no_excitation", sample)
        if effect in ("electrical_shading", "soiling") and values.get("GlobInc", 0) > 0:
            evidence.add("daylight_without_resolved_excitation", sample)
    if signal is None or effect == "backtracking":
        return
    if effect == "tracking":
        if excited:
            evidence.track(signal, sample)
        return
    if signal > 0:
        evidence.signal_rows += 1
        evidence.add("signal", sample)
    elif signal < 0:
        evidence.negative_rows += 1
        evidence.add("negative_signal", sample)


def _control_evidence(csv_path, effect, settings):
    control_path = Path(settings["control_csv_path"])
    point = settings.get("point")
    if effect == "grid_limit" and point not in ("injection", "inverter"):
        return {"csv": str(control_path), "issue": "Grid control requires the native limit point"}, None
    monitor = "E_Grid" if point == "injection" else "EOutInv"
    compares = "PhiAng" if effect == "backtracking" else monitor
    columns = ("GlobHor", compares) if effect == "backtracking" else ("GlobHor", compares, "PGridLim", "EGrdLim", "GlobEff", "GlobInc")
    evidence = _Evidence()
    rows = 0
    try:
        active, control = RegularResultCsv(csv_path), RegularResultCsv(control_path)
        if active.csv_path.resolve() == control.csv_path.resolve():
            raise ValueError("Control CSV must differ from the audited CSV")
        for stamp, dt, (current, baseline) in iter_aligned_result_rows([active, control]):
            if dt > 1:
                raise ValueError("Control must use hourly or subhourly output")
            if rows == 0:
                active_cols = _read_columns(active, columns, dt)
                control_cols = _read_columns(control, columns, dt)
            rows += 1
            now, before = _values(current[1], active_cols), _values(baseline[1], control_cols)
            weather = now.get("GlobHor")
            if weather is None or not isclose(weather, before.get("GlobHor", float("nan")), abs_tol=1e-6):
                raise ValueError(f"Control GlobHor missing or differs at {stamp.isoformat()}")
            if effect == 'grid_limit':
                for name in ('GlobInc','GlobEff'):
                    if name not in now or name not in before:
                        raise ValueError(f'Grid control requires comparable {name} at {stamp.isoformat()}')
                    if not isclose(now[name],before[name],abs_tol=1e-6):
                        raise ValueError(f'Grid control {name} differs at {stamp.isoformat()}. Match orientation and optical losses')
                if (before.get('EGrdLim') or 0)>0:
                    raise ValueError('The comparison export also contains curtailment')
            if (a := now.get(compares)) is None or (b := before.get(compares)) is None:
                continue
            evidence.finite_rows += 1
            def sample():
                return {**_sample(stamp, current[1], active, columns),
                        "control_values": _sample(stamp, baseline[1], control, columns)["values"]}
            if effect == "backtracking":
                if weather > 0:
                    evidence.excited_rows += 1
                    if abs(a - b) > _ANGLE_TOLERANCE_DEG:
                        evidence.signal_rows += 1
                        evidence.add("control_difference", sample)
            else:
                limit = now.get("PGridLim", _number(settings.get("limit_kw")))
                if limit is not None and limit > 0:
                    evidence.context_rows += 1
                    if b > limit + _GRID_TOLERANCE_KW:
                        evidence.excited_rows += 1
                        evidence.add("control_above_limit", sample)
                        if (point == "injection" or settings.get("separate_loss") is False) and abs(a - limit) <= _GRID_TOLERANCE_KW:
                            evidence.signal_rows += 1
                            evidence.add("actual_power_at_limit", sample)
                        if point == "injection" and now.get("EGrdLim") == 0 and a > limit + _GRID_TOLERANCE_KW:
                            evidence.predicted_rows += 1
                            evidence.add("limit_exceeded_without_loss", sample)
                    else:
                        evidence.add("control_at_or_below_limit", sample)
    except (OSError, ValueError) as exc:
        return {"csv": str(control_path), "issue": str(exc)}, None
    return {"csv": str(control_path), "rows": rows, "comparable_rows": evidence.finite_rows,
            "matching_weather_column": "GlobHor", "excited_rows": evidence.excited_rows,
            "signal_rows": evidence.signal_rows, "samples": evidence.samples,
            "units": {column: control.units[column] for column in columns if column in control.units}}, evidence


def _classification(effect, stats, settings, control, rows, shading_ref):
    configured = settings.get("configured")
    if stats.negative_rows:
        return "suspect", "negative_native_loss_or_irradiance"
    if effect == "backtracking":
        if control is not None and control.signal_rows:
            return ("suspect", "angle_response_with_feature_disabled") if configured is False else ("observed", "daylight_angle_differs_from_control")
        if configured is False:
            return "no_excitation", "feature_disabled"
        if control is not None and control.finite_rows == rows:
            return "no_excitation", "no_distinguishable_daylight_angle_change_from_control"
        return "unobservable", "backtracking_requires_aligned_feature_off_angle_control"
    moved = stats.minimum is not None and stats.maximum - stats.minimum > _ANGLE_TOLERANCE_DEG
    if configured is not False and stats.missing_predicted_rows:
        if effect == "soiling":
            return "suspect", "zero_soiling_loss_despite_resolvable_loss_from_post_soiling_irradiance"
        return "suspect", "zero_transformer_loss_during_export_despite_configured_iron_loss"
    if effect == "grid_limit" and control is not None:
        if control.predicted_rows and settings.get("separate_loss") is True:
            return "suspect", "control_demand_and_actual_export_exceed_limit_without_separate_loss"
    if stats.signal_rows or moved:
        if effect == 'near_shading' and shading_ref == 'GlobInc' and settings.get('horizon_enabled') is not False:
            return 'unobservable', 'incident_to_post_shading_difference_may_include_horizon'
        if configured is False:
            return "suspect", "native_response_with_feature_disabled"
        if moved:
            return "observed", "daylight_tracker_angle_varies"
        if effect == "near_shading":
            return "observed", "irradiance_decreases_across_native_near_shading_stage"
        return "observed", "nonzero_native_response"
    if effect == "grid_limit" and control is not None and control.signal_rows:
        if configured is False:
            return "suspect", "native_power_at_disabled_limit_while_control_exceeds_it"
        return "observed", "native_power_at_limit_while_control_exceeds_it"
    if configured is False:
        return "no_excitation", "feature_disabled"
    if effect == "grid_limit" and control is not None and control.context_rows == rows and not control.excited_rows:
        return "no_excitation", "control_power_does_not_exceed_limit"
    # Zero inverter output cannot establish that an export cap had no opportunity to bind.
    if effect == "grid_limit":
        return "unobservable", "no_explicit_curtailment_and_no_confirmed_nonbinding_control"
    if effect == "near_shading" and settings.get("horizon_enabled") is True and not stats.finite_rows:
        return "unobservable", "near_shading_requires_pre_shading_globhrz_with_active_horizon"
    if stats.context_rows == rows and not stats.excited_rows:
        if effect.endswith("_transformer"):
            if settings.get("night_disconnect") is True or settings.get("iron_loss_kw") == 0:
                return "no_excitation", "no_forward_ac_output_and_no_expected_night_iron_loss"
        elif effect == "electrical_shading":
            return "no_excitation", "no_resolved_optical_shading_or_no_incident_irradiance"
        elif effect == "soiling":
            return "no_excitation", "no_irradiance_in_period_with_positive_soiling"
        else:
            return "no_excitation", "no_native_operating_opportunity_in_exported_period"
    if not stats.finite_rows:
        return "unobservable", "native_signal_missing_blank_or_unit_unsupported"
    return "unobservable", "no_resolved_signal_and_insufficient_independent_excitation_evidence"


_NOMINAL_COLUMNS = ('EArrNom', 'GlobEff', 'EArrRef', 'GlobInc')


class _NominalCheck:
    """Two independently scaled power equivalents for one monofacial plane."""

    def __init__(self, nameplate_kw):
        self.kw = nameplate_kw
        self.sums = dict.fromkeys(_NOMINAL_COLUMNS, 0.0)
        self.paired = 0
        self.rear = False

    def observe(self, values):
        self.rear |= values.get('GlobBak', 0.0) > 0
        if not all(k in values for k in self.sums):
            return
        self.paired += 1
        for key in self.sums:
            self.sums[key] += values[key]

    def report(self, rows):
        info = {'status': 'unobservable', 'nameplate_kw': self.kw, 'paired_rows': self.paired,
                'columns': list(self.sums), 'review_threshold_pct': 2.0}
        if self.rear:
            return dict(info, reason='rear_irradiance_present')
        if not self.paired or self.paired != rows:
            return dict(info, reason='missing_nonfinite_or_unsupported_nominal_columns')
        if min(self.sums['GlobEff'], self.sums['GlobInc']) <= 0:
            return dict(info, status='no_excitation', reason='no_positive_irradiation')
        # Regular interval duration cancels. Irradiance is in kW/m² and both power columns are kW.
        nom = self.sums['EArrNom'] / self.sums['GlobEff']
        ref = self.sums['EArrRef'] / self.sums['GlobInc']
        delta, reference_delta = (100 * (value / self.kw - 1) for value in (nom, ref))
        suspect = max(abs(delta), abs(reference_delta)) > info['review_threshold_pct']
        return dict(info, status='suspect' if suspect else 'observed',
                    reason='review_native_power_basis' if suspect else 'within_review_threshold',
                    nominal_equivalent_kw=nom, reference_equivalent_kw=ref,
                    nominal_delta_pct=delta, reference_delta_pct=reference_delta,
                    limitation='Review the PAN and native report. These ratios do not establish cause or correct the model.')


def audit_physical_effects(csv_path: Path, *, expectations: dict, monofacial_nameplate_kw=None) -> dict:
    """Summarize bounded raw samples and classified native effect evidence.

    Each expectation accepts a boolean or a dict with configured and source.
    Disabled features with no detected signal use no_excitation/feature_disabled.
    A zero under load alone does not establish a fault in cable resistance.
    Missing expectations mean unknown. Reports always include every known effect.
    Controls are opt-in per effect and must match timestamps/cadence and GlobHor.
    Sample values use the CSV units; angle extrema use degrees. No annual energy
    accounting or default acceptance threshold is performed here.
    """
    reader = RegularResultCsv(csv_path)
    columns = tuple(dict.fromkeys(col for names in _EFFECT_COLUMNS.values() for col in names))
    nominal = _NominalCheck(monofacial_nameplate_kw) if monofacial_nameplate_kw is not None else None
    if nominal:
        columns = tuple(dict.fromkeys((*columns, *_NOMINAL_COLUMNS)))
    settings = {effect: _settings(expectations, effect) for effect in _EFFECT_COLUMNS}
    evidence = {effect: _Evidence() for effect in _EFFECT_COLUMNS}
    active_columns, shading_refs = None, {}
    for stamp, row, dt in reader.iter_rows():
        if reader.step_minutes is not None and reader.step_minutes > 60:
            raise ValueError("Physical effect audit requires hourly or subhourly SFI output")
        if active_columns is None:
            if len(reader.headers) != len(set(reader.headers)):
                raise ValueError("Duplicate column names in SFI result header")
            active_columns = _read_columns(reader, columns, dt)
            shading_refs = {effect: "GlobHrz" if "GlobHrz" in reader.idx or config.get("horizon_enabled") is True
                            else "GlobInc" for effect, config in settings.items()
                            if effect in ("near_shading", "electrical_shading")}
        values = _values(row, active_columns)
        if nominal:
            nominal.observe(values)
        for effect, names in _EFFECT_COLUMNS.items():
            def sample():
                return _sample(stamp, row, reader, names)
            _collect(evidence[effect], effect, values, stamp, settings[effect], sample, shading_refs.get(effect))
    effects = {}
    counts = dict.fromkeys(("observed", "no_excitation", "unobservable", "suspect"), 0)
    for effect, columns in _EFFECT_COLUMNS.items():
        config, stats = settings[effect], evidence[effect]
        control_report, control = None, None
        if effect in _CONTROLS and config.get("control_csv_path"):
            control_report, control = _control_evidence(csv_path, effect, config)
        status, reason = _classification(effect, stats, config, control, reader.rows_count, shading_refs.get(effect))
        report = {"status": status, "reason": reason, "configured": config.get("configured"),
                  "expectation_source": config.get("source"),
                  "units": {column: reader.units[column] for column in columns if column in reader.units},
                  "missing_columns": [column for column in columns if column not in reader.idx],
                  "unsupported_unit_columns": [column for column in columns if column in reader.idx and column not in active_columns],
                  "finite_signal_rows": stats.finite_rows, "context_rows": stats.context_rows,
                  "excited_rows": stats.excited_rows, "signal_rows": stats.signal_rows,
                  "negative_signal_rows": stats.negative_rows, "samples": stats.samples}
        if effect in shading_refs:
            report["pre_shading_column"] = shading_refs[effect]
        if effect == "tracking" and stats.minimum is not None:
            report["daylight_angle_range_deg"] = [stats.minimum, stats.maximum]
        if stats.predicted_rows:
            report.update(predicted_signal_rows=stats.predicted_rows, missing_predicted_signal_rows=stats.missing_predicted_rows)
        if control_report is not None:
            report["control"] = control_report
        effects[effect] = report
        counts[status] += 1
    return {"csv": str(csv_path), "rows": reader.rows_count, "step_minutes": reader.step_minutes,
            "thresholds": {"tracking_delta_deg": _ANGLE_TOLERANCE_DEG,
                           "optical_shading_delta_w_m2": _SHADING_TOLERANCE_KW_M2 * 1000,
                           "grid_limit_comparison_kw": _GRID_TOLERANCE_KW,
                           "soiling_expected_min_w_m2": _SOILING_PRINT_FLOOR_KW_M2 * 1000,
                           "transformer_iron_loss_min_kw": _TRANSFORMER_IRON_LOSS_FLOOR_KW},
            **({'nameplate_check': nominal.report(reader.rows_count)} if nominal else {}),
            "status_counts": counts, "effects": effects}

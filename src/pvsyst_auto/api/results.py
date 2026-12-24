"""Simulation CSV results inspection and physics diagnostics."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from pvsyst_auto.api.context import (
    categorized_tool,
    resolve_lazy_attr,
    result_path,
    variant_store,
)
from pvsyst_auto.api.schemas import StrictNum
from pvsyst_auto.api.schemas_losses import EffectReview
from pvsyst_auto.native.cli import summarize_results

_LAZY_EXPORTS = {
    "diagnose_simulation_csv": "pvsyst_auto.engineering.diagnostics",
    "discover_companion_target": "pvsyst_auto.workflows._run_evidence",
    "evaluate_run_gate": "pvsyst_auto.workflows._run_evidence",
    "compare_results": "pvsyst_auto.results",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


MeterStep = Annotated[StrictInt, Field(ge=1, le=60)]
MeterCodes = Annotated[list[StrictStr | StrictNum], Field(max_length=64)]


class MeterScope(BaseModel):
    """Physical coverage of an aggregate native export or an interval meter."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["project", "inverter", "subarray", "string", "ac_meter"]
    id: Annotated[StrictStr, Field(min_length=1, max_length=120)]


class MeterFieldEvidence(BaseModel):
    """Declared meter boundary, weather used in the run and treatment of event periods."""

    model_config = ConfigDict(extra="forbid")
    meter_boundary: Literal["grid_ac", "inverter_ac", "array_dc", "building", "mixed", "unknown"] = "unknown"
    weather_year: Annotated[StrictInt, Field(ge=1900, le=2200)] | None = None
    weather_source: Literal["measured", "reanalysis", "typical", "unknown"] = "unknown"
    outages: Literal["none", "excluded", "included", "unknown"] = "unknown"
    curtailment: Literal["none", "excluded", "included", "unknown"] = "unknown"


class MeterComparisonRequest(BaseModel):
    """An interval meter CSV and the time basis of both sources."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    csv_name: StrictStr
    boundary: Literal["grid_ac", "inverter_ac", "array_dc"] = Field(
        description="grid_ac uses E_Grid, inverter_ac uses EOutInv, and array_dc uses EArray."
    )
    scope_manifest: StrictStr | None = None
    simulation_scope: MeterScope | None = None
    meter_scope: MeterScope | None = None
    field_evidence: MeterFieldEvidence | None = None
    timestamp_column: StrictStr
    value_column: StrictStr
    unit: Literal["W", "kW", "Wh", "kWh", "MWh", "GWh"] = Field(
        description="Power units describe interval averages. Energy units describe per-interval totals."
    )
    step_minutes: MeterStep
    timestamp_label: Literal["start", "end"]
    timezone: StrictStr
    simulation_timezone: StrictStr = Field(description="Timezone of the SFI interval-start labels.")
    folder: Literal["Results", "UserHourly", "UserData"] = "UserHourly"
    timestamp_format: StrictStr | None = None
    simulation_step_minutes: MeterStep = 60
    interval_minutes: MeterStep = 60
    missing_values: MeterCodes = Field(default_factory=list)
    quality_column: StrictStr | None = None
    invalid_quality_values: MeterCodes = Field(default_factory=list)
    quality_min: StrictNum | None = None
    quality_max: StrictNum | None = None

    @model_validator(mode="after")
    def _validate_comparison(self) -> MeterComparisonRequest:
        if (60 % self.interval_minutes or self.interval_minutes % self.step_minutes
                or self.interval_minutes % self.simulation_step_minutes):
            raise ValueError("Both source steps must divide interval_minutes, which must divide 60")
        columns = [self.timestamp_column, self.value_column]
        if self.quality_column is not None:
            columns.append(self.quality_column)
        if any(not name or name != name.strip() for name in columns) or len(set(columns)) != len(columns):
            raise ValueError("Meter timestamp, value and quality columns must have distinct nonblank names")
        has_quality_rules = bool(self.invalid_quality_values) or self.quality_min is not None or self.quality_max is not None
        if has_quality_rules != (self.quality_column is not None):
            raise ValueError("Specify quality_column together with at least one invalid value or threshold")
        if self.quality_min is not None and self.quality_max is not None and self.quality_min > self.quality_max:
            raise ValueError("quality_min must be at most quality_max")
        return self


@categorized_tool()
def pvsyst_read_results(
    csv_name: str,
    columns: str = "E_Grid,PR",
    folder: str = "Results",
    compare_to: str = "",
    compare_folder: str | None = None,
    meter_comparison: MeterComparisonRequest | None = None,
    physical_effects: EffectReview | None = None,
    ac_balance_losses: list[Literal["EACOhmL", "EMVOhmL", "EMVTrfL", "EHVOhmL", "EHVTrfL"]] | None = None,
) -> dict:
    """Summarize native SFI CSVs (signed observed energy, file and annual completeness), check physical_effects or compare a meter (boundary column, no compare_to). Only meter_comparison.folder accepts UserData."""
    if physical_effects is not None:
        if ac_balance_losses is not None or meter_comparison is not None or compare_to or compare_folder or columns!='E_Grid,PR':
            raise ValueError('Select a single physical effect audit without additional result modes')
        from pvsyst_auto.engineering.physical_effects import audit_physical_effects, physical_effect_expectations
        data = physical_effects.model_dump(exclude_none=True)
        expected = {name:{'configured':True,'source':'declared_audit'} for name in data['effects']}
        if 'soiling_pct' in data:
            if 'soiling' not in expected:
                raise ValueError('Include soiling when supplying its percentage')
            expected['soiling'] = physical_effect_expectations({'soiling':data['soiling_pct']})['soiling']
        if 'grid_limit_kw' in data or 'grid_limit_point' in data:
            if 'grid_limit' not in expected or not all(k in data for k in ('grid_limit_kw','grid_limit_point')):
                raise ValueError('Supply grid_limit, grid_limit_kw and grid_limit_point together')
            expected['grid_limit'].update(limit_kw=data['grid_limit_kw'],point=data['grid_limit_point'])
        target = result_path(folder,csv_name)
        if 'control_csv' in data or 'control_basis' in data:
            controls = {'grid_limit','backtracking'} & expected.keys()
            if len(controls)!=1 or not data.get('control_csv') or not data.get('control_basis','').strip():
                raise ValueError('Provide one controlled effect, its feature-off CSV and a basis for matching inputs')
            name = controls.pop()
            if name == 'grid_limit' and 'grid_limit_point' not in data:
                raise ValueError('Specify the limit point and limit power for a grid control')
            path = result_path(folder,data['control_csv'])
            if path.samefile(target):
                raise ValueError('Control CSV must differ from the main export')
            expected[name]['control_csv_path'] = path
        if 'monofacial_nameplate_kw' in data and 'bifacial' in expected:
            raise ValueError('A monofacial nameplate comparison excludes a bifacial audit')
        audit = audit_physical_effects(target, expectations=expected,
                                       monofacial_nameplate_kw=data.get('monofacial_nameplate_kw'))
        audit['effects'] = {k:audit['effects'][k] for k in expected}
        audit['status_counts'] = {k:sum(v['status']==k for v in audit['effects'].values()) for k in audit['status_counts']}
        audit['declared_inputs'] = data
        return {'physical_effects':audit}
    if ac_balance_losses is not None:
        if meter_comparison is not None or compare_to or compare_folder is not None or columns != "E_Grid,PR":
            raise ValueError("AC balance is a separate mode for a single hourly export")
        from pvsyst_auto.engineering.ac_balance import reconcile_ac
        return {"ac_balance": reconcile_ac(result_path(folder, csv_name), ac_balance_losses)}
    if meter_comparison is not None:
        if compare_to or compare_folder is not None or columns != "E_Grid,PR":
            raise ValueError("meter_comparison selects its own boundary column and cannot be used with compare_to, compare_folder or custom columns")
        from pvsyst_auto.engineering.meter_comparison import compare_meter

        target = result_path(folder, csv_name)
        meter = result_path(meter_comparison.folder, meter_comparison.csv_name, allow_user_data=True)
        if target == meter:
            raise ValueError("Meter and simulation must be distinct files")
        checked = None
        options = meter_comparison
        if options.scope_manifest is not None:
            from pvsyst_auto.engineering.network_meters import verify_meter_manifest
            scope = options.simulation_scope
            if scope is None or scope != options.meter_scope or scope.kind == 'project':
                raise ValueError('For a scope_manifest supply the same non-project meter and simulation scopes')
            checked = verify_meter_manifest(variant_store().workspace,target,options.scope_manifest,scope,options.boundary)
            options = options.model_copy(update={'simulation_scope':None,'meter_scope':None})
        comparison = compare_meter(target, meter, folder, options)
        comparison["excluded_intervals"] = comparison["expected_intervals"] - comparison["paired_intervals"]
        if checked:
            comparison['physical_coverage'] = checked
        meter_metadata = meter_comparison.model_dump(
            exclude={"boundary", "meter_scope", "simulation_scope", "simulation_timezone", "simulation_step_minutes", "interval_minutes", "field_evidence"}
        )
        comparison["meter"] = {**meter_metadata, **comparison["meter"]}
        return {"meter_comparison": comparison}
    requested = tuple(column.strip() for column in columns.split(",") if column.strip())
    if not 1 <= len(requested) <= 64 or len(set(requested)) != len(requested):
        raise ValueError("Select 1..64 distinct numeric columns")
    if compare_to:
        baseline_folder = folder if compare_folder is None else compare_folder
        result = resolve_lazy_attr(globals(), "compare_results", "pvsyst_auto.results")(
            result_path(baseline_folder, compare_to),
            result_path(folder, csv_name),
            requested,
        )
        result["baseline"]["folder"] = baseline_folder
        result["target"]["folder"] = folder
        return result
    if compare_folder is not None:
        raise ValueError("compare_folder requires compare_to")
    return summarize_results(result_path(folder, csv_name), requested)


@categorized_tool()
def pvsyst_diagnose_results(
    csv_name: StrictStr,
    folder: Literal["Results", "UserHourly"] = "Results",
    project: StrictStr | None = None,
    variant: StrictStr | None = None,
    thresholds: dict[str, StrictNum] | None = None,
    provenance: dict[StrictStr, Any] | None = None,
    scada_audit: dict[StrictStr, Any] | None = None,
    tx_thermal: dict[StrictStr, Any] | None = None,
) -> dict:
    """Use to audit an SFI simulation CSV for PR anomalies, inverter clipping, voltage/current limits, shading/curtailment, VC0 root causes, and optional IEC 60076-7 transformer thermal or IEC 61724-1 SCADA diagnostics."""
    target = result_path(folder, csv_name)
    if project or variant or (provenance or {}).get("run_manifest_name"):
        store = variant_store()
    else:
        # A CSV alone can have a companion manifest, but need not have a workspace.
        try:
            store = variant_store()
        except (ValueError, RuntimeError, FileNotFoundError):
            store = None
    # Keep caller identity unchanged for the independent verification gate.
    diag_project, diag_variant = project, variant
    diagnostic_store = store if project or variant else None
    if project is None and variant is None and store is not None:
        target_identity = resolve_lazy_attr(
            globals(), "discover_companion_target", "pvsyst_auto.workflows._run_evidence"
        )(store, target, provenance=provenance)
        if target_identity is not None:
            diag_project, diag_variant = target_identity
            diagnostic_store = store
    _diagnose = resolve_lazy_attr(globals(), "diagnose_simulation_csv", "pvsyst_auto.engineering.diagnostics")
    diag = _diagnose(
        target,
        store=diagnostic_store,
        project=diag_project,
        variant=diag_variant,
        thresholds=thresholds,
    )
    gate_diag = _diagnose(target, store=diagnostic_store, project=diag_project, variant=diag_variant) if thresholds else diag
    if scada_audit is not None or tx_thermal is not None:
        from pvsyst_auto.engineering.maintenance import enrich_diagnostics_with_om

        ws = variant_store().workspace
        diag = enrich_diagnostics_with_om(
            diag, csv_path=target, workspace=ws, scada_audit=scada_audit, tx_thermal=tx_thermal,
        )
        if thresholds:
            gate_diag = enrich_diagnostics_with_om(
                gate_diag, csv_path=target, workspace=ws, scada_audit=scada_audit, tx_thermal=tx_thermal,
            )
        else:
            gate_diag = diag
    diag["verification_gate"] = resolve_lazy_attr(
        globals(), "evaluate_run_gate", "pvsyst_auto.workflows._run_evidence"
    )(gate_diag, store=store, csv_path=target, project=project, variant=variant, provenance=provenance)
    return diag

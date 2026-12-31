"""Public domain vocabulary. Only the seven record types are wire roots."""

import json

from .claims import (
    DiagnosticCode, ExtractionGap, FactContext, IntakeState, MeterScope, SettlementScope, Socket,
    SourceBlock, SourceDocument, TariffBand, TypedDiagnostic, VerificationDimensions, VerifyState,
)
from .evidence import (
    COMPONENT_RATING_FIELDS, FIELD_SPECS, CandidateFact, ConflictRecord, Derivation, EvidenceInput,
    EvidenceLedger, ExtractionBatch, FieldSpec, GridInterval, GridLimit, Source, conflicting_grid_intervals,
    grid_conflicts, unbound_controllers, uncovered_controller_intervals, with_derived_facts,
)
from .execution import (
    Attempt, Dependency, IntervalReadback, IntervalSeries, LossObservation, NativeExecutionPlan,
    NativeReceipt, OutputContract, Runtime, SavedModel, VerificationFinding,
)
from .observations import LoadSeries, NativeComponentSnapshot, NativeField, WeatherSeries
from .physical import (
    ConstraintPolicy, DirectDesignSpec, Equipment, Family, Finding, GeometrySpec, InputProvenance,
    InstalledWiring, Inverter, Loss, ModelPlan, Objective, ParentLineage, PhysicalIntent, Plane,
    PricingSpec, ProjectSpec, ProposedWiring, ProvenanceKind, SiteSpec, StringAssignment, TariffPeriodSpec,
    Topology, WiringSpec,
)
from .study import (
    Adjudication, Asset, CandidatePlan, Completed, NeedsVerification, Outcome, ReceiptBinding,
    Recommended, SealedRequest, Settlement, StudyArtifact, StudyPlan, Tie, Withheld,
)
from .values import Digest, Hold, HoldSet, Purpose, Scope, Use, canonical_bytes, decode_value, fingerprint, require


RECORD_TYPES = (EvidenceLedger, ProjectSpec, ConstraintPolicy, ModelPlan, NativeReceipt, Adjudication, StudyArtifact)


def encode_record(record) -> bytes:
    require(type(record) in RECORD_TYPES, "expected a canonical record")
    return canonical_bytes(record)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode_record(payload: bytes):
    require(type(payload) is bytes, "expected UTF-8 bytes")
    data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    require(type(data) is dict, "expected record object")
    for record_type in RECORD_TYPES:
        if record_type.__name__ == data.get("type"):
            return decode_value(record_type, data)
    raise ValueError("unknown record tag")


__all__ = (
    "Adjudication", "Asset", "Attempt", "COMPONENT_RATING_FIELDS", "CandidateFact", "CandidatePlan",
    "Completed", "ConflictRecord", "ConstraintPolicy", "Dependency", "Derivation", "DiagnosticCode",
    "Digest", "DirectDesignSpec", "Equipment", "EvidenceInput", "EvidenceLedger", "ExtractionBatch",
    "ExtractionGap", "FIELD_SPECS", "FactContext", "Family", "FieldSpec", "Finding", "GeometrySpec",
    "GridInterval", "GridLimit", "Hold", "HoldSet", "InputProvenance", "InstalledWiring", "IntakeState",
    "IntervalReadback", "IntervalSeries", "Inverter", "LoadSeries", "Loss", "LossObservation",
    "MeterScope", "ModelPlan", "NativeComponentSnapshot", "NativeExecutionPlan", "NativeField",
    "NativeReceipt", "NeedsVerification", "Objective", "Outcome", "OutputContract", "ParentLineage",
    "PhysicalIntent", "Plane", "PricingSpec", "ProjectSpec", "ProposedWiring", "ProvenanceKind",
    "Purpose", "RECORD_TYPES", "ReceiptBinding", "Recommended", "Runtime", "SavedModel", "Scope",
    "SealedRequest", "Settlement", "SettlementScope", "SiteSpec", "Socket", "Source", "SourceBlock",
    "SourceDocument", "StringAssignment", "StudyArtifact", "StudyPlan", "TariffBand", "TariffPeriodSpec",
    "Tie", "Topology", "TypedDiagnostic", "Use", "VerificationDimensions", "VerificationFinding",
    "VerifyState", "WeatherSeries", "WiringSpec", "Withheld", "canonical_bytes",
    "conflicting_grid_intervals", "decode_record", "decode_value", "encode_record", "fingerprint",
    "grid_conflicts", "require", "unbound_controllers", "uncovered_controller_intervals",
    "with_derived_facts",
)

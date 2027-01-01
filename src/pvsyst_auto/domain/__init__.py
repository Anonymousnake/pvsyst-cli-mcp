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
    PDF_REPORT_PAGES, PdfReportSpec,
    NativeReceipt, OutputContract, Runtime, SFI_TO_VARIABLE, SavedModel, VARIABLE_TO_SFI, VARIABLE_UNITS,
    VerificationFinding,
)
from .observations import LoadSeries, NativeComponentSnapshot, NativeField, WeatherSeries
from .physical import (
    ACLossTarget, ArrayBinding, BifacialSpec, Building, CableSpec, ComponentRef, ConstraintPolicy,
    DesignFeatures, DetailedDesignSpec, DetailedIntent, DirectDesignSpec, DomeSpec, Equipment, Face, Family,
    Finding, GeometrySpec, GridOutage, HorizonDEM, HorizonProfile, ISO60228_SECTIONS, InputProvenance, InstalledWiring,
    Inverter, InverterCableSpec, Loss, Mesh, Metal, ModelPlan, Months, Mounting, Objective, Obstacle, ParentLineage,
    PartitionSpec, PhysicalIntent, PhysicalLossSpec, Plane, PlaneMount, Point, PricingSpec, ProjectSpec,
    ProposedWiring, ProvenanceKind, ResolvedBifacial, ResolvedCable, ResolvedEffects, ResolvedPlant,
    NativeStorageStrategy, ResolvedStorage, ResolvedTransformer, SeriesValue, SiteSpec,
    StorageSpec, StorageStrategy,
    StringAssignment, SubarrayResistanceSpec, SubarraySpec, TablePlacement,
    TariffPeriodSpec, Topology, TrackingSpec, TransformerSpec, Transformers, Tree, Variable, Wall,
    WiringSpec, XYZ,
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
    "ACLossTarget", "Adjudication", "ArrayBinding", "Asset", "Attempt", "BifacialSpec", "Building",
    "COMPONENT_RATING_FIELDS", "CableSpec", "CandidateFact", "CandidatePlan", "Completed", "ComponentRef",
    "ConflictRecord", "ConstraintPolicy", "Dependency", "Derivation", "DesignFeatures", "DetailedDesignSpec",
    "DetailedIntent", "DiagnosticCode", "Digest", "DirectDesignSpec", "DomeSpec", "Equipment",
    "EvidenceInput", "EvidenceLedger", "ExtractionBatch", "ExtractionGap", "FIELD_SPECS", "Face",
    "FactContext", "Family", "FieldSpec", "Finding", "GeometrySpec", "GridInterval", "GridLimit", "GridOutage", "Hold",
    "HoldSet", "HorizonDEM", "HorizonProfile", "ISO60228_SECTIONS", "InputProvenance", "InstalledWiring",
    "IntakeState", "IntervalReadback", "IntervalSeries", "Inverter", "InverterCableSpec", "LoadSeries", "Loss", "LossObservation",
    "Mesh", "Metal", "MeterScope", "ModelPlan", "Months", "Mounting", "NativeComponentSnapshot",
    "NativeStorageStrategy",
    "NativeExecutionPlan", "NativeField", "NativeReceipt", "NeedsVerification", "Objective", "Obstacle",
    "Outcome", "OutputContract", "PDF_REPORT_PAGES", "ParentLineage", "PartitionSpec",
    "PdfReportSpec", "PhysicalIntent", "PhysicalLossSpec",
    "Plane", "PlaneMount", "Point", "PricingSpec", "ProjectSpec", "ProposedWiring", "ProvenanceKind",
    "Purpose", "RECORD_TYPES", "ReceiptBinding", "Recommended", "ResolvedBifacial", "ResolvedCable",
    "ResolvedEffects", "ResolvedPlant", "ResolvedStorage", "ResolvedTransformer", "Runtime",
    "SFI_TO_VARIABLE", "SavedModel",
    "Scope", "SealedRequest", "SeriesValue", "Settlement", "SettlementScope", "SiteSpec", "Socket", "Source",
    "SourceBlock", "SourceDocument", "StorageSpec", "StorageStrategy", "StringAssignment",
    "StudyArtifact", "StudyPlan", "SubarrayResistanceSpec", "SubarraySpec",
    "TablePlacement", "TariffBand", "TariffPeriodSpec", "Tie", "Topology", "TrackingSpec", "TransformerSpec",
    "Transformers", "Tree", "TypedDiagnostic", "Use", "VARIABLE_TO_SFI", "VARIABLE_UNITS", "Variable",
    "VerificationDimensions", "VerificationFinding", "VerifyState", "Wall", "WeatherSeries", "WiringSpec",
    "Withheld", "XYZ", "canonical_bytes", "conflicting_grid_intervals", "decode_record", "decode_value",
    "encode_record", "fingerprint", "grid_conflicts", "require", "unbound_controllers",
    "uncovered_controller_intervals", "with_derived_facts",
)

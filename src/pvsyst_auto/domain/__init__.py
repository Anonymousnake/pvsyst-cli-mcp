"""Public domain vocabulary. Only the seven record types are wire roots."""

import json

from .evidence import (
    FIELD_SPECS, CandidateFact, ConflictRecord, Derivation, EvidenceChoice, EvidenceInput,
    EvidenceLedger, ExtractionBatch, FieldSpec, Source,
)
from .execution import (
    Attempt, Dependency, IntervalReadback, IntervalSeries, LossObservation, NativeExecutionPlan,
    NativeReceipt, OutputContract, Runtime, SavedModel, VerificationFinding,
)
from .observations import LoadSeries, NativeComponentSnapshot, NativeField, WeatherSeries
from .physical import (
    AuthorizedChange, ConstraintPolicy, Equipment, Finding, InstalledWiring, Inverter, Loss,
    ModelPlan, ParentLineage, PhysicalIntent, Plane, ProjectSpec, ProposedWiring, StringAssignment,
    Topology, ZeroLossBasis,
)
from .study import (
    Adjudication, Asset, CandidatePlan, NeedsVerification, ReceiptBinding, Recommended, SealedRequest,
    Settlement, StudyArtifact, StudyPlan, Tie, Withheld,
)
from .values import Hold, HoldSet, Use, canonical_bytes, decode_value, fingerprint, require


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
    "RECORD_TYPES", "EvidenceLedger", "ProjectSpec", "ConstraintPolicy", "ModelPlan", "NativeReceipt",
    "Adjudication", "StudyArtifact", "encode_record", "decode_record", "fingerprint", "FIELD_SPECS",
    "CandidateFact", "ConflictRecord", "Derivation", "EvidenceChoice", "EvidenceInput", "FieldSpec",
    "Source", "Attempt", "Dependency", "IntervalReadback", "IntervalSeries", "LossObservation",
    "NativeExecutionPlan", "OutputContract", "Runtime", "SavedModel", "VerificationFinding",
    "AuthorizedChange", "Equipment", "Finding", "InstalledWiring", "Inverter", "Loss", "ParentLineage",
    "PhysicalIntent", "Plane", "ProposedWiring", "StringAssignment", "Topology", "ZeroLossBasis",
    "Asset", "CandidatePlan", "NeedsVerification", "ReceiptBinding", "Recommended", "SealedRequest",
    "Settlement", "StudyPlan", "Tie", "Withheld", "Hold", "HoldSet", "Use",
    "ExtractionBatch", "LoadSeries", "NativeComponentSnapshot", "NativeField", "WeatherSeries",
)

"""Summarize PAN citations, inferences and review gaps without promoting assumptions."""
from __future__ import annotations

from typing import Any


_INFERRED_LAYOUT = {
    "NCelS": "inferred_half_cut_layout",
    "NCelP": "inferred_half_cut_layout",
}


def pan_field_provenance(
    extracted_fields: dict[str, Any],
    metadata: dict[str, Any],
    declared_fields: set[str],
) -> dict[str, Any]:
    field_status: dict[str, str] = {}
    for field in extracted_fields:
        if field in declared_fields:
            field_status[field] = "manufacturer_evidence"
        else:
            field_status[field] = "extracted_requires_review"
    inferred = metadata.get("inferred_half_cut_cells")
    if isinstance(inferred, dict):
        for field in _INFERRED_LAYOUT:
            if field in inferred and field not in declared_fields:
                field_status[field] = "inferred"
    for field in ("NCelS", "NCelP", "NDiode", "VMaxUL"):
        field_status.setdefault(field, "defaulted_requires_review")
    field_status.setdefault(
        "Technol",
        "manufacturer_material_evidence" if metadata.get("cell_technology") else "required_review",
    )
    review_fields = [
        field for field, status in field_status.items()
        if status not in ("manufacturer_evidence", "manufacturer_material_evidence")
    ]
    return {
        "field_status": field_status,
        "inferred_fields": sorted(field for field, status in field_status.items() if status == "inferred"),
        "manufacturer_evidence_fields": sorted(
            field for field, status in field_status.items() if status == "manufacturer_evidence"
        ),
        "required_review_fields": review_fields,
        "selection": metadata.get("column_selection", {}),
        "limitations": [
            "Only literal manufacturer excerpts are manufacturer evidence; fitted electrical values are not citations.",
            "A 1500 V maximum system voltage does not establish UL certification or VMaxUL.",
        ],
    }

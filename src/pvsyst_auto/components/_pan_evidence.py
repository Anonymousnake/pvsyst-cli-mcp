"""Summarize PAN citations, inferences and review gaps without promoting assumptions."""
from __future__ import annotations

from typing import Any


def pan_field_provenance(
    extracted_fields: dict[str, Any],
    metadata: dict[str, Any],
    declared_fields: set[str],
) -> dict[str, Any]:
    supplier = metadata.get("component_origin") == "supplier_text"
    evidence = "supplier_evidence" if supplier else "manufacturer_evidence"
    field_status = {field: evidence if field in declared_fields else "extracted_requires_review"
                    for field in extracted_fields}
    inferred = metadata.get("inferred_half_cut_cells")
    if isinstance(inferred, dict):
        for field in ("NCelS", "NCelP"):
            if field in inferred and field not in declared_fields:
                field_status[field] = "inferred"
    for field in ("NCelS", "NCelP", "NDiode", "VMaxUL"):
        field_status.setdefault(field, "defaulted_requires_review")
    field_status.setdefault(
        "Technol",
        "manufacturer_material_evidence" if (metadata.get("cell_material") or metadata.get("cell_technology"))
        and not supplier else "required_review",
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

"""Bounded design-source inputs for the high-level simulation request."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from pvsyst_auto.api._schema_base import StrictNum, _StrictModel

Label = Annotated[StrictStr, Field(min_length=1, max_length=160)]
SourceId = Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
SourceText = Annotated[StrictStr, Field(min_length=1, max_length=100_000)]
EquipmentKind = Literal["module", "inverter"]


class DesignSourceExcerpt(_StrictModel):
    """Vision or human transcription of one located drawing region."""

    page: Annotated[StrictInt, Field(ge=1, le=20)]
    region: Label
    text: SourceText


class DesignSource(_StrictModel):
    """One bounded local source. Group and equipment describe the document's scope."""

    id: SourceId
    kind: Literal["design", "single_line", "schedule", "datasheet", "layout", "grid_approval", "tariff", "meter", "weather", "assumption"] = "design"
    path: Annotated[StrictStr, Field(min_length=1, max_length=240)] | None = None
    text: SourceText | None = None
    locator: Annotated[StrictStr, Field(min_length=1, max_length=400)] | None = None
    revision: Label | None = None
    stage: Literal["design", "as_built"] | None = None
    group: Label | None = None
    equipment: EquipmentKind | None = None
    sheet: Label | None = None
    dxf_layers: Annotated[dict[Label, Label | Annotated[list[Label], Field(min_length=1, max_length=64)]], Field(max_length=16)] | None = None
    dxf_unit_scale: Annotated[StrictNum, Field(gt=0.0, le=10000.0)] | None = None
    sha256: Annotated[StrictStr, Field(pattern="^[0-9a-f]{64}$")] | None = None
    excerpts: Annotated[list[DesignSourceExcerpt], Field(max_length=12)] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_document(self):
        if (self.path is None) == (self.text is None):
            raise ValueError("Provide exactly one of path or text")
        if self.text is not None and not self.text.strip():
            raise ValueError("Source text cannot be blank")
        if self.excerpts and not (self.path and self.path.lower().endswith((".pdf", ".png", ".jpg", ".jpeg"))):
            raise ValueError("Located excerpts require a workspace PDF, PNG or JPEG")
        if self.excerpts and not self.sha256:
            raise ValueError("Bind located excerpts to the source sha256 from the initial inspection")
        if self.sheet is not None and not (self.path and self.path.lower().endswith(".xlsx") and self.sheet.strip()):
            raise ValueError("Specify sheet only for a workspace XLSX workbook")
        if (self.dxf_layers is not None or self.dxf_unit_scale is not None) and not (self.path and self.path.lower().endswith(".dxf")):
            raise ValueError("Specify dxf_layers and dxf_unit_scale only for a workspace DXF")
        if any(not entry.region.strip() or not entry.text.strip() for entry in self.excerpts):
            raise ValueError("Excerpt text and region cannot be blank")
        if any(value is not None and not value.strip() for value in (self.group, self.locator, self.revision)):
            raise ValueError("Group, locator and revision cannot be blank")
        return self


class DesignSources(_StrictModel):
    """Review a project bundle by group, then bind one selection to the design."""

    sources: Annotated[list[DesignSource], Field(max_length=12)] = Field(default_factory=list)
    manifest: Annotated[StrictStr, Field(min_length=1, max_length=240)] | None = None
    select_sources: Annotated[dict[Label, SourceId], Field(max_length=40)] = Field(default_factory=dict)
    inspect_only: StrictBool = False
    match_components: StrictBool = False
    group: Label | None = None
    module_model: Label | None = None
    inverter_model: Label | None = None
    inverter_rating_source: SourceId | None = Field(
        default=None, description="Explicit source to use when nominal AC ratings disagree for the selected inverter."
    )

    @model_validator(mode="after")
    def check_selection(self):
        if self.manifest is not None and not self.manifest.lower().endswith('.json'):
            raise ValueError('Expected a workspace JSON manifest')
        if not self.manifest and not self.sources:
            raise ValueError('Supply sources or a manifest')
        ids = {item.id for item in self.sources}
        if len(ids) != len(self.sources):
            raise ValueError("Source IDs must be unique")
        if not self.manifest and self.inverter_rating_source is not None and self.inverter_rating_source not in ids:
            raise ValueError("inverter_rating_source must name a supplied source")
        if any(value is not None and not value.strip() for value in (self.group, self.module_model, self.inverter_model)):
            raise ValueError("Group and model selectors cannot be blank")
        if sum(len(item.text or "") + sum(len(ex.text) for ex in item.excerpts) for item in self.sources) > 300_000:
            raise ValueError("Combined inline text and excerpts exceed 300,000 characters")
        return self


def expand_manifest(workspace, config):
    """Validate a data-only list using the same contracts as inline records."""
    from pvsyst_auto.workflows.attachments import read_attachment
    from pydantic import TypeAdapter
    import hashlib
    from pathlib import Path
    path = config.get('manifest')
    if not path:
        return config, None
    _, raw = read_attachment(Path(workspace), path, 1024**2)
    sources = TypeAdapter(Annotated[list[DesignSource], Field(min_length=1, max_length=12)]).validate_json(raw)
    expanded = {**config, 'sources': [*(s.model_dump(exclude_none=True) for s in sources), *config['sources']]}
    expanded.pop('manifest')
    checked = DesignSources.model_validate(expanded)
    return checked.model_dump(exclude_none=True), {'path':path, 'sha256':hashlib.sha256(raw).hexdigest()}

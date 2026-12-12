"""Bounded design-source inputs for the high-level simulation request."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictInt, StrictStr, model_validator

from pvsyst_auto.api.schemas_scene import _StrictModel

Label = Annotated[StrictStr, Field(min_length=1, max_length=160)]
SourceId = Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
SourceText = Annotated[StrictStr, Field(min_length=1, max_length=100_000)]
EquipmentKind = Literal["module", "inverter"]


class DesignSourceExcerpt(_StrictModel):
    """Caller transcription of a located PDF region (for example an image-only page)."""

    page: Annotated[StrictInt, Field(ge=1, le=20)]
    region: Label
    text: SourceText


class DesignSource(_StrictModel):
    """One bounded local source. Group and equipment describe the document's scope."""

    id: SourceId
    kind: Literal["design", "single_line", "schedule", "datasheet", "weather", "assumption"] = "design"
    path: Annotated[StrictStr, Field(min_length=1, max_length=240)] | None = None
    text: SourceText | None = None
    locator: Annotated[StrictStr, Field(min_length=1, max_length=400)] | None = None
    group: Label | None = None
    equipment: EquipmentKind | None = None
    excerpts: Annotated[list[DesignSourceExcerpt], Field(max_length=12)] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_document(self):
        if (self.path is None) == (self.text is None):
            raise ValueError("Provide exactly one of path or text")
        if self.text is not None and not self.text.strip():
            raise ValueError("Source text cannot be blank")
        if self.excerpts and not (self.path and self.path.lower().endswith(".pdf")):
            raise ValueError("Located excerpts require a workspace PDF")
        if any(not entry.region.strip() or not entry.text.strip() for entry in self.excerpts):
            raise ValueError("Excerpt text and region cannot be blank")
        if any(value is not None and not value.strip() for value in (self.group, self.locator)):
            raise ValueError("Group and locator cannot be blank")
        return self


class DesignSources(_StrictModel):
    """Sources and exact document selectors for one homogeneous PV array."""

    sources: Annotated[list[DesignSource], Field(min_length=1, max_length=12)]
    group: Label | None = None
    module_model: Label | None = None
    inverter_model: Label | None = None
    inverter_rating_source: SourceId | None = Field(
        default=None, description="Explicit source to use when nominal AC ratings disagree for the selected inverter."
    )

    @model_validator(mode="after")
    def check_selection(self):
        ids = {item.id for item in self.sources}
        if len(ids) != len(self.sources):
            raise ValueError("Source IDs must be unique")
        if self.inverter_rating_source is not None and self.inverter_rating_source not in ids:
            raise ValueError("inverter_rating_source must name a supplied source")
        if any(value is not None and not value.strip() for value in (self.group, self.module_model, self.inverter_model)):
            raise ValueError("Group and model selectors cannot be blank")
        if sum(len(item.text or "") + sum(len(ex.text) for ex in item.excerpts) for item in self.sources) > 300_000:
            raise ValueError("Combined inline text and excerpts exceed 300,000 characters")
        return self

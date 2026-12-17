"""Shared strict numeric and object validation for API request models."""
from pydantic import BaseModel, ConfigDict, StrictFloat, StrictInt

StrictNum = StrictInt | StrictFloat
_STRICT_CONFIG = ConfigDict(extra="forbid", allow_inf_nan=False)


class _StrictModel(BaseModel):
    model_config = _STRICT_CONFIG

"""Strict schemas (D-044: Pydantic v2 with strict=True and extra="forbid" for every model-facing and API schema)."""
from __future__ import annotations

import json
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict

T = TypeVar("T", bound="StrictModel")


class StrictModel(BaseModel):
    """No type coercion, no unknown fields. Parse JSON with `parse_json` so enums, dates and UUIDs arrive
    as JSON strings (strict mode accepts those from JSON input only)."""

    model_config = ConfigDict(strict=True, extra="forbid")

    @classmethod
    def parse_json(cls: type[T], data: str | bytes | Any) -> T:
        raw = data if isinstance(data, (str, bytes)) else json.dumps(data, default=str)
        return cls.model_validate_json(raw)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

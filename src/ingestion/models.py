"""HTTP contract of the ingestion API (first validation gate; Avro is the second)."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{1,62}$"  # no '#': reserved for hot-region sub-keys
_PII_METADATA_KEYS = {"email", "phone", "name", "first_name", "last_name", "address", "ip", "ssn"}


class EventType(str, Enum):
    # user events -> user-events
    SEARCH = "search"
    VIEW = "view"
    BOOKING = "booking"
    CANCEL = "cancel"
    # supply events -> supply-events
    DRIVER_STATUS = "driver_status"
    # external signals -> external-events
    WEATHER = "weather"
    TRAFFIC = "traffic"
    LOCAL_EVENT = "local_event"
    HOLIDAY = "holiday"


USER_TYPES = {EventType.SEARCH, EventType.VIEW, EventType.BOOKING, EventType.CANCEL}
EXTERNAL_TYPES = {EventType.WEATHER, EventType.TRAFFIC, EventType.LOCAL_EVENT, EventType.HOLIDAY}


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_type: EventType
    region_id: str = Field(pattern=ID_PATTERN)
    product_type: str = Field(default="standard_ride", pattern=ID_PATTERN)
    timestamp: AwareDatetime | None = Field(
        default=None,
        description="When it happened (ISO-8601 with offset). Defaults to server time.",
    )
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    user_id: str | None = Field(default=None, min_length=1, max_length=128)
    driver_id: str | None = Field(default=None, min_length=1, max_length=128)
    status: Literal["available", "busy", "offline"] | None = None
    value: float | None = Field(default=None, allow_inf_nan=False)
    metadata: dict[str, str | int | float | bool] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v: dict) -> dict:
        if len(v) > 20:
            raise ValueError("metadata: at most 20 keys")
        for key, val in v.items():
            if len(key) > 64 or len(str(val)) > 256:
                raise ValueError(f"metadata[{key!r}]: key>64 or value>256 chars")
            if key.lower() in _PII_METADATA_KEYS:
                raise ValueError(f"metadata[{key!r}]: PII keys are not accepted; send a hashed id")
        return v

    @model_validator(mode="after")
    def _check_category_fields(self) -> EventIn:
        t = self.event_type
        if t in USER_TYPES and not self.user_id:
            raise ValueError(f"user_id is required for {t.value} events")
        if t is EventType.DRIVER_STATUS and not (self.driver_id and self.status):
            raise ValueError("driver_id and status are required for driver_status events")
        if t in EXTERNAL_TYPES and self.value is None:
            raise ValueError(f"value is required for {t.value} events")
        return self


class EventResult(BaseModel):
    index: int | None = None
    status: Literal["accepted", "duplicate", "invalid", "rate_limited", "failed"]
    event_id: str | None = None
    topic: str | None = None
    dead_lettered: bool = False
    detail: str | None = None
    retry_after_seconds: float | None = None


class BatchRequest(BaseModel):
    events: list[dict]


class BatchResponse(BaseModel):
    accepted: int
    duplicates: int
    rejected: int
    results: list[EventResult]

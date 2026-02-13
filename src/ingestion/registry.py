"""event_type -> (topic, Avro schema) routing."""

from __future__ import annotations

from dataclasses import dataclass

from src.ingestion.models import EXTERNAL_TYPES, USER_TYPES, EventType
from src.streaming.avro_codec import AvroCodec, SchemaRegistryClient
from src.streaming.topics import EXTERNAL_EVENTS, SUPPLY_EVENTS, USER_EVENTS


@dataclass(frozen=True)
class Route:
    topic: str
    schema_file: str
    category: str  # user | supply | external


_USER = Route(USER_EVENTS, "user_event.avsc", "user")
_SUPPLY = Route(SUPPLY_EVENTS, "supply_event.avsc", "supply")
_EXTERNAL = Route(EXTERNAL_EVENTS, "external_event.avsc", "external")


def route_for(event_type: EventType) -> Route:
    if event_type in USER_TYPES:
        return _USER
    if event_type in EXTERNAL_TYPES:
        return _EXTERNAL
    return _SUPPLY


def build_codecs(registry: SchemaRegistryClient | None) -> dict[str, AvroCodec]:
    return {
        r.topic: AvroCodec.from_file(r.topic, r.schema_file, registry)
        for r in (_USER, _SUPPLY, _EXTERNAL)
    }

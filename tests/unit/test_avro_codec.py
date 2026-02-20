import json
import struct

import httpx
import pytest

from src.streaming.avro_codec import (
    AvroCodec,
    SchemaRegistryClient,
    SchemaRegistryError,
    SchemaValidationError,
)


class StubRegistry:
    def register(self, subject, schema, compatibility="BACKWARD"):
        return 7


def user_record(**over):
    r = {
        "event_id": "e1",
        "event_type": "booking",
        "region_id": "sg-central",
        "product_type": "standard_ride",
        "event_time": 1_700_000_000_000,
        "ingested_at": 1_700_000_000_500,
        "user_hash": "abc",
        "idempotency_key": None,
        "metadata": {"k": "v"},
    }
    return {**r, **over}


def test_roundtrip_and_confluent_wire_format():
    codec = AvroCodec.from_file("user-events", "user_event.avsc", StubRegistry())
    payload = codec.encode(user_record())
    magic, schema_id = struct.unpack(">bI", payload[:5])
    assert (magic, schema_id) == (0, 7)
    assert codec.decode(payload)["event_type"] == "booking"


def test_wrong_type_and_missing_field_are_rejected():
    codec = AvroCodec.from_file("user-events", "user_event.avsc", StubRegistry())
    with pytest.raises(SchemaValidationError):
        codec.encode(user_record(event_type=123))
    bad = user_record()
    del bad["region_id"]
    with pytest.raises(SchemaValidationError):
        codec.encode(bad)


def test_all_shipped_schemas_parse():
    from src.streaming.avro_codec import SCHEMA_DIR

    for f in SCHEMA_DIR.glob("*.avsc"):
        AvroCodec(f.stem, f.read_text(encoding="utf-8"), None)


def test_registry_pins_backward_compat_and_caches_id():
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path, request.content))
        if request.method == "PUT":
            return httpx.Response(200, json={"compatibility": "BACKWARD"})
        return httpx.Response(200, json={"id": 42})

    reg = SchemaRegistryClient(
        "http://sr", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert reg.register("t-value", '{"type":"string"}') == 42
    assert reg.register("t-value", '{"type":"string"}') == 42  # cached: no extra calls
    assert [c[0] for c in calls] == ["PUT", "POST"]
    assert json.loads(calls[0][2]) == {"compatibility": "BACKWARD"}


def test_incompatible_schema_fails_loudly():
    def handler(request):
        return (
            httpx.Response(200, json={})
            if request.method == "PUT"
            else httpx.Response(409, json={"error": "x"})
        )

    reg = SchemaRegistryClient(
        "http://sr", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(SchemaRegistryError, match="incompatible"):
        reg.register("t-value", "{}")

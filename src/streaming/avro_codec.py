"""Avro encoding with the Confluent wire format + Schema Registry client.

Wire format:  0x00 | schema_id (4 bytes, big-endian) | avro binary
Redpanda's built-in Schema Registry is API-compatible with Confluent's, so
Kafka Connect's AvroConverter and Flink's `avro-confluent` format read these
messages without any glue.

Evolution policy: every subject is pinned to BACKWARD compatibility so
consumers upgraded first can always read data written by old producers --
register() fails loudly on an incompatible change instead of corrupting a topic.
"""

from __future__ import annotations

import io
import json
import struct
import threading
from pathlib import Path

import fastavro
import httpx

MAGIC_BYTE = 0
SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas" / "avro"


class SchemaRegistryError(RuntimeError):
    pass


class SchemaValidationError(ValueError):
    pass


class SchemaRegistryClient:
    def __init__(self, url: str, timeout: float = 5.0, client: httpx.Client | None = None):
        self._url = url.rstrip("/")
        self._http = client or httpx.Client(timeout=timeout)
        self._ids: dict[str, int] = {}
        self._lock = threading.Lock()

    def register(self, subject: str, schema_str: str, compatibility: str = "BACKWARD") -> int:
        with self._lock:
            if (cached := self._ids.get(subject)) is not None:
                return cached
        headers = {"Content-Type": "application/vnd.schemaregistry.v1+json"}
        # Pin the compatibility mode first so the registration below is checked against it.
        self._http.put(
            f"{self._url}/config/{subject}", json={"compatibility": compatibility}, headers=headers
        )
        r = self._http.post(
            f"{self._url}/subjects/{subject}/versions",
            json={"schema": schema_str, "schemaType": "AVRO"},
            headers=headers,
        )
        if r.status_code == 409:
            raise SchemaRegistryError(f"{subject}: incompatible schema ({compatibility}): {r.text}")
        if r.status_code >= 300:
            raise SchemaRegistryError(f"{subject}: register failed {r.status_code}: {r.text}")
        schema_id = int(r.json()["id"])
        with self._lock:
            self._ids[subject] = schema_id
        return schema_id

    def ping(self) -> bool:
        try:
            return self._http.get(f"{self._url}/subjects").status_code == 200
        except httpx.HTTPError:
            return False


class AvroCodec:
    """Encodes dicts for one subject; schema is parsed once, id registered lazily."""

    def __init__(self, subject: str, schema_str: str, registry: SchemaRegistryClient | None):
        self.subject = subject
        self.schema_str = schema_str
        self._parsed = fastavro.parse_schema(json.loads(schema_str))
        self._registry = registry
        self._schema_id: int | None = None

    @classmethod
    def from_file(cls, topic: str, filename: str, registry: SchemaRegistryClient | None):
        text = (SCHEMA_DIR / filename).read_text(encoding="utf-8")
        return cls(f"{topic}-value", text, registry)

    def validate(self, record: dict) -> None:
        try:
            fastavro.validate(record, self._parsed, raise_errors=True)
        except fastavro.validation.ValidationError as exc:
            raise SchemaValidationError(str(exc)) from exc

    @property
    def schema_id(self) -> int:
        if self._schema_id is None:
            if self._registry is None:
                raise SchemaRegistryError("no schema registry configured")
            self._schema_id = self._registry.register(self.subject, self.schema_str)
        return self._schema_id

    def encode(self, record: dict) -> bytes:
        self.validate(record)
        buf = io.BytesIO()
        buf.write(struct.pack(">bI", MAGIC_BYTE, self.schema_id))
        fastavro.schemaless_writer(buf, self._parsed, record)
        return buf.getvalue()

    def decode(self, payload: bytes) -> dict:
        magic, _schema_id = struct.unpack(">bI", payload[:5])
        if magic != MAGIC_BYTE:
            raise SchemaValidationError(f"bad magic byte {magic}")
        return fastavro.schemaless_reader(io.BytesIO(payload[5:]), self._parsed)

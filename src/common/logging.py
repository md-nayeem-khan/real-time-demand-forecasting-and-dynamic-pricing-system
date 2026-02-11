"""Structured JSON logging with trace correlation (feeds the ELK stack).

Every record is a single JSON line on stdout -- Filebeat tails the container log
and Logstash parses it, so there is nothing to configure per service. When an
OpenTelemetry span is active its ids are injected, which lets Kibana pivot from a
log line straight to the Jaeger trace (and back via `trace_id`).
"""

from __future__ import annotations

import logging
import sys

import structlog
from opentelemetry import trace

_PII_KEYS = {"user_id", "email", "phone", "ip", "password", "authorization", "token"}


def _add_trace_context(_, __, event_dict: dict) -> dict:
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx and ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict


def _redact_pii(_, __, event_dict: dict) -> dict:
    """Last line of defence: never let raw PII reach the log pipeline."""
    for key in list(event_dict):
        if key.lower() in _PII_KEYS:
            event_dict[key] = "[REDACTED]"
    return event_dict


def configure_logging(
    service_name: str, level: str = "INFO", json_logs: bool = True, environment: str = "local"
) -> None:
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.stdlib.add_logger_name,
        timestamper,
        _add_trace_context,
        _redact_pii,
        structlog.processors.StackInfoRenderer(),
    ]
    renderer = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty())
    )
    structlog.configure(
        processors=[
            *shared,
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for noisy in ("uvicorn.access", "confluent_kafka"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(service=service_name, env=environment)


def get_logger(name: str | None = None):
    return structlog.get_logger(name)

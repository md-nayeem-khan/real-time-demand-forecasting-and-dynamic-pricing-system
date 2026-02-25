"""Pricing API (issue #16): FastAPI app factory, error model, middleware.

    uvicorn src.api.app:app --port 8000          (Swagger UI at /docs, spec at /openapi.json)

Error contract: every non-2xx body is ``{"error": {"code", "message", "request_id", "details"}}``.
A degraded price is NOT an error: 200 with ``"degraded": true``. The only 503 for pricing is
PRICING_UNAVAILABLE, when even the static base-price tier cannot answer.

Versioning: the major version is in the path (/api/v1). Additive changes (new optional fields,
new endpoints) stay in v1; a breaking change ships as /api/v2 alongside v1, and v1 responses then
carry ``Deprecation`` / ``Sunset`` headers for at least 6 months (docs/api.md).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.api import routes_admin, routes_public
from src.api.container import Container
from src.api.security import SECURITY_HEADERS, RateLimited
from src.common.config import Settings, get_settings
from src.common.logging import configure_logging, get_logger
from src.common.metrics import instrument_asgi
from src.experiments.store import ExperimentError
from src.pricing.engine import ExplainUnavailable, InvalidRequest
from src.pricing.rules import Forbidden as RuleForbidden
from src.pricing.rules import NotFound, RuleError, VersionConflict
from src.resilience import AllTiersFailed
from src.security.auth import AuthError

SERVICE = "pricing-api"
API_VERSION = "v1"
log = get_logger(__name__)

DESCRIPTION = """
Real-time dynamic pricing. Every price comes with a quote id (valid 120 s), the factors behind it
and whether a fallback produced it. Authenticate with an OAuth2 access token
(`POST /api/v1/auth/token`, client credentials) sent as `Authorization: Bearer <token>`.
"""
TAGS = [
    {"name": "pricing", "description": "Prices, quotes, explanations"},
    {"name": "forecast", "description": "Pre-computed demand forecasts"},
    {"name": "experiments", "description": "Experiment outcome events"},
    {"name": "auth", "description": "OAuth2 token endpoint"},
    {
        "name": "admin",
        "description": "Rules, overrides (kill switch), experiments, resilience status",
    },
    {"name": "privacy", "description": "GDPR access / erasure requests, compliance audit chain"},
]


def _error(
    request: Request, status: int, code: str, message: str, details=None, headers=None
) -> JSONResponse:
    body = {
        "code": code,
        "message": message,
        "request_id": getattr(request.state, "request_id", None),
    }
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        details = [
            {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return _error(request, 422, "VALIDATION_ERROR", "request validation failed", details)

    @app.exception_handler(AuthError)
    async def _auth(request: Request, exc: AuthError):
        headers = (
            {"WWW-Authenticate": 'Bearer error="invalid_token"'} if exc.status == 401 else None
        )
        return _error(request, exc.status, exc.code, str(exc), headers=headers)

    @app.exception_handler(RateLimited)
    async def _limited(request: Request, exc: RateLimited):
        retry = str(max(1, round(exc.retry_after + 0.5)))
        return _error(
            request, 429, "RATE_LIMITED", str(exc), {"scope": exc.scope}, {"Retry-After": retry}
        )

    @app.exception_handler(InvalidRequest)
    async def _invalid(request: Request, exc: InvalidRequest):
        return _error(request, 400, "INVALID_REQUEST", str(exc))

    @app.exception_handler(NotFound)
    async def _nf(request: Request, exc: NotFound):
        return _error(request, 404, "NOT_FOUND", str(exc))

    @app.exception_handler(VersionConflict)
    async def _conflict(request: Request, exc: VersionConflict):
        return _error(request, 409, "CONFLICT", str(exc))

    @app.exception_handler(RuleForbidden)
    async def _two_person(request: Request, exc: RuleForbidden):
        return _error(request, 403, "FORBIDDEN", str(exc))

    @app.exception_handler(ExperimentError)
    @app.exception_handler(RuleError)
    async def _rule(request: Request, exc: RuleError):
        return _error(request, 400, "INVALID_REQUEST", str(exc))

    @app.exception_handler(AllTiersFailed)
    async def _unavailable(request: Request, exc: AllTiersFailed):
        log.error("pricing_unavailable", errors=exc.errors)
        return _error(
            request,
            503,
            "PRICING_UNAVAILABLE",
            "no pricing tier could answer",
            headers={"Retry-After": "1"},
        )

    @app.exception_handler(ExplainUnavailable)
    async def _explain_unavailable(request: Request, exc: ExplainUnavailable):
        return _error(
            request,
            503,
            "EXPLAIN_UNAVAILABLE",
            "decision archive unavailable",
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(routes_admin.ServiceUnavailable)
    async def _svc_unavailable(request: Request, exc: Exception):
        return _error(request, 503, "SERVICE_UNAVAILABLE", str(exc), headers={"Retry-After": "30"})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("unhandled_error", path=request.url.path)
        return _error(request, 500, "INTERNAL", "internal error")


def create_app(container: Container | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or (container.settings if container else get_settings())
    configure_logging(SERVICE, settings.log_level, settings.log_json, settings.environment)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = container is None
        if owned:
            from src.api.container import build_container

            app.state.container = build_container(settings)
        await app.state.container.start()
        log.info("pricing_api_started")
        yield
        await app.state.container.close()

    app = FastAPI(
        title="Dynamic Pricing API",
        version="1.0.0",
        description=DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )
    if container is not None:
        app.state.container = container
    install_error_handlers(app)
    instrument_asgi(app, SERVICE)
    if settings.otel_enabled:
        from src.common.telemetry import instrument_fastapi, setup_tracing

        setup_tracing(SERVICE, settings.otel_exporter_otlp_endpoint, settings.environment)
        instrument_fastapi(app)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id")
        if not rid or len(rid) > 64 or not rid.replace("-", "").isalnum():
            rid = uuid.uuid4().hex  # never echo arbitrary client input into logs / headers
        request.state.request_id = rid
        structlog.contextvars.bind_contextvars(request_id=rid)
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers["X-Request-ID"] = rid
        if request.url.path.startswith("/api/"):
            response.headers["X-API-Version"] = API_VERSION
            for k, v in SECURITY_HEADERS.items():
                response.headers.setdefault(k, v)
        return response

    # added last = outermost: CORS preflights are answered before auth / rate limiting
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.api_cors_origins.split(",") if o.strip()],
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After", "X-API-Version"],
        allow_credentials=False,  # bearer tokens, no cookies
        max_age=600,
    )

    @app.get("/health", include_in_schema=False)
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready", include_in_schema=False)
    async def ready(request: Request) -> JSONResponse:
        """Ready as soon as rules are loaded (from PostgreSQL or the defaults file): every other
        dependency has a fallback, so failing readiness for it would only turn a degradation into
        an outage. Status reports what is degraded."""
        c = request.app.state.container
        snap = c.rules.snapshot
        breakers = {b["name"]: b["state"] for b in c.guards.snapshot()}
        checks = {
            "rules": "database" if snap is not None else "defaults_file",
            "breakers_open": sorted(n for n, st in breakers.items() if st == "open"),
        }
        status = "ready" if snap is not None and not checks["breakers_open"] else "degraded"
        return JSONResponse({"status": status, "checks": checks}, status_code=200)

    app.include_router(routes_public.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_admin.privacy_router)
    return app


def __getattr__(name: str):  # `uvicorn src.api.app:app` builds the app lazily (imports stay cheap)
    if name == "app":
        return create_app()
    raise AttributeError(name)

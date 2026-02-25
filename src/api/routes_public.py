"""Public endpoints: pricing, forecasts, experiment events, OAuth2 token (issues #16, #17)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse

from src.api.schemas import (
    ERRORS,
    BatchIn,
    BatchItem,
    BatchOut,
    ErrorBody,
    ExperimentEventIn,
    ExperimentEventOut,
    ExplainOut,
    ForecastOut,
    MultiHorizonOut,
    PriceOut,
    PriceRequestIn,
    QuoteConfirmOut,
    TokenOut,
)
from src.api.security import edge_limits, require
from src.forecast.store import FORECAST_TTL_S, ForecastRecord
from src.ml.config import HORIZONS_MIN
from src.pricing.engine import InvalidRequest, PriceRequest
from src.resilience import AllTiersFailed
from src.security.auth import AuthError, Principal
from src.security.pii import hash_identifier

router = APIRouter(prefix="/api/v1")
SLUG = r"^[a-z0-9][a-z0-9_-]{1,39}$"


def _to_engine(body: PriceRequestIn, request: Request) -> PriceRequest:
    c = request.app.state.container
    subject = (
        hash_identifier(body.user_id, c.settings.ingestion_hash_salt) if body.user_id else None
    )
    return PriceRequest(
        region_id=body.region_id,
        product_type=body.product_type,
        subject_hash=subject,
        horizon_minutes=body.horizon_minutes,
        explain=body.explain,
    )


# ------------------------------------------------------------------------------------ pricing
@router.post(
    "/pricing/compute",
    response_model=PriceOut,
    tags=["pricing"],
    summary="Price a ride now",
    responses={**ERRORS, 503: {"description": "PRICING_UNAVAILABLE: every fallback tier failed"}},
)
async def compute_price(
    body: PriceRequestIn, request: Request, _: Principal = Depends(require("pricing:read"))
) -> PriceOut:
    # the decision's request_id is always server-generated: X-Request-ID is client input (tracing
    # only), and reusing it as the explain key would let one client overwrite another's record
    d = await request.app.state.container.engine.compute(_to_engine(body, request))
    return PriceOut.of(d)


@router.post(
    "/pricing/batch",
    response_model=BatchOut,
    tags=["pricing"],
    summary="Price up to API_BATCH_MAX rides in one call (partial success)",
    responses={**ERRORS, 413: {"description": "Too many items"}},
)
async def compute_batch(
    body: BatchIn, request: Request, _: Principal = Depends(require("pricing:read"))
) -> BatchOut | JSONResponse:
    c = request.app.state.container
    limit = c.settings.api_batch_max
    if len(body.requests) > limit:
        from src.api.app import _error

        return _error(request, 413, "BATCH_TOO_LARGE", f"at most {limit} requests per batch")

    async def one(i: int, item: PriceRequestIn) -> BatchItem:
        try:
            return BatchItem(
                index=i,
                ok=True,
                result=PriceOut.of(await c.engine.compute(_to_engine(item, request))),
            )
        except InvalidRequest as exc:
            return BatchItem(
                index=i, ok=False, error=ErrorBody(code="INVALID_REQUEST", message=str(exc))
            )
        except AllTiersFailed:
            return BatchItem(
                index=i,
                ok=False,
                error=ErrorBody(code="PRICING_UNAVAILABLE", message="no tier answered"),
            )

    # items for the same (region, product) coalesce in the price cache's single-flight
    return BatchOut(
        results=list(await asyncio.gather(*(one(i, it) for i, it in enumerate(body.requests))))
    )


@router.get(
    "/pricing/explain",
    response_model=ExplainOut,
    tags=["pricing"],
    summary="Why was this price charged? (by request id)",
    responses={**ERRORS, 404: {"description": "Unknown request id"}},
)
async def explain_price(
    request: Request,
    request_id: Annotated[str, Query(min_length=8, max_length=64)],
    _: Principal = Depends(require("pricing:explain")),
) -> ExplainOut:
    d = await request.app.state.container.engine.explain(request_id)
    if d is None:
        from src.pricing.rules import NotFound

        raise NotFound(f"no decision with request_id {request_id}")
    return ExplainOut.of(d)


@router.post(
    "/pricing/quotes/{quote_id}/confirm",
    response_model=QuoteConfirmOut,
    tags=["pricing"],
    summary="Confirm a quote at booking time (FR-8: 120 s validity, +5% tolerance)",
    responses=ERRORS,
)
async def confirm_quote(
    quote_id: str,
    request: Request,
    user_id: str | None = None,
    _: Principal = Depends(require("pricing:read")),
) -> QuoteConfirmOut:
    c = request.app.state.container
    subject = hash_identifier(user_id, c.settings.ingestion_hash_salt) if user_id else None
    check = await c.engine.confirm_quote(quote_id, subject)
    return QuoteConfirmOut(
        status=check.status,
        quote_id=quote_id,
        price=check.price,
        new_quote=PriceOut.of(check.decision) if check.decision is not None else None,
    )


# ------------------------------------------------------------------------------------ experiments
@router.post(
    "/experiments/events",
    response_model=ExperimentEventOut,
    tags=["experiments"],
    summary="Report an impression / click / conversion for an experiment-priced quote",
    responses={**ERRORS, 404: {"description": "Unknown or expired quote"}},
)
async def experiment_event(
    body: ExperimentEventIn, request: Request, _: Principal = Depends(require("events:write"))
) -> ExperimentEventOut | JSONResponse:
    from src.api.app import _error

    c = request.app.state.container
    quote = await c.engine.quotes.fetch(body.quote_id)
    if quote is None:
        return _error(request, 404, "NOT_FOUND", "unknown or expired quote")
    if not quote.experiment_id:
        return ExperimentEventOut(recorded=False)
    if body.revenue is not None and body.event != "conversion":
        raise InvalidRequest("revenue is only valid on a conversion")
    recorded = await c.events.record(body.event, quote, body.revenue)
    return ExperimentEventOut(recorded=recorded, duplicate=not recorded)


# ------------------------------------------------------------------------------------ forecast
def _fc_out(rec: ForecastRecord, source: str, now: float) -> ForecastOut:
    return ForecastOut(
        region_id=rec.region_id, product_type=rec.product_type, horizon_minutes=rec.horizon_minutes,
        demand=rec.demand, lower=rec.lower, upper=rec.upper, confidence=rec.confidence,
        demand_score=rec.demand_score, model_version=rec.model_version,
        computed_at=datetime.fromtimestamp(rec.computed_at_ms / 1000, UTC),
        age_seconds=round(rec.age_seconds(now), 1), source=source,
    )  # fmt: skip


async def _forecasts(request: Request, region_id: str, product_type: str, horizons: list[int]):
    c = request.app.state.container
    if c.forecasts is None:
        raise AllTiersFailed("forecast_api", {"store": "not configured"})
    engine = c.engine
    engine._validate(PriceRequest(region_id, product_type))  # same region / product validation
    guard = c.guards["forecast_store"]
    now = engine.clock()
    fresh = await guard.call(lambda: c.forecasts.get_many(region_id, product_type, horizons))
    got = {
        r.horizon_minutes: _fc_out(r, "fresh", now)
        for r in fresh
        if r.age_seconds(now) <= FORECAST_TTL_S
    }
    if len(got) < len(horizons):
        for r in await guard.call(lambda: c.forecasts.last_known_good(region_id, product_type)):
            if (
                r.horizon_minutes in horizons
                and r.horizon_minutes not in got
                and r.age_seconds(now) <= 600
            ):
                got[r.horizon_minutes] = _fc_out(r, "last_known_good", now)
    return got


@router.get(
    "/forecast/demand",
    response_model=ForecastOut,
    tags=["forecast"],
    summary="Demand forecast for one horizon",
    responses={**ERRORS, 404: {"description": "No forecast available"}},
)
async def forecast_demand(
    request: Request,
    region_id: Annotated[str, Query(pattern=SLUG)],
    product_type: Annotated[str, Query(pattern=SLUG)] = "standard_ride",
    horizon_minutes: Annotated[int, Query()] = 5,
    _: Principal = Depends(require("forecast:read")),
) -> ForecastOut:
    if horizon_minutes not in HORIZONS_MIN:
        raise InvalidRequest(f"horizon_minutes must be one of {HORIZONS_MIN}")
    got = await _forecasts(request, region_id, product_type, [horizon_minutes])
    if horizon_minutes not in got:
        from src.pricing.rules import NotFound

        raise NotFound("no forecast available for this region / product / horizon")
    return got[horizon_minutes]


@router.get(
    "/forecast/multi-horizon",
    response_model=MultiHorizonOut,
    tags=["forecast"],
    summary="Demand forecasts for every horizon (1, 5, 15, 30, 60 min)",
    responses=ERRORS,
)
async def forecast_multi(
    request: Request,
    region_id: Annotated[str, Query(pattern=SLUG)],
    product_type: Annotated[str, Query(pattern=SLUG)] = "standard_ride",
    _: Principal = Depends(require("forecast:read")),
) -> MultiHorizonOut:
    got = await _forecasts(request, region_id, product_type, list(HORIZONS_MIN))
    return MultiHorizonOut(
        region_id=region_id,
        product_type=product_type,
        forecasts=[got[h] for h in HORIZONS_MIN if h in got],
        missing_horizons=[h for h in HORIZONS_MIN if h not in got],
    )


# ------------------------------------------------------------------------------------ auth
@router.post(
    "/auth/token",
    response_model=TokenOut,
    tags=["auth"],
    summary="OAuth2 token endpoint (client_credentials | refresh_token), form-encoded",
    responses={400: ERRORS[400], 401: ERRORS[401], 429: ERRORS[429]},
    dependencies=[Depends(edge_limits)],
)
async def token(
    request: Request,
    grant_type: Annotated[str, Form()],
    client_id: Annotated[str | None, Form()] = None,
    client_secret: Annotated[str | None, Form()] = None,
    refresh_token: Annotated[str | None, Form()] = None,
) -> TokenOut:
    from src.common import metrics

    c = request.app.state.container
    if grant_type == "client_credentials":
        if not client_id or not client_secret:
            raise InvalidRequest("client_id and client_secret are required")
        try:
            # scrypt is deliberately slow (~50 ms): keep it off the event loop
            client = await asyncio.to_thread(c.clients.authenticate, client_id, client_secret)
        except AuthError:
            metrics.AUTH_EVENTS.labels("token", "denied").inc()
            raise
        metrics.AUTH_EVENTS.labels("token", "ok").inc()
        pair = await c.tokens.issue_pair(client.client_id, client.roles)
    elif grant_type == "refresh_token":
        if not refresh_token:
            raise InvalidRequest("refresh_token is required")
        pair = await c.tokens.refresh(refresh_token)
    else:
        raise InvalidRequest("grant_type must be client_credentials or refresh_token")
    return TokenOut(
        access_token=pair.access_token,
        expires_in=pair.expires_in,
        refresh_token=pair.refresh_token,
        scope=pair.scope,
    )


@router.post(
    "/auth/revoke", status_code=204, tags=["auth"], summary="Revoke a refresh token (logout)"
)
async def revoke(
    request: Request, token: Annotated[str, Form()], _edge: None = Depends(edge_limits)
) -> None:
    await request.app.state.container.tokens.revoke(token)  # RFC 7009: 204 even if unknown

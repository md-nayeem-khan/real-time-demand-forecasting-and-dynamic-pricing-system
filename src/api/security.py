"""Request-level security for the pricing API (issue #17): bearer auth + RBAC dependency, rate
limiting (global / per IP / per user, Redis token buckets), CORS and security headers."""

from __future__ import annotations

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.common import metrics
from src.common.logging import get_logger
from src.security.auth import AuthError, Principal

log = get_logger(__name__)
bearer = HTTPBearer(
    auto_error=False, description="OAuth2 access token from POST /api/v1/auth/token"
)


class RateLimited(Exception):
    def __init__(self, scope: str, retry_after: float):
        super().__init__(f"rate limit exceeded ({scope})")
        self.scope = scope
        self.retry_after = retry_after


async def check_limit(
    request: Request, scope: str, key: str, capacity: int, per_seconds: float
) -> None:
    """Redis token bucket shared by every replica; on Redis failure a pod-local bucket with the
    same limits takes over (config/resilience.yaml: cache -> rate limiting falls back pod-local)."""
    c = request.app.state.container
    try:
        if c.limiter is None:
            raise ConnectionError("no shared limiter")
        decision = await c.guards["cache"].call(lambda: c.limiter.check(key, capacity, per_seconds))
    except Exception:  # noqa: BLE001
        decision = await c.local_limiter.check(key, capacity, per_seconds)
    if not decision.allowed:
        metrics.RATE_LIMITED.labels(scope).inc()
        raise RateLimited(scope, decision.retry_after)


def client_ip(request: Request) -> str:
    # uvicorn --proxy-headers (trusting only the gateway) already resolved X-Forwarded-For
    return request.client.host if request.client else "unknown"


async def edge_limits(request: Request) -> None:
    """Global + per-IP limits: run before authentication, so they also shield the token endpoint."""
    s = request.app.state.container.settings
    await check_limit(request, "global", "global", s.api_rate_limit_global_per_sec, 1.0)
    await check_limit(request, "ip", f"ip:{client_ip(request)}", s.api_rate_limit_ip_per_min, 60.0)


def require(scope: str):
    """Dependency: valid access token carrying ``scope`` (via its roles) + per-user rate limit."""

    async def dep(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
        _edge: None = Depends(edge_limits),
    ) -> Principal:
        if creds is None or creds.scheme.lower() != "bearer":
            metrics.AUTH_EVENTS.labels("verify", "invalid").inc()
            raise AuthError("missing bearer token")
        principal = request.app.state.container.tokens.verify(creds.credentials)
        principal.require(scope)
        s = request.app.state.container.settings
        await check_limit(
            request, "user", f"user:{principal.subject}", s.api_rate_limit_user_per_min, 60.0
        )
        request.state.principal = principal
        return principal

    return dep


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",  # prices and tokens must never sit in shared caches
}

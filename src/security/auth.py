"""API authentication and authorisation (issue #17).

* OAuth2 token endpoint, two grants:
    client_credentials  service / app clients from the client registry (scrypt-hashed secrets)
    refresh_token       exchange a refresh token for a new access + refresh pair
* access tokens: JWT (HS256 by default), 15 min, header ``kid`` names the signing key. The
  keyring holds several keys: rotation = add a key, make it active, drop the old one after one
  access-token lifetime. Verification accepts any key still in the ring.
* refresh tokens: opaque random strings, stored ONLY as a SHA-256 hash, one-time use. Each use
  rotates it; presenting an already-used token means it leaked -> the whole token family is
  revoked (refresh-token reuse detection, RFC 9700 4.14.2).
* RBAC: roles in the token, scopes derived from roles server-side (a token cannot grant itself
  more than its roles allow).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import jwt
import yaml

from src.common import metrics
from src.common.logging import get_logger

log = get_logger(__name__)

ROLE_SCOPES: dict[str, frozenset[str]] = {
    # riders' app backend / partner services: price, confirm quotes, report experiment events
    "service": frozenset({"pricing:read", "pricing:explain", "forecast:read", "events:write"}),
    "viewer": frozenset({"pricing:read", "forecast:read"}),
    "analyst": frozenset(
        {
            "pricing:read",
            "pricing:explain",
            "forecast:read",
            "rules:read",
            "experiments:read",
            "audit:read",
        }
    ),
    "pricing_admin": frozenset(
        {
            "pricing:read", "pricing:explain", "forecast:read", "rules:read", "rules:write",
            "overrides:write", "experiments:read", "experiments:write", "audit:read",
        }  # fmt: skip
    ),
    # on-call: kill switch / overrides and resilience status, but no rule or experiment edits
    "ops": frozenset(
        {
            "pricing:read",
            "pricing:explain",
            "forecast:read",
            "rules:read",
            "overrides:write",
            "ops:read",
        }
    ),
    "privacy_officer": frozenset({"privacy:write", "audit:read"}),
}


class AuthError(Exception):
    status = 401
    code = "UNAUTHORIZED"


class Forbidden(AuthError):
    status = 403
    code = "FORBIDDEN"


def scopes_for(roles: list[str] | tuple[str, ...]) -> frozenset[str]:
    out: set[str] = set()
    for r in roles:
        out |= ROLE_SCOPES.get(r, frozenset())
    return frozenset(out)


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: tuple[str, ...]
    scopes: frozenset[str]
    token_id: str | None = None

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            metrics.AUTH_EVENTS.labels("rbac", "denied").inc()
            raise Forbidden(f"missing scope '{scope}'")


# ------------------------------------------------------------------------------------ keys
@dataclass
class Keyring:
    active: str
    keys: dict[str, str]

    def __post_init__(self) -> None:
        if self.active not in self.keys:
            raise ValueError("active key id not in keyring")
        for kid, secret in self.keys.items():
            if len(secret.encode()) < 32:
                raise ValueError(f"JWT key '{kid}' is shorter than 32 bytes")

    @classmethod
    def from_json(cls, raw: str) -> Keyring:
        d = json.loads(raw)
        return cls(d["active"], dict(d["keys"]))


# ------------------------------------------------------------------------------------ clients
def hash_secret(secret: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(secret.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_secret(secret: str, stored: str) -> bool:
    try:
        algo, salt_b64, dk_b64 = stored.split("$")
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    expected = hash_secret(secret, base64.b64decode(salt_b64)).split("$")[2]
    return hmac.compare_digest(expected, dk_b64)


@dataclass(frozen=True)
class Client:
    client_id: str
    secret_hash: str
    roles: tuple[str, ...]
    description: str = ""


class ClientRegistry:
    """config/security/dev_clients.yaml locally; in production the file is mounted from Vault."""

    def __init__(self, clients: list[Client]):
        self.clients = {c.client_id: c for c in clients}
        unknown = {r for c in clients for r in c.roles} - set(ROLE_SCOPES)
        if unknown:
            raise ValueError(f"unknown roles in client registry: {sorted(unknown)}")

    @classmethod
    def from_file(cls, path: str | Path) -> ClientRegistry:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(
            [
                Client(
                    c["client_id"], c["secret_hash"], tuple(c["roles"]), c.get("description", "")
                )
                for c in raw.get("clients", [])
            ]
        )

    def authenticate(self, client_id: str, secret: str) -> Client:
        c = self.clients.get(client_id)
        # constant work whether or not the client exists: no client-id enumeration by timing
        ok = verify_secret(secret, c.secret_hash if c else hash_secret("x"))
        if c is None or not ok:
            raise AuthError("invalid client credentials")
        return c


# ------------------------------------------------------------------------------------ refresh store
class RefreshStore:
    """Redis (async) or in-memory. Keys:
    rt:{sha256(token)}  JSON {sub, roles, family, exp, used}   EX = refresh TTL
    rtf:{family}        "revoked"                              EX = refresh TTL
    """

    def __init__(self, redis=None):
        self.redis = redis
        self._mem: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    async def get(self, key: str) -> str | None:
        if self.redis is not None:
            v = await self.redis.get(key)
            return v.decode() if isinstance(v, bytes) else v
        with self._lock:
            item = self._mem.get(key)
            if item is None or item[0] < time.time():
                return None
            return item[1]

    async def set(self, key: str, value: str, ttl: int) -> None:
        if self.redis is not None:
            await self.redis.set(key, value, ex=ttl)
            return
        with self._lock:
            self._mem[key] = (time.time() + ttl, value)

    async def mark_used(self, key: str, record: dict, ttl: int) -> bool:
        """Atomically flip used=false -> true. False when someone already used it."""
        if self.redis is not None:
            lua = (
                "local v = redis.call('GET', KEYS[1]); if not v then return 0 end;"
                " local d = cjson.decode(v); if d['used'] then return 0 end;"
                " d['used'] = true; redis.call('SET', KEYS[1], cjson.encode(d), 'KEEPTTL'); return 1"
            )
            return bool(await self.redis.eval(lua, 1, key))
        with self._lock:
            item = self._mem.get(key)
            if item is None:
                return False
            d = json.loads(item[1])
            if d.get("used"):
                return False
            d["used"] = True
            self._mem[key] = (item[0], json.dumps(d))
            return True


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "Bearer"
    scope: str = ""


class TokenService:
    def __init__(
        self,
        keyring: Keyring,
        *,
        issuer: str,
        audience: str,
        algorithm: str = "HS256",
        access_ttl: int = 900,
        refresh_ttl: int = 7 * 24 * 3600,
        store: RefreshStore | None = None,
        clock=time.time,
        leeway: int = 30,
    ):
        if algorithm not in ("HS256", "HS384", "HS512"):
            raise ValueError("only HMAC algorithms are configured for the keyring")
        self.keyring = keyring
        self.issuer = issuer
        self.audience = audience
        self.algorithm = algorithm
        self.access_ttl = access_ttl
        self.refresh_ttl = refresh_ttl
        self.store = store or RefreshStore()
        self.clock = clock
        self.leeway = leeway

    # -------------------------------------------------------------- access tokens
    def issue_access(self, subject: str, roles: tuple[str, ...]) -> str:
        now = int(self.clock())
        claims = {
            "iss": self.issuer, "aud": self.audience, "sub": subject, "roles": list(roles),
            "iat": now, "nbf": now, "exp": now + self.access_ttl, "jti": uuid.uuid4().hex, "typ": "access",
        }  # fmt: skip
        kid = self.keyring.active
        return jwt.encode(
            claims, self.keyring.keys[kid], algorithm=self.algorithm, headers={"kid": kid}
        )

    def verify(self, token: str) -> Principal:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            metrics.AUTH_EVENTS.labels("verify", "invalid").inc()
            raise AuthError("malformed token") from exc
        key = self.keyring.keys.get(kid or "")
        if key is None:
            metrics.AUTH_EVENTS.labels("verify", "invalid").inc()
            raise AuthError("unknown signing key")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[self.algorithm],  # pinned: no alg=none / algorithm confusion
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={"require": ["exp", "iat", "sub", "aud", "iss", "jti"]},
                # exp / nbf are checked against the wall clock (the injected clock only issues)
            )
        except jwt.ExpiredSignatureError as exc:
            metrics.AUTH_EVENTS.labels("verify", "expired").inc()
            raise AuthError("token expired") from exc
        except jwt.PyJWTError as exc:
            metrics.AUTH_EVENTS.labels("verify", "invalid").inc()
            raise AuthError("invalid token") from exc
        if claims.get("typ") != "access":
            raise AuthError("not an access token")
        roles = tuple(r for r in claims.get("roles", []) if r in ROLE_SCOPES)
        metrics.AUTH_EVENTS.labels("verify", "ok").inc()
        return Principal(claims["sub"], roles, scopes_for(roles), claims["jti"])

    # -------------------------------------------------------------- refresh tokens
    @staticmethod
    def _rt_key(token: str) -> str:
        return "rt:" + hashlib.sha256(token.encode()).hexdigest()

    async def _new_refresh(self, subject: str, roles: tuple[str, ...], family: str) -> str:
        token = secrets.token_urlsafe(32)
        record = {
            "sub": subject,
            "roles": list(roles),
            "family": family,
            "exp": self.clock() + self.refresh_ttl,
            "used": False,
        }
        await self.store.set(self._rt_key(token), json.dumps(record), self.refresh_ttl)
        return token

    async def issue_pair(
        self, subject: str, roles: tuple[str, ...], family: str | None = None
    ) -> TokenPair:
        refresh = await self._new_refresh(subject, roles, family or uuid.uuid4().hex)
        return TokenPair(
            self.issue_access(subject, roles),
            refresh,
            self.access_ttl,
            scope=" ".join(sorted(scopes_for(roles))),
        )

    async def refresh(self, token: str) -> TokenPair:
        key = self._rt_key(token)
        raw = await self.store.get(key)
        if raw is None:
            metrics.AUTH_EVENTS.labels("refresh", "invalid").inc()
            raise AuthError("invalid refresh token")
        record = json.loads(raw)
        family = record["family"]
        if await self.store.get(f"rtf:{family}") == "revoked":
            metrics.AUTH_EVENTS.labels("refresh", "denied").inc()
            raise AuthError("refresh token revoked")
        if record.get("used") or not await self.store.mark_used(key, record, self.refresh_ttl):
            # reuse: an attacker or the victim holds a copy -> kill the whole family
            await self.store.set(f"rtf:{family}", "revoked", self.refresh_ttl)
            metrics.AUTH_EVENTS.labels("refresh", "reuse").inc()
            log.warning("refresh_token_reuse_detected", subject=record["sub"], family=family)
            raise AuthError("refresh token reuse detected; session revoked")
        metrics.AUTH_EVENTS.labels("refresh", "ok").inc()
        return await self.issue_pair(record["sub"], tuple(record["roles"]), family)

    async def revoke(self, token: str) -> None:
        raw = await self.store.get(self._rt_key(token))
        if raw is not None:
            await self.store.set(f"rtf:{json.loads(raw)['family']}", "revoked", self.refresh_ttl)


def _cli() -> None:
    import argparse
    import getpass

    p = argparse.ArgumentParser(description="Hash an API client secret for the client registry")
    p.add_argument("--secret", help="omit to be prompted (keeps it out of shell history)")
    a = p.parse_args()
    print(hash_secret(a.secret or getpass.getpass("client secret: ")))


if __name__ == "__main__":
    _cli()

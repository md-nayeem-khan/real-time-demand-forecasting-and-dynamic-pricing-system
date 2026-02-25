"""Model version management: champion / canary rollout, A/B arms, automatic rollback (issue #11).

Rollout lifecycle (``policy.stages`` = 5% -> 25% -> 100% by default)::

    idle --start_canary(v)--> canary@5% --healthy for min_stage_seconds--> canary@25% --> canary@100%
         --healthy--> promoted (champion = v, previous = old champion)
    any canary stage --unhealthy--> rolled_back (canary removed, 0% traffic, reason recorded)

"Healthy" is judged on the canary's OWN live traffic against absolute limits and against the
champion serving the same period: error rate, P99 latency, and prediction divergence (the canary
is shadow-scored on a sample of champion requests; a canary whose forecasts differ from the
champion's by more than ``max_divergence`` on average is suspicious even if it never errors).

Traffic splitting hashes a STABLE routing key (``region:product`` for the refresher, a hashed user
id for user-facing callers), salted with the canary version: the same key always lands on the
same model during a rollout (consistent forecasts per region), and each new canary samples a
different slice of keys.

The state lives in a shared store (Redis; a JSON file locally) with compare-and-set on a revision
number, so every pod routes identically and two pods cannot both apply a transition. Each pod
evaluates health from its own traffic; any pod may roll back (idempotent), and promotions race
safely through CAS.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from src.common import metrics
from src.common.logging import get_logger

log = get_logger(__name__)
BUCKETS = 10_000  # 0.01% resolution


def bucket(key: str, salt: str = "") -> int:
    digest = hashlib.sha256(f"{salt}:{key}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


# ---------------------------------------------------------------------------- state
@dataclass
class ABArm:
    name: str
    version: str
    percent: float


@dataclass
class ModelABTest:
    test_id: str
    arms: list[ABArm]
    salt: str = ""

    def __post_init__(self) -> None:
        total = sum(a.percent for a in self.arms)
        if len(self.arms) < 2 or abs(total - 100.0) > 1e-6 or any(a.percent < 0 for a in self.arms):
            raise ValueError("an A/B test needs >= 2 arms whose percents sum to 100")


@dataclass
class RolloutState:
    model_name: str = "demand-forecaster"
    champion: str | None = None
    previous: str | None = None
    canary: str | None = None
    canary_percent: float = 0.0
    stage_index: int = -1
    stage: str = "idle"  # idle | canary | promoted | rolled_back
    stage_started_at: float = 0.0
    last_change_reason: str = ""
    updated_at: float = 0.0
    updated_by: str = "system"
    revision: int = 0
    ab_test: ModelABTest | None = None
    history: list[dict] = field(default_factory=list)  # last transitions, newest last

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | bytes) -> RolloutState:
        d = json.loads(raw)
        ab = d.pop("ab_test", None)
        st = cls(**d)
        if ab:
            st.ab_test = ModelABTest(
                ab["test_id"], [ABArm(**a) for a in ab["arms"]], ab.get("salt", "")
            )
        return st

    def routed_versions(self) -> set[str]:
        out = {v for v in (self.champion, self.canary, self.previous) if v}
        if self.ab_test:
            out |= {a.version for a in self.ab_test.arms}
        return out


@dataclass(frozen=True)
class RolloutPolicy:
    stages: tuple[float, ...] = (5.0, 25.0, 100.0)
    min_stage_seconds: float = 600.0
    min_requests_per_stage: int = 200
    min_requests_for_judgement: int = 50  # never roll back on a handful of requests
    max_error_rate: float = 0.02
    max_p99_latency_ms: float = 50.0
    max_latency_ratio: float = 1.5  # canary P99 may not exceed 1.5x the champion's
    max_divergence: float = 0.20  # mean |canary - champion| / champion on shadow-scored rows
    min_divergence_samples: int = 30
    stats_window_seconds: float = 600.0

    def __post_init__(self) -> None:
        if not self.stages or list(self.stages) != sorted(self.stages) or self.stages[-1] != 100:
            raise ValueError("stages must be increasing and end at 100")


# ---------------------------------------------------------------------------- live stats
class VersionStats:
    def __init__(self, window_seconds: float, clock: Callable[[], float]):
        self.window = window_seconds
        self._clock = clock
        self._calls: deque[tuple[float, bool, float]] = deque()
        self._divergence: deque[tuple[float, float]] = deque()
        self._lock = threading.Lock()

    def _trim(self, now: float) -> None:
        horizon = now - self.window
        while self._calls and self._calls[0][0] < horizon:
            self._calls.popleft()
        while self._divergence and self._divergence[0][0] < horizon:
            self._divergence.popleft()

    def record(self, ok: bool, latency_s: float) -> None:
        with self._lock:
            now = self._clock()
            self._calls.append((now, ok, latency_s))
            self._trim(now)

    def record_divergence(self, rel_diff: float) -> None:
        with self._lock:
            now = self._clock()
            self._divergence.append((now, rel_diff))
            self._trim(now)

    def summary(self, since: float = 0.0) -> dict:
        with self._lock:
            self._trim(self._clock())
            calls = [c for c in self._calls if c[0] >= since]
            div = [d for t, d in self._divergence if t >= since]
        n = len(calls)
        lat = sorted(c[2] for c in calls if c[1])
        p99 = lat[min(len(lat) - 1, int(0.99 * len(lat)))] * 1000 if lat else 0.0
        return {
            "requests": n,
            "error_rate": (sum(1 for c in calls if not c[1]) / n) if n else 0.0,
            "p99_ms": p99,
            "divergence": (sum(div) / len(div)) if div else None,
            "divergence_samples": len(div),
        }


# ---------------------------------------------------------------------------- stores
class RolloutStore(Protocol):
    def load(self) -> RolloutState | None: ...

    def save(self, state: RolloutState, expected_revision: int) -> bool:
        """Compare-and-set: write only if the stored revision is still ``expected_revision``."""


class MemoryRolloutStore:
    def __init__(self, state: RolloutState | None = None):
        self._raw = state.to_json() if state else None
        self._lock = threading.Lock()

    def load(self) -> RolloutState | None:
        with self._lock:
            return RolloutState.from_json(self._raw) if self._raw else None

    def save(self, state: RolloutState, expected_revision: int) -> bool:
        with self._lock:
            current = RolloutState.from_json(self._raw).revision if self._raw else 0
            if current != expected_revision:
                return False
            self._raw = state.to_json()
            return True


class FileRolloutStore:
    """Local development: a JSON file. CAS is process-local (one inference container locally)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> RolloutState | None:
        try:
            return RolloutState.from_json(self.path.read_text("utf-8"))
        except FileNotFoundError:
            return None

    def save(self, state: RolloutState, expected_revision: int) -> bool:
        with self._lock:
            cur = self.load()
            if (cur.revision if cur else 0) != expected_revision:
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(state.to_json(), "utf-8")
            tmp.replace(self.path)
            return True


class RedisRolloutStore:
    """Shared by every pod. CAS via WATCH/MULTI on one key (legal on Redis Cluster too)."""

    def __init__(self, client, key: str = "model:rollout:demand-forecaster"):
        self.r = client
        self.key = key

    def load(self) -> RolloutState | None:
        raw = self.r.get(self.key)
        return RolloutState.from_json(raw) if raw else None

    def save(self, state: RolloutState, expected_revision: int) -> bool:
        import redis

        with self.r.pipeline() as pipe:
            try:
                pipe.watch(self.key)
                raw = pipe.get(self.key)
                current = RolloutState.from_json(raw).revision if raw else 0
                if current != expected_revision:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.set(self.key, state.to_json())
                pipe.execute()
                return True
            except redis.WatchError:
                return False


# ---------------------------------------------------------------------------- controller
@dataclass(frozen=True)
class Decision:
    action: str  # none | advance | promote | rollback
    reason: str = ""


class RolloutController:
    def __init__(
        self,
        store: RolloutStore,
        policy: RolloutPolicy | None = None,
        *,
        clock: Callable[[], float] = time.time,
        on_transition: Callable[[RolloutState, str], None] | None = None,
    ):
        self.store = store
        self.policy = policy or RolloutPolicy()
        self._clock = clock
        self._on_transition = on_transition
        self._stats: dict[str, VersionStats] = {}
        self._lock = threading.Lock()
        self.state = store.load() or RolloutState()
        self._publish()

    # ---------------------------------------------------------------- routing
    def route(self, routing_key: str, pinned: str | None = None) -> tuple[str, str]:
        st = self.state
        if pinned:
            return pinned, "pinned"
        if st.ab_test:
            b = bucket(routing_key, f"ab:{st.ab_test.test_id}:{st.ab_test.salt}")
            edge = 0.0
            for arm in st.ab_test.arms:
                edge += arm.percent * BUCKETS / 100.0
                if b < edge:
                    return arm.version, f"ab:{st.ab_test.test_id}:{arm.name}"
            arm = st.ab_test.arms[-1]
            return arm.version, f"ab:{st.ab_test.test_id}:{arm.name}"
        if (
            st.canary
            and st.canary_percent > 0
            and bucket(routing_key, f"canary:{st.canary}") < st.canary_percent * BUCKETS / 100.0
        ):
            return st.canary, "canary"
        if not st.champion:
            raise LookupError("no champion model configured")
        return st.champion, "champion"

    def shadow_target(self, served_variant: str) -> str | None:
        """A canary to shadow-score on champion traffic (divergence check), if any."""
        st = self.state
        if served_variant == "champion" and st.canary and st.stage == "canary":
            return st.canary
        return None

    # ---------------------------------------------------------------- stats
    def stats(self, version: str) -> VersionStats:
        with self._lock:
            if version not in self._stats:
                self._stats[version] = VersionStats(self.policy.stats_window_seconds, self._clock)
            return self._stats[version]

    def record(self, version: str, ok: bool, latency_s: float) -> None:
        self.stats(version).record(ok, latency_s)

    def record_divergence(self, version: str, rel_diff: float) -> None:
        self.stats(version).record_divergence(rel_diff)

    # ---------------------------------------------------------------- evaluation
    def evaluate(self) -> Decision:
        st, p = self.state, self.policy
        if st.stage != "canary" or not st.canary:
            return Decision("none")
        since = st.stage_started_at
        c = self.stats(st.canary).summary(since)
        champ = self.stats(st.champion).summary(since) if st.champion else None
        if c["requests"] >= p.min_requests_for_judgement:
            if c["error_rate"] > p.max_error_rate:
                return Decision(
                    "rollback", f"error rate {c['error_rate']:.2%} > {p.max_error_rate:.2%}"
                )
            limit = p.max_p99_latency_ms
            if champ and champ["requests"] >= p.min_requests_for_judgement and champ["p99_ms"]:
                limit = max(limit, champ["p99_ms"] * p.max_latency_ratio)
            if c["p99_ms"] > limit:
                return Decision("rollback", f"P99 {c['p99_ms']:.1f}ms > {limit:.1f}ms")
        if (
            c["divergence"] is not None
            and c["divergence_samples"] >= p.min_divergence_samples
            and c["divergence"] > p.max_divergence
        ):
            return Decision(
                "rollback",
                f"forecasts diverge {c['divergence']:.1%} from champion (> {p.max_divergence:.0%})",
            )
        elapsed = self._clock() - since
        if elapsed >= p.min_stage_seconds and c["requests"] >= p.min_requests_per_stage:
            if st.stage_index >= len(p.stages) - 1:
                return Decision("promote", f"healthy at 100% for {elapsed:.0f}s")
            return Decision("advance", f"healthy at {st.canary_percent:g}% for {elapsed:.0f}s")
        return Decision("none")

    def tick(self) -> Decision:
        """Refresh shared state, evaluate, apply. Called periodically by the server."""
        self.refresh()
        d = self.evaluate()
        if d.action == "advance":
            self._advance(d.reason)
        elif d.action == "promote":
            self.promote(d.reason)
        elif d.action == "rollback":
            self.rollback(d.reason)
        return d

    # ---------------------------------------------------------------- transitions
    def refresh(self) -> RolloutState:
        loaded = self.store.load()
        if loaded and loaded.revision != self.state.revision:
            self.state = loaded
            self._publish()
        return self.state

    def _commit(
        self, mutate: Callable[[RolloutState], None], action: str, reason: str, actor: str
    ) -> bool:
        for _ in range(3):  # CAS retry: another pod may have just written
            base = self.store.load() or RolloutState()
            new = RolloutState.from_json(base.to_json())
            mutate(new)
            now = self._clock()
            new.revision = base.revision + 1
            new.updated_at = now
            new.updated_by = actor
            new.last_change_reason = reason
            new.history = (
                base.history
                + [
                    {
                        "at": datetime.fromtimestamp(now, UTC).isoformat(),
                        "action": action,
                        "reason": reason,
                        "actor": actor,
                        "champion": new.champion,
                        "canary": new.canary,
                        "canary_percent": new.canary_percent,
                    }
                ]
            )[-20:]
            if self.store.save(new, base.revision):
                self.state = new
                self._publish()
                metrics.ROLLOUT_EVENTS.labels(action).inc()
                log.warning(
                    "model_rollout",
                    action=action,
                    reason=reason,
                    actor=actor,
                    champion=new.champion,
                    canary=new.canary,
                    canary_percent=new.canary_percent,
                )
                if self._on_transition:
                    try:
                        self._on_transition(new, action)
                    except Exception:  # noqa: BLE001 -- audit recording must not undo a rollback
                        log.exception("rollout_transition_hook_failed")
                return True
        return False

    def set_champion(
        self, version: str, reason: str = "initial champion", actor: str = "system"
    ) -> bool:
        def m(s: RolloutState) -> None:
            if s.champion and s.champion != version:
                s.previous = s.champion
            s.champion = version

        return self._commit(m, "set_champion", reason, actor)

    def start_canary(
        self, version: str, reason: str = "new candidate", actor: str = "system"
    ) -> bool:
        if not self.state.champion:
            raise ValueError("cannot canary without a champion; use set_champion")
        if version == self.state.champion:
            raise ValueError("canary version is already the champion")

        def m(s: RolloutState) -> None:
            s.canary = version
            s.stage, s.stage_index = "canary", 0
            s.canary_percent = self.policy.stages[0]
            s.stage_started_at = self._clock()

        return self._commit(m, "start", reason, actor)

    def _advance(self, reason: str) -> bool:
        def m(s: RolloutState) -> None:
            s.stage_index = min(s.stage_index + 1, len(self.policy.stages) - 1)
            s.canary_percent = self.policy.stages[s.stage_index]
            s.stage_started_at = self._clock()

        return self._commit(m, "advance", reason, "rollout-controller")

    def promote(self, reason: str = "manual promotion", actor: str = "rollout-controller") -> bool:
        def m(s: RolloutState) -> None:
            if not s.canary:
                return
            s.previous, s.champion = s.champion, s.canary
            s.canary, s.canary_percent, s.stage_index = None, 0.0, -1
            s.stage = "promoted"

        return self._commit(m, "promote", reason, actor)

    def rollback(self, reason: str, actor: str = "rollout-controller") -> bool:
        """Abort the canary: all traffic back to the champion immediately."""

        def m(s: RolloutState) -> None:
            s.canary, s.canary_percent, s.stage_index = None, 0.0, -1
            s.stage = "rolled_back"

        return self._commit(m, "rollback", reason, actor)

    def rollback_champion(self, reason: str, actor: str) -> bool:
        """FR-9 'roll back to a previous model version instantly'."""
        if not self.state.previous:
            raise ValueError("no previous champion recorded")

        def m(s: RolloutState) -> None:
            s.champion, s.previous = s.previous, s.champion
            s.canary, s.canary_percent, s.stage_index, s.stage = None, 0.0, -1, "rolled_back"

        return self._commit(m, "rollback_champion", reason, actor)

    def set_ab_test(self, test: ModelABTest | None, reason: str, actor: str) -> bool:
        def m(s: RolloutState) -> None:
            s.ab_test = test

        return self._commit(m, "ab_test" if test else "ab_test_end", reason, actor)

    def _publish(self) -> None:
        st = self.state
        metrics.ROLLOUT_TRAFFIC.clear()
        if st.champion:
            metrics.ROLLOUT_TRAFFIC.labels(st.champion, "champion").set(100.0 - st.canary_percent)
        if st.canary:
            metrics.ROLLOUT_TRAFFIC.labels(st.canary, "canary").set(st.canary_percent)

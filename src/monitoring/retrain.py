"""Automated retraining trigger.

The monitor decides *whether* the champion needs retraining (``RetrainPolicy``); this module
decides whether a request is actually *sent*:

* **cooldown** -- at most one request per ``RETRAIN_COOLDOWN_HOURS``, claimed with Redis
  ``SET NX EX`` so several monitor replicas (or restarts) never fire twice. A failed send
  releases the claim so the next cycle retries.
* **webhook** -- ``RETRAIN_WEBHOOK_URL`` receives a GitHub ``repository_dispatch``-shaped body
  (``{"event_type": "retrain", "client_payload": {...}}``), which .github/workflows/retrain.yml
  listens for. Airflow / Argo / any HTTP receiver can consume the same JSON.
* **dry run** -- no URL configured (local dev): the request is logged and counted, nothing sent.

Retraining never deploys anything by itself: the new model still goes through validation gates
(issue #9) and a canary rollout (issue #11) before taking traffic.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field

import httpx

from src.common import metrics
from src.common.logging import get_logger

log = get_logger(__name__)
COOLDOWN_KEY = "model_monitor:retrain_cooldown"


@dataclass
class RetrainRequest:
    reason: str  # accuracy | feature_drift | prediction_drift
    model_version: str
    detail: dict = field(default_factory=dict)
    requested_at: float = field(default_factory=time.time)


class RetrainTrigger:
    def __init__(
        self,
        redis,  # redis.asyncio client, or None for an in-process cooldown (tests / single replica)
        webhook_url: str | None,
        token: str | None = None,
        cooldown_seconds: float = 24 * 3600,
        http: httpx.AsyncClient | None = None,
        clock=time.time,
    ):
        self.r = redis
        self.url = webhook_url
        self.token = token
        self.cooldown = cooldown_seconds
        self.http = http
        self.clock = clock
        self._local_until = 0.0
        self.sent: list[RetrainRequest] = []

    async def _claim(self, req: RetrainRequest) -> bool:
        if self.cooldown <= 0:
            return True
        if self.r is None:
            if self.clock() < self._local_until:
                return False
            self._local_until = self.clock() + self.cooldown
            return True
        value = json.dumps(
            {"reason": req.reason, "model_version": req.model_version, "at": req.requested_at}
        )
        return bool(await self.r.set(COOLDOWN_KEY, value, nx=True, ex=max(1, int(self.cooldown))))

    async def _release(self) -> None:
        self._local_until = 0.0
        if self.r is not None:
            await self.r.delete(COOLDOWN_KEY)

    async def fire(self, req: RetrainRequest) -> str:
        """Returns the outcome: sent | dry_run | cooldown | failed."""
        if not await self._claim(req):
            metrics.RETRAIN_TRIGGERS.labels(req.reason, "cooldown").inc()
            return "cooldown"
        if not self.url:
            metrics.RETRAIN_TRIGGERS.labels(req.reason, "dry_run").inc()
            log.warning(
                "retrain_requested_dry_run",
                **asdict(req),
                hint="set RETRAIN_WEBHOOK_URL to act on it",
            )
            self.sent.append(req)
            return "dry_run"
        headers = {"Accept": "application/vnd.github+json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = {"event_type": "retrain", "client_payload": asdict(req)}
        client = self.http or httpx.AsyncClient(timeout=10.0)
        try:
            resp = await client.post(self.url, json=body, headers=headers)
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- a failed trigger must not kill the monitor
            await self._release()
            metrics.RETRAIN_TRIGGERS.labels(req.reason, "failed").inc()
            log.error("retrain_trigger_failed", reason=req.reason, error=str(exc))
            return "failed"
        finally:
            if self.http is None:
                await client.aclose()
        metrics.RETRAIN_TRIGGERS.labels(req.reason, "sent").inc()
        log.warning("retrain_requested", **asdict(req))
        self.sent.append(req)
        return "sent"

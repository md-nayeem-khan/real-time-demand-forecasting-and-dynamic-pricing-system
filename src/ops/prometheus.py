"""Minimal Prometheus HTTP API client (instant queries) shared by the SLA, BI and cost reports."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx


class PrometheusError(RuntimeError):
    pass


@dataclass
class Prometheus:
    url: str = "http://127.0.0.1:9090"
    timeout: float = 60.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)  # tests: MockTransport

    def query(self, expr: str, at: float | None = None) -> list[dict]:
        """Instant vector: ``[{"metric": {...}, "value": float}]``."""
        params = {"query": expr}
        if at is not None:
            params["time"] = f"{at:.3f}"
        with httpx.Client(base_url=self.url, timeout=self.timeout, transport=self.transport) as c:
            r = c.get("/api/v1/query", params=params)
        if r.status_code != 200:
            raise PrometheusError(f"{r.status_code}: {r.text[:200]}")
        body = r.json()
        if body.get("status") != "success":
            raise PrometheusError(body.get("error", "query failed"))
        data = body["data"]
        if data["resultType"] == "scalar":
            return [{"metric": {}, "value": float(data["result"][1])}]
        return [{"metric": s["metric"], "value": float(s["value"][1])} for s in data["result"]]

    def by_label(self, expr: str, label: str, at: float | None = None) -> dict[str, float]:
        return {s["metric"].get(label, ""): s["value"] for s in self.query(expr, at)}

    def scalar(self, expr: str, at: float | None = None) -> float | None:
        res = self.query(expr, at)
        return res[0]["value"] if res else None

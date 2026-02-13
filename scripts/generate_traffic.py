"""Synthetic traffic against the ingestion API (demos, dashboards, end-to-end checks).

    python -m scripts.generate_traffic --url http://localhost:8001 --duration 300 --speed 1

Per region: booking/search/view/cancel events following a day/evening demand curve with noise,
driver heartbeats (available/busy), and periodic weather updates. Pure `generate_batch` is
unit-tested; `main` just posts it once a second.
"""

from __future__ import annotations

import argparse
import math
import random
import time
import uuid
from datetime import UTC, datetime

import httpx

from src.features.regions import load_region_rows
from src.ml.data.synthetic import demand_multiplier


def generate_batch(
    rng: random.Random, now: datetime, regions: list[dict], drivers: dict, speed: float = 1.0
) -> list[dict]:
    events: list[dict] = []
    ts = now.isoformat()
    for r in regions:
        rid = r["region_id"]
        local_hour = (now.hour + now.minute / 60 + _utc_offset(r)) % 24
        per_sec = r["base_demand"] / 60.0 * demand_multiplier(local_hour) * speed
        n_book = _poisson(rng, per_sec)
        for _ in range(n_book):
            events.append(
                {
                    "event_type": "booking",
                    "region_id": rid,
                    "user_id": f"u{rng.randrange(50_000)}",
                    "timestamp": ts,
                    "idempotency_key": uuid.uuid4().hex,
                }
            )
            if rng.random() < 0.08:
                events.append(
                    {
                        "event_type": "cancel",
                        "region_id": rid,
                        "user_id": f"u{rng.randrange(50_000)}",
                        "timestamp": ts,
                    }
                )
        for _ in range(_poisson(rng, per_sec * 4.5)):
            events.append(
                {
                    "event_type": "search",
                    "region_id": rid,
                    "user_id": f"u{rng.randrange(50_000)}",
                    "timestamp": ts,
                }
            )
        # driver heartbeats: a fixed fleet, status mix follows demand (busier when demand is high)
        fleet = drivers.setdefault(
            rid, [f"d{rid}-{i}" for i in range(max(10, int(r["base_demand"] / 8)))]
        )
        busy_p = min(0.9, 0.25 + 0.4 * demand_multiplier(local_hour))
        for d in rng.sample(fleet, k=max(1, len(fleet) // 6)):  # each driver pings ~every 6s
            events.append(
                {
                    "event_type": "driver_status",
                    "region_id": rid,
                    "driver_id": d,
                    "timestamp": ts,
                    "status": "busy" if rng.random() < busy_p else "available",
                }
            )
    if now.second % 30 == 0:
        for r in regions:
            events.append(
                {
                    "event_type": "weather",
                    "region_id": r["region_id"],
                    "value": round(rng.gauss(29, 2), 1),
                    "timestamp": ts,
                }
            )
    return events


def _utc_offset(r: dict) -> float:
    from zoneinfo import ZoneInfo

    off = datetime.now(UTC).astimezone(ZoneInfo(r["timezone"])).utcoffset()
    return off.total_seconds() / 3600 if off else 0.0


def _poisson(rng: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    if lam > 30:  # normal approximation, fine for traffic generation
        return max(0, round(rng.gauss(lam, math.sqrt(lam))))
    limit, k, p = math.exp(-lam), 0, 1.0
    while p > limit:
        k += 1
        p *= rng.random()
    return k - 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://localhost:8001")
    ap.add_argument("--duration", type=int, default=120, help="seconds")
    ap.add_argument("--speed", type=float, default=1.0, help="rate multiplier")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--batch-size", type=int, default=400)
    args = ap.parse_args(argv)

    rng, regions, drivers = random.Random(args.seed), load_region_rows(), {}
    sent = rejected = 0
    with httpx.Client(base_url=args.url, timeout=10) as http:
        end = time.time() + args.duration
        while time.time() < end:
            tick = time.time()
            events = generate_batch(rng, datetime.now(UTC), regions, drivers, args.speed)
            for i in range(0, len(events), args.batch_size):
                r = http.post(
                    "/api/v1/events/batch", json={"events": events[i : i + args.batch_size]}
                )
                if r.status_code == 200:
                    body = r.json()
                    sent += body["accepted"]
                    rejected += body["rejected"]
                else:
                    rejected += len(events[i : i + args.batch_size])
            time.sleep(max(0.0, 1.0 - (time.time() - tick)))
    print(f"accepted={sent} rejected={rejected}")
    return 0 if sent else 1


if __name__ == "__main__":
    raise SystemExit(main())

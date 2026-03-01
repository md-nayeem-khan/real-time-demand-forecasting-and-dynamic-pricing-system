"""CPU profile of the pricing request path, in-process (issue #23).

Runs the real FastAPI app, engine, caches, JWT auth and rate limiter on in-memory wiring
(fakeredis, in-memory repositories: the same as the unit tests), so the profile shows what the
*Python code* costs per request with network I/O taken out. Use py-spy on the running container
for the whole picture including I/O waits (docs/performance.md).

    python -m tests.load.profile_pricing --requests 3000 --mode miss   # every request recomputes
    python -m tests.load.profile_pricing --mode hit                     # L1 cache hits
    python -m tests.load.profile_pricing --out reports/profile/pricing.prof   # for snakeviz

Prints per-request latency percentiles and the top functions by cumulative / own time.
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import io
import logging
import pstats
import time
from pathlib import Path

import httpx

from tests.load.profiles import percentile_ms

REGIONS = ["sg-central", "sg-east", "dhk-gulshan"]


async def _run(n: int, mode: str) -> list[float]:
    from src.api.app import create_app
    from tests.unit.pricing_fixtures import PRODUCT, make_container, record

    c = make_container()
    for region in REGIONS:
        await c.forecasts.write([record(region=region, demand=300.0, baseline=150.0)])
    app = create_app(c)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per request otherwise
    transport = httpx.ASGITransport(app=app)
    lat: list[float] = []
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://profile") as client,
    ):
        r = await client.post(
            "/api/v1/auth/token",
            data={"grant_type": "client_credentials", "client_id": "rider-app-backend",
                  "client_secret": "rider-app-backend-dev-secret"},
        )  # fmt: skip
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        c.settings.api_rate_limit_user_per_min = 10**9  # measure the code, not the limiter's 429s
        c.settings.api_rate_limit_ip_per_min = 10**9
        for i in range(n):
            if mode == "miss":
                c.engine.cache.clear()
                await c.redis.delete(*[k async for k in c.redis.scan_iter("price:*")] or ["_"])
            body = {"region_id": REGIONS[i % len(REGIONS)], "product_type": PRODUCT}
            t0 = time.perf_counter()
            resp = await client.post("/api/v1/pricing/compute", json=body, headers=headers)
            lat.append((time.perf_counter() - t0) * 1000.0)
            if resp.status_code != 200:
                raise SystemExit(f"request {i}: {resp.status_code} {resp.text[:200]}")
    return lat


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--requests", type=int, default=2000)
    ap.add_argument("--mode", choices=["miss", "hit"], default="miss")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--out", type=Path, help="write the raw .prof file here")
    args = ap.parse_args(argv)

    prof = cProfile.Profile()
    prof.enable()
    lat = asyncio.run(_run(args.requests, args.mode))
    prof.disable()

    print(f"{args.requests} requests, mode={args.mode}: "
          f"P50 {percentile_ms(lat, 50):.2f} ms  P95 {percentile_ms(lat, 95):.2f} ms  "
          f"P99 {percentile_ms(lat, 99):.2f} ms  (in-process, profiler on)")  # fmt: skip
    for sort in ("cumulative", "tottime"):
        buf = io.StringIO()
        pstats.Stats(prof, stream=buf).strip_dirs().sort_stats(sort).print_stats(args.top)
        print(f"\n=== top {args.top} by {sort} ===")
        print("\n".join(buf.getvalue().splitlines()[4:]))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        prof.dump_stats(str(args.out))
        print(f"wrote {args.out} (view: snakeviz {args.out})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Post-deploy / post-failover smoke test (issue #24): every region gets a price.

    python -m scripts.smoke_test                                   # local stack, dev client
    python -m scripts.smoke_test --url https://api.example.com --client-id smoke-test \
        --client-secret "$SMOKE_SECRET" --regions sg-central,kl-central

Checks: /health, a token, then POST /pricing/compute for each region. A degraded price passes
(fallbacks are designed behaviour) unless ``--strict``, which also fails on ``degraded: true``
(use it once forecasts have had ~5 min to warm). Exit 0 = all good, 1 = something failed.
"""

from __future__ import annotations

import argparse
import sys
import time

import httpx

from src.features.regions import load_region_rows


def run(
    url: str,
    client_id: str,
    secret: str,
    regions: list[str],
    product: str,
    strict: bool,
    client: httpx.Client | None = None,
) -> list[str]:
    """Returns failure messages (empty = pass)."""
    c = client or httpx.Client(base_url=url, timeout=10.0)
    failures: list[str] = []
    try:
        if c.get("/health").status_code != 200:
            return ["/health is not 200"]
        r = c.post(
            "/api/v1/auth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": secret,
            },
        )
        if r.status_code != 200:
            return [f"token endpoint answered {r.status_code}"]
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        for region in regions:
            t0 = time.perf_counter()
            r = c.post(
                "/api/v1/pricing/compute",
                json={"region_id": region, "product_type": product},
                headers=headers,
            )
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code != 200:
                failures.append(f"{region}: HTTP {r.status_code} {r.text[:120]}")
                continue
            body = r.json()
            tier = body.get("fallback_tier")
            print(f"{region:14s} {body['price']:>8} {body['currency']}  x{body['surge_multiplier']:<5} "
                  f"tier={tier:<20} {ms:6.1f} ms")  # fmt: skip
            if strict and body.get("degraded"):
                failures.append(
                    f"{region}: degraded ({', '.join(body.get('degraded_reasons', []))})"
                )
    except httpx.HTTPError as exc:
        failures.append(f"transport error: {exc}")
    return failures


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--client-id", default="rider-app-backend")
    ap.add_argument("--client-secret", default=None, help="default: the local dev secret")
    ap.add_argument("--regions", default=None, help="comma-separated; default: config/regions.yaml")
    ap.add_argument("--product", default="standard_ride")
    ap.add_argument("--strict", action="store_true", help="fail on degraded prices too")
    args = ap.parse_args(argv)
    regions = (
        [r.strip() for r in args.regions.split(",")]
        if args.regions
        else [r["region_id"] for r in load_region_rows()]
    )
    secret = args.client_secret or f"{args.client_id}-dev-secret"
    failures = run(args.url, args.client_id, secret, regions, args.product, args.strict)
    for f in failures:
        print(f"FAIL {f}", file=sys.stderr)
    print("smoke test", "FAILED" if failures else "passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

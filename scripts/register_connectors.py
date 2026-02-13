"""Register (or update) every Kafka Connect connector under deployments/docker/connect/*.json.

Idempotent: PUT /connectors/<name>/config creates or updates, so this is safe to run on every
deploy (CD uses it too, pointing --url at the Connect cluster).

    python scripts/register_connectors.py [--url http://localhost:8083] [--wait 120]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

CONNECTOR_DIR = Path(__file__).resolve().parents[1] / "deployments/docker/connect"


def wait_ready(client: httpx.Client, url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if client.get(f"{url}/connectors").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"Kafka Connect at {url} not ready after {timeout:.0f}s")
        time.sleep(3)


def register(client: httpx.Client, url: str, path: Path) -> None:
    spec = json.loads(path.read_text(encoding="utf-8"))
    name, config = spec["name"], spec["config"]
    r = client.put(f"{url}/connectors/{name}/config", json=config)
    if r.status_code not in (200, 201):
        raise SystemExit(f"{name}: HTTP {r.status_code}: {r.text}")
    print(f"{name}: {'created' if r.status_code == 201 else 'updated'}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8083")
    ap.add_argument("--wait", type=float, default=120.0, help="seconds to wait for Connect")
    args = ap.parse_args()
    files = sorted(CONNECTOR_DIR.glob("*.json"))
    if not files:
        raise SystemExit(f"no connector definitions in {CONNECTOR_DIR}")
    with httpx.Client(timeout=30) as client:
        wait_ready(client, args.url, args.wait)
        for f in files:
            register(client, args.url, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())

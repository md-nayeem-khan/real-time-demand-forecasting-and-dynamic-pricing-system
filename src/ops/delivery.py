"""Report delivery shared by the SLA, BI and cost reports: write Markdown + JSON, post to a
Slack/Teams incoming webhook with retries."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx


def write_report(out: Path, stem: str, markdown: str, data: dict) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    md, js = out / f"{stem}.md", out / f"{stem}.json"
    md.write_text(markdown, "utf-8")
    js.write_text(json.dumps(data, indent=2, default=str), "utf-8")
    return md, js


def post_webhook(
    url: str,
    text: str,
    attempts: int = 3,
    transport: httpx.BaseTransport | None = None,
    sleep=time.sleep,
) -> bool:
    """POST ``{"text": ...}`` (the Slack and Teams incoming-webhook shape). False after
    ``attempts`` failures; never raises, so a chat outage cannot fail the report job's
    file output."""
    for attempt in range(attempts):
        try:
            with httpx.Client(timeout=10, transport=transport) as c:
                c.post(url, json={"text": text}).raise_for_status()
            return True
        except httpx.HTTPError:
            if attempt + 1 < attempts:
                sleep(2**attempt)
    print("webhook delivery failed", file=sys.stderr)
    return False

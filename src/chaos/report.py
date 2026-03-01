"""Markdown summary of a drill (the JSON next to it has every number)."""

from __future__ import annotations


def _fmt(v, unit: str = "") -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.3f}{unit}" if v < 1 and unit == "" else f"{v:.1f}{unit}"
    return f"{v}{unit}"


def render_markdown(payload: dict) -> str:
    results = payload["results"]
    passed = sum(1 for r in results if r["passed"])
    lines = [
        f"# Chaos drill {payload['generated_at']}",
        "",
        f"**{passed}/{len(results)} experiments passed.** Targets: recovery < 10 min, zero "
        "acknowledged events lost, experiment-specific error rate / P99 while the fault is active.",
        "",
        "| Experiment | Result | Error rate (fault) | P99 ms (baseline / fault) | Degraded share (fault) "
        "| Recovery s | Data loss |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        loss = r.get("data_loss")
        loss_s = "-" if not loss else f"{loss['lost']} of {loss['acknowledged']} acked"
        lines.append(
            f"| {r['name']} | {'PASS' if r['passed'] else 'FAIL'} "
            f"| {_fmt(r['during']['error_rate'])} "
            f"| {_fmt(r['baseline']['p99_ms'])} / {_fmt(r['during']['p99_ms'])} "
            f"| {_fmt(r['during']['degraded_share'])} "
            f"| {_fmt(r['recovery_seconds'])} | {loss_s} |"
        )
    lines += ["", "## Details", ""]
    for r in results:
        failed = [k for k, ok in r["checks"].items() if not ok]
        lines.append(f"### {r['name']}: {r['fault']}")
        lines.append("")
        lines.append(f"* checks: {', '.join(f'{k}={v}' for k, v in r['checks'].items())}")
        if failed:
            lines.append(f"* **failed:** {', '.join(failed)}")
        if r.get("error"):
            lines.append(f"* **error:** {r['error']}")
        lines.append(f"* fallback tiers during fault: {r['during']['tiers'] or '-'}")
        if r.get("revert_info"):
            lines.append(f"* revert: {r['revert_info']}")
        lines.append("")
    return "\n".join(lines)

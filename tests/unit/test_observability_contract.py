"""The alert rules and dashboards are only useful if the metrics they query exist.

A renamed Python metric, a typo'd PromQL name or a stale generated dashboard should fail CI,
not be discovered at 3am when an alert never fires.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from src.common import metrics

ROOT = Path(__file__).resolve().parents[2]
OBS = ROOT / "deployments/observability"

# Metrics produced by third-party exporters (we cannot import their definitions). Anything in a
# rule or dashboard that is neither ours, a recording rule, nor matches one of these is a typo.
EXTERNAL_PREFIXES = (
    "redpanda_",
    "redis_",
    "pg_",
    "ClickHouse",
    "flink_",
    "minio_",
    "otelcol_",
    "process_",
    "go_",
    "kube_",  # kube-state-metrics (cost rules)
    "container_",  # cAdvisor (cost rules)
    "ALERTS",  # Prometheus synthetic series
)
PROMQL_WORDS = {
    # functions / operators / keywords that look like identifiers
    "sum",
    "max",
    "min",
    "avg",
    "count",
    "rate",
    "irate",
    "increase",
    "histogram_quantile",
    "by",
    "without",
    "on",
    "ignoring",
    "and",
    "or",
    "unless",
    "offset",
    "vector",
    "time",
    "absent",
    "clamp_min",
    "clamp_max",
    "label_replace",
    "avg_over_time",
    "max_over_time",
    "min_over_time",
    "quantile_over_time",
    "humanize",
    "label_values",
    "le",
    "bool",
    "group_left",
    "group_right",
    "humanizePercentage",
    "humanizeDuration",
    "printf",
    "value",
    "labels",
    "up",
}


def _our_metric_names() -> set[str]:
    names: set[str] = set()
    for fam in metrics.REGISTRY.collect():
        names.add(fam.name)
        for s in fam.samples:
            names.add(s.name)
    # prometheus_client strips the _total suffix from Counter family names
    names |= {n + "_total" for n in list(names)}
    return names


def _recording_rules() -> set[str]:
    out: set[str] = set()
    for f in (OBS / "prometheus/rules").glob("*.yml"):
        for g in yaml.safe_load(f.read_text(encoding="utf-8"))["groups"]:
            out |= {r["record"] for r in g["rules"] if "record" in r}
    return out


def _identifiers(expr: str) -> set[str]:
    m = re.match(r"\s*label_values\(\s*([A-Za-z_:][A-Za-z0-9_:]*)\s*,", expr)
    if m:  # grafana variable query: label_values(metric, label) -> only `metric` is a series name
        return {m.group(1)} - PROMQL_WORDS
    expr = re.sub(r'"[^"]*"', '""', expr)  # drop label values
    expr = re.sub(r"\boffset\s+\d+[smhdwy]\b", "", expr)  # `offset 1h`
    expr = re.sub(r"\{[^}]*\}", "", expr)  # drop selectors
    expr = re.sub(r"\[[^\]]*\]", "", expr)  # drop ranges
    expr = re.sub(r"\b\d+(\.\d+)?([eE][-+]?\d+)?\b", "0", expr)  # numbers, incl. 1e-9
    expr = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", expr)
    return set(re.findall(r"[A-Za-z_:][A-Za-z0-9_:]*", expr)) - PROMQL_WORDS


def _known(name: str, ours: set[str], recorded: set[str]) -> bool:
    if name in ours or name in recorded or name.startswith(EXTERNAL_PREFIXES):
        return True
    # histogram series: foo_bucket / foo_count / foo_sum
    base = re.sub(r"_(bucket|count|sum|total)$", "", name)
    return base in ours or base + "_total" in ours


def _alert_exprs() -> list[tuple[str, str]]:
    out = []
    for f in (OBS / "prometheus/rules").glob("*.yml"):
        for g in yaml.safe_load(f.read_text(encoding="utf-8"))["groups"]:
            for r in g["rules"]:
                out.append((r.get("alert") or r["record"], r["expr"]))
    return out


def _dashboard_exprs() -> list[tuple[str, str]]:
    out = []
    for f in (OBS / "grafana/dashboards").glob("*.json"):
        dash = json.loads(f.read_text(encoding="utf-8"))
        for p in dash["panels"]:
            for t in p.get("targets", []):
                if "expr" in t:
                    out.append((f"{f.stem}/{p['title']}", t["expr"]))
        for v in dash["templating"]["list"]:
            out.append((f"{f.stem}/var:{v['name']}", v["query"]["query"]))
    return out


@pytest.mark.parametrize("name,expr", _alert_exprs() + _dashboard_exprs())
def test_every_queried_metric_exists(name, expr):
    ours, recorded = _our_metric_names(), _recording_rules()
    unknown = {i for i in _identifiers(expr) if not _known(i, ours, recorded)}
    assert not unknown, f"{name}: unknown metric(s) {sorted(unknown)} in `{expr}`"


def test_prometheus_config_valid():
    cfg = yaml.safe_load((OBS / "prometheus/prometheus.yml").read_text(encoding="utf-8"))
    jobs = {j["job_name"] for j in cfg["scrape_configs"]}
    assert {"ingestion-api", "feature-quality-monitor", "redpanda", "flink"} <= jobs
    assert cfg["rule_files"] == ["/etc/prometheus/rules/*.yml"]


def test_every_alert_has_severity_and_summary():
    for f in (OBS / "prometheus/rules").glob("*.yml"):
        for g in yaml.safe_load(f.read_text(encoding="utf-8"))["groups"]:
            for r in g["rules"]:
                if "alert" in r:
                    assert r["labels"]["severity"] in {"critical", "warning"}, r["alert"]
                    assert r["annotations"]["summary"], r["alert"]


def test_alert_runbooks_exist():
    for f in (OBS / "prometheus/rules").glob("*.yml"):
        for g in yaml.safe_load(f.read_text(encoding="utf-8"))["groups"]:
            for r in g["rules"]:
                rb = r.get("annotations", {}).get("runbook")
                if rb:
                    assert (ROOT / rb).exists(), f"{r['alert']}: missing runbook {rb}"


def test_alertmanager_pagerduty_uses_secret_file_not_inline_key():
    text = (OBS / "alertmanager/alertmanager.yml").read_text(encoding="utf-8")
    cfg = yaml.safe_load(text)
    pd = [c for r in cfg["receivers"] for c in r.get("pagerduty_configs", [])]
    assert pd and all("routing_key_file" in c and "routing_key" not in c for c in pd)
    assert cfg["route"]["receiver"] in {r["name"] for r in cfg["receivers"]}


def test_otel_tail_sampling_keeps_errors_and_slow_traces():
    cfg = yaml.safe_load((OBS / "otel-collector.yaml").read_text(encoding="utf-8"))
    pol = {p["name"]: p for p in cfg["processors"]["tail_sampling"]["policies"]}
    assert pol["errors"]["status_code"]["status_codes"] == ["ERROR"]
    assert pol["slow"]["latency"]["threshold_ms"] == 100
    assert pol["baseline"]["probabilistic"]["sampling_percentage"] == 1
    assert "tail_sampling" in cfg["service"]["pipelines"]["traces"]["processors"]


def test_logstash_template_is_valid_json():
    tpl = json.loads((OBS / "logstash/templates/pricing-logs.json").read_text(encoding="utf-8"))
    assert tpl["index_patterns"] == ["pricing-logs-*"]


def test_generated_dashboards_are_up_to_date():
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts/gen_grafana_dashboards.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def _compose() -> dict:
    return yaml.safe_load(
        (ROOT / "deployments/docker/docker-compose.yml").read_text(encoding="utf-8")
    )


def test_prometheus_targets_are_compose_services():
    """A typo'd or renamed service would otherwise show up only as a permanently-down target."""
    services = set(_compose()["services"]) | {
        s.get("container_name") for s in _compose()["services"].values() if s.get("container_name")
    }
    cfg = yaml.safe_load((OBS / "prometheus/prometheus.yml").read_text(encoding="utf-8"))
    for job in cfg["scrape_configs"]:
        for sc in job["static_configs"]:
            for target in sc["targets"]:
                host = target.split(":")[0]
                assert (
                    host == "localhost" or host in services
                ), f"{job['job_name']}: unknown host {host}"


def test_observability_mounts_exist_on_disk():
    base = ROOT / "deployments/docker"
    for name, svc in _compose()["services"].items():
        for vol in svc.get("volumes", []):
            if isinstance(vol, str) and vol.startswith("../observability"):
                src = vol.split(":")[0]
                assert (base / src).resolve().exists(), f"{name}: mount source {src} missing"

"""Issue #28: the edge layers (WAF, gateway, API) must stay consistent with each other.

Limits are nested on purpose: edge > API per-IP > per-client, so a well-behaved client always
meets the most specific limit (with Retry-After) first. A change to one layer that breaks the
nesting, or a WAF that would log credentials, should fail CI rather than an incident.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.common.config import Settings

ROOT = Path(__file__).resolve().parents[2]
WAF = (ROOT / "deployments/waf/aws/main.tf").read_text(encoding="utf-8")
WAF_VARS = (ROOT / "deployments/waf/aws/variables.tf").read_text(encoding="utf-8")
NGINX = (ROOT / "deployments/docker/nginx/nginx.conf").read_text(encoding="utf-8")


def _var_default(name: str) -> str:
    block = re.search(rf'variable "{name}" \{{(.*?)\n\}}', WAF_VARS, re.S)
    assert block, f"variable {name} missing"
    m = re.search(r"default\s*=\s*(.+)", block.group(1))
    assert m, f"variable {name} has no default"
    return m.group(1).strip()


def test_edge_ip_limit_is_above_the_api_per_ip_limit():
    api_per_5min = Settings(_env_file=None).api_rate_limit_ip_per_min * 5
    edge = int(_var_default("ip_rate_limit_per_5min"))
    assert edge > api_per_5min
    # and the variable's own validation encodes the same floor
    assert f"var.ip_rate_limit_per_5min > {api_per_5min}" in WAF_VARS


def test_body_cap_is_the_same_at_the_edge_and_the_gateway():
    edge = int(re.search(r"size\s*=\s*(\d+)", WAF).group(1))
    gw = re.search(r"client_max_body_size\s+(\d+)k;", NGINX)
    assert gw and int(gw.group(1)) * 1024 == edge == 256 * 1024


def test_waf_never_logs_credentials():
    redacted = set(re.findall(r'single_header\s*\{\s*name\s*=\s*"([a-z-]+)"', WAF))
    assert {"authorization", "cookie"} <= redacted
    assert re.search(r'name\s*=\s*"aws-waf-logs-', WAF)  # required prefix, or logging fails


def test_managed_rules_keep_api_clients_working():
    # server-to-server clients run in clouds and use HTTP libraries: these must only count
    for rule in ("HostingProviderIPList", "SizeRestrictions_BODY"):
        assert re.search(rf'overrides = \[[^\]]*"{rule}"', WAF), rule
    for rule in ("CategoryHttpLibrary", "SignalNonBrowserUserAgent"):
        assert re.search(rf'name = "{rule}"\s*\n\s*action_to_use \{{\s*\n\s*count', WAF), rule
    assert '"AWSManagedRulesBotControlRuleSet"' in _var_default("count_only_rules")


def test_waf_error_bodies_follow_the_api_error_model():
    for code in ("RATE_LIMITED", "FORBIDDEN"):
        assert f'code = "{code}"' in WAF


def test_gateway_filters_methods_and_scanners_and_hides_internal_endpoints():
    allowed = re.search(r"map \$request_method \$method_blocked \{(.*?)\}", NGINX, re.S).group(1)
    assert {"GET", "POST", "PATCH", "DELETE"} <= set(re.findall(r"\b([A-Z]+) 0;", allowed))
    assert "TRACE" not in allowed
    assert "sqlmap" in NGINX and "if ($agent_blocked)" in NGINX
    for internal in ("/metrics", "/ready"):
        assert re.search(rf"location = {internal}\s+\{{ return 404; \}}", NGINX), internal
    assert "ssl_protocols TLSv1.3;" in NGINX

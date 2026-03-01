# WAF and DDoS protection

Issue #28. How attack traffic is stopped before it costs us money or availability, what each
layer does, and what to do when one of them fires.

## Layers

```mermaid
flowchart LR
    c((Client)) --> L1
    subgraph L1 [1. Edge: AWS Shield Advanced + WAF, or Cloudflare]
        direction TB
        s[L3/L4 DDoS absorption<br/>SYN / UDP floods, reflection]
        w[WAF web ACL<br/>reputation, OWASP rules, SQLi,<br/>bots, geo, rate-based]
    end
    L1 --> L2[2. Ingress / NGINX gateway<br/>TLS 1.3, methods, scanners,<br/>header + body caps, 100 r/s per IP]
    L2 --> L3[3. Pricing API<br/>token buckets: global / IP / client,<br/>strict schemas, JWT + scopes]
    L3 --> L4[4. Resilience<br/>breakers, fallbacks, HPA]
```

Each layer is cheaper than the one behind it, so it filters before the more expensive layer
pays. Each layer also assumes the one in front of it can fail: the API enforces its own limits
even if the WAF is misconfigured, and the gateway enforces body caps even if the API's are wrong.

| Layer | Code | Stops |
|---|---|---|
| Edge (AWS) | [deployments/waf/aws](../../deployments/waf/aws) (Terraform, per region) | Volumetric DDoS, known-bad IPs, OWASP Top 10 payloads, scanners and scrapers, sanctioned countries, per-IP floods, credential stuffing |
| Gateway | [deployments/docker/nginx/nginx.conf](../../deployments/docker/nginx/nginx.conf) locally; ingress-nginx annotations in `values-prod.yaml` | Non-API methods, scanner user agents, oversized headers and bodies, slowloris (timeouts), connection floods |
| API | [api-security.md](api-security.md) | Abuse by authenticated clients, malformed input, missing scopes |

## Edge rules (AWS WAF)

Evaluated in priority order. **Every new rule starts in COUNT mode** (`count_only_rules`) for a
week, so its false positives show up in the WAF logs before it blocks anyone.

| Pri | Rule | Action | Why it is configured this way |
|---|---|---|---|
| 0 | `allow-list` (IP set) | allow | Partners' egress IPs and synthetic monitoring must never be rate-limited by the edge |
| 1 | `block-list` (IP set) | block | Manual blocks during an incident (see the procedure below) |
| 2 | `geo-block` | block 403 | Only when `blocked_countries` is set. The list is owned by legal (sanctions, unserved markets), not by engineering |
| 3 | `method-allow` | block | The API serves GET / POST / PATCH / DELETE / OPTIONS / HEAD only |
| 4 | `body-size` > 256 KB | block | Same cap as the gateway and the API |
| 10 | `rate-token-endpoint`: 300 / 5 min per IP on `/api/v1/auth/*` | block 429 | Credential stuffing against the token endpoint |
| 11 | `rate-per-ip`: 40,000 / 5 min | block 429 | Flood guard. Deliberately **above** the API's own per-IP limit (5,000/min = 25,000 / 5 min), so a legitimate heavy client meets the API's 429 + `Retry-After` first. Terraform validation enforces this |
| 20 | Amazon IP reputation | block | Known botnets and malicious hosts |
| 21 | Anonymous IP list | block, **except `HostingProviderIPList` → count** | Our callers are backends running in clouds; blocking hosting providers would block our customers |
| 30 | Common rule set (OWASP: XSS, LFI, RFI, bad bots) | block, **except `SizeRestrictions_BODY` → count** | A batch of 100 prices is ~15 KB, above this rule's 8 KB body limit; rule 4 enforces our real cap |
| 31 | Known bad inputs | block | Log4Shell, Java deserialisation, host-header attacks |
| 32 | SQL injection rule set | block | SQLi in query, body, URI and headers. The API's queries are parameterised; this rule exists to stop the probing |
| 40 | Bot Control (common) on `/api/` | block, **except `CategoryHttpLibrary` and `SignalNonBrowserUserAgent` → count** | Legitimate callers are HTTP libraries. Scrapers, scanners and fake search-engine bots are blocked. Starts in COUNT |

Blocked responses use the API's error model (`{"error": {"code": "RATE_LIMITED" | "FORBIDDEN", ...}}`),
so clients need only one parser.

Logging: every BLOCK and COUNT goes to the CloudWatch log group `aws-waf-logs-pricing-*` for 90
days. The `Authorization` and `Cookie` headers are redacted. Allowed requests are not logged
(the ALB access log has them).

### Cloudflare equivalent

When Cloudflare is the edge instead of AWS, the same policy maps to:

| AWS | Cloudflare |
|---|---|
| Shield Advanced | DDoS protection (on every plan) + Advanced DDoS on Enterprise |
| Managed rule groups (Common, SQLi, Known bad inputs) | Cloudflare Managed Ruleset + OWASP Core Ruleset (paranoia level 1, anomaly threshold "medium") |
| IP reputation / anonymous IP | Security level + IP Access rules; Bot Fight Mode **off** (it challenges API clients) |
| Bot Control | Bot Management with a rule that skips verified API clients (mTLS or an API-token header) |
| Rate-based rules | Rate limiting rules with the same thresholds, keyed on IP |
| Geo block | WAF custom rule `ip.geoip.country in {...}` → block |
| Logs | Logpush to S3 / R2 |

Either way, the origin must accept traffic **only from the edge**: AWS security groups allow only
the CloudFront / ALB path, or Cloudflare Authenticated Origin Pulls with origin IP allowlisting.
Otherwise an attacker goes around the WAF.

## DDoS protection

* **L3/L4** (SYN floods, UDP reflection): absorbed by AWS Shield Standard (always on), or
  Shield Advanced with `enable_shield_advanced = true`. Advanced costs USD 3,000 a month with a
  one-year commitment, account-wide, and adds DDoS cost protection (scaling charges caused by an
  attack are refunded), the Shield Response Team, and the L7 features below.
* **L7** (HTTP floods): Shield Advanced **automatic application-layer mitigation** writes rules
  into our web ACL during an attack. It starts in `COUNT` (`shield_auto_response_action`) and moves
  to `BLOCK` after a tuning period. The rate-based rules are the always-on L7 floor.
* **Health-based detection**: a Route 53 health check on `/health` is associated with the
  protection, so Shield can tell a traffic peak the system is handling (healthy) from an attack
  that is hurting it (unhealthy), and the SRT engages proactively.
* **Absorbing what gets through**: HPA on the pricing API (3–60 pods), PDBs, the fallback ladder
  (a price is always served while Redis or PostgreSQL struggle), and the API's global token bucket
  as the last cap ([performance.md](../performance.md)).

## Alerts

| Alert | Source | Pages |
|---|---|---|
| `…-waf-blocked-spike`: > 5,000 blocks / 5 min, twice in a row | CloudWatch `AWS/WAFV2 BlockedRequests` | Security on-call (PagerDuty via SNS) |
| `…-ddos-detected` | CloudWatch `AWS/DDoSProtection DDoSDetected` | Security on-call + incident commander |
| `ApiErrorRateHigh`, `ApiLatencySloBreach` | Prometheus (app side) | Pricing on-call: what the customer feels, whatever the cause |

## Incident procedure: attack traffic

Follow [runbooks/incident-response.md](../runbooks/incident-response.md) for roles and comms. Then:

1. **Is it an attack, or our own traffic?** A deploy, a partner's retry storm and a marketing
   push all look like floods. Check the top client ids in the API logs and the WAF's sampled
   requests (top IPs, URIs, user agents, countries):
   ```bash
   aws wafv2 get-sampled-requests --scope REGIONAL --web-acl-arn "$ACL" --rule-metric-name rate-per-ip \
     --time-window StartTime=$(date -u -d '-15 min' +%s),EndTime=$(date -u +%s) --max-items 100
   ```
   CloudWatch Logs Insights on `aws-waf-logs-*`:
   ```
   fields httpRequest.clientIp, httpRequest.country, httpRequest.uri, terminatingRuleId
   | filter action = "BLOCK" | stats count() by httpRequest.clientIp, terminatingRuleId | sort count() desc | limit 20
   ```
2. **Is the service healthy?** If error rate and P99 are inside the SLO, the layers are working.
   Watch, don't touch: every manual change during an attack is a chance to make it worse.
3. **Narrow block**, if one source is hurting us: add the CIDRs to the block-list IP set
   (`terraform output block_ip_set_id`). It takes effect in about a minute. Record it in the
   incident timeline with an expiry.
   ```bash
   aws wafv2 get-ip-set --scope REGIONAL --name pricing-production-us-east-1-block --id "$ID"   # note LockToken
   aws wafv2 update-ip-set --scope REGIONAL --name pricing-production-us-east-1-block --id "$ID" \
     --addresses 203.0.113.0/24 198.51.100.7/32 --lock-token "$TOKEN"
   ```
   Then copy the entry into `block_cidrs` in the tfvars, so the next `terraform apply` doesn't remove it.
4. **Broad mitigation**, for a distributed L7 flood: lower `ip_rate_limit_per_5min` temporarily,
   flip Shield auto-mitigation to `BLOCK`, and with Shield Advanced, engage the SRT (AWS Support
   case, "DDoS" category, severity *urgent*).
5. **Do not** disable the managed rule groups to "let traffic through", or loosen the API's own
   limits. If legitimate clients are blocked, add them to the allow list.
6. **Afterwards**: remove temporary blocks, restore thresholds, write the postmortem, and add
   any new pattern as a COUNT rule.

**False positives** (a legitimate client gets 403 from the edge): find the `terminatingRuleId`
in the WAF log for their requests. Then add a rule-specific override (count) or a scope-down
(exclude their path or header). Never remove the whole group, and add a test case to the
verification below.

## Verifying the rules

On staging, after every WAF change:

```bash
API=https://pricing.staging.example.com
curl -s -o /dev/null -w '%{http_code}\n' "$API/api/v1/forecast/demand?region_id=1'%20OR%20'1'='1"      # 403 (SQLi)
curl -s -o /dev/null -w '%{http_code}\n' "$API/api/v1/forecast/demand?region_id=<script>alert(1)</script>" # 403 (XSS)
curl -s -o /dev/null -w '%{http_code}\n' -X TRACE "$API/health"                                            # 403 (method)
curl -s -o /dev/null -w '%{http_code}\n' -A sqlmap/1.7 "$API/health"                                       # 403 (scanner)
curl -s -o /dev/null -w '%{http_code}\n' "$API/health"                                                     # 200
```

Then run `make load-smoke` against staging: a WAF change that breaks legitimate traffic shows up
as Locust failures. `tests/unit/test_edge_config.py` keeps the gateway, WAF and API limits
consistent in CI.

## Security best practices (edge)

* **Origin lock-down.** Only the edge can reach the load balancer. A WAF that can be bypassed
  is decoration.
* **Count, then block.** New rules, new managed groups and new thresholds all get a week in COUNT.
* **Layered limits must nest.** Edge limit > API per-IP limit > per-client limit. A client should
  always see the most specific limit, with `Retry-After`, before a coarse one.
* **Never log credentials.** Redact `Authorization` and `Cookie` in WAF logs. The API already
  keeps tokens and user ids out of its logs.
* **Review monthly.** Check block-list entries (expire them), the top terminating rules, the
  false-positive reports, and the managed rule group versions (pin, then upgrade in COUNT first).
* **Rehearse.** The chaos drills cover dependency failures ([chaos-engineering.md](../chaos-engineering.md));
  load-test the edge rules on staging with the `burst` profile from many source IPs at least once
  a quarter.

# Edge protection for the pricing system (issue #28): AWS WAFv2 web ACL on the regional ALB,
# AWS Shield Advanced for L3/L4/L7 DDoS, WAF logs, and alarms routed to PagerDuty.
#
#   cd deployments/waf/aws
#   terraform init
#   terraform apply -var-file=waf.tfvars        # one apply per region (the ALB is regional)
#
# Rollout rule: every NEW rule ships with rule_mode = "count" first (see var.count_only_rules),
# is watched for a week in the WAF logs for false positives, then flipped to block. The design,
# rule-by-rule rationale and incident procedure are in docs/security/waf-ddos.md.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.80" }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      "cost-center"                  = var.cost_center
      "team"                         = "security"
      "app.kubernetes.io/part-of"    = "pricing-system"
      "pricing-system/managed-by"    = "terraform"
    }
  }
}

locals {
  name = "pricing-${var.environment}-${var.region}"
  # managed rule groups, in evaluation order (cheap reputation checks first, Bot Control last:
  # it is billed per request inspected)
  managed = [
    { name = "AWSManagedRulesAmazonIpReputationList", priority = 20, overrides = [] },
    # Our callers are server-to-server backends running in clouds: the hosting-provider list
    # would block legitimate traffic, so it only counts (labels stay usable in custom rules).
    { name = "AWSManagedRulesAnonymousIpList", priority = 21, overrides = ["HostingProviderIPList"] },
    # Batches of 100 price requests are ~15 KB, above CRS's 8 KB body limit: count that rule and
    # enforce our own 256 KB cap (rule "body-size") instead.
    { name = "AWSManagedRulesCommonRuleSet", priority = 30, overrides = ["SizeRestrictions_BODY"] },
    { name = "AWSManagedRulesKnownBadInputsRuleSet", priority = 31, overrides = [] },
    { name = "AWSManagedRulesSQLiRuleSet", priority = 32, overrides = [] },
  ]
}

# ------------------------------------------------------------------------------ IP sets
resource "aws_wafv2_ip_set" "allow" {
  name               = "${local.name}-allow"
  description        = "Partner egress IPs and synthetic monitoring: skip rate-based rules"
  scope              = "REGIONAL"
  ip_address_version = "IPV4"
  addresses          = var.allow_cidrs
}

resource "aws_wafv2_ip_set" "block" {
  name               = "${local.name}-block"
  description        = "Manual blocks added during incidents (docs/security/waf-ddos.md)"
  scope              = "REGIONAL"
  ip_address_version = "IPV4"
  addresses          = var.block_cidrs
}

# ------------------------------------------------------------------------------ web ACL
resource "aws_wafv2_web_acl" "pricing" {
  name        = local.name
  description = "Pricing API edge protection (issue #28)"
  scope       = "REGIONAL"

  default_action {
    allow {}
  }

  # 0. trusted sources: allowed before any rate-based rule can throttle them
  rule {
    name     = "allow-list"
    priority = 0
    action {
      allow {}
    }
    statement {
      ip_set_reference_statement {
        arn = aws_wafv2_ip_set.allow.arn
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "allow-list"
      sampled_requests_enabled   = true
    }
  }

  # 1. incident blocks
  rule {
    name     = "block-list"
    priority = 1
    action {
      block {}
    }
    statement {
      ip_set_reference_statement {
        arn = aws_wafv2_ip_set.block.arn
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "block-list"
      sampled_requests_enabled   = true
    }
  }

  # 2. geo-blocking: sanctioned / unserved jurisdictions (list owned by legal, not engineering)
  dynamic "rule" {
    for_each = length(var.blocked_countries) > 0 ? [1] : []
    content {
      name     = "geo-block"
      priority = 2
      action {
        block {
          custom_response {
            response_code            = 403
            custom_response_body_key = "forbidden"
          }
        }
      }
      statement {
        geo_match_statement {
          country_codes = var.blocked_countries
        }
      }
      visibility_config {
        cloudwatch_metrics_enabled = true
        metric_name                = "geo-block"
        sampled_requests_enabled   = true
      }
    }
  }

  # 3. only the methods the API serves
  rule {
    name     = "method-allow"
    priority = 3
    action {
      block {}
    }
    statement {
      not_statement {
        statement {
          regex_match_statement {
            regex_string = "^(GET|POST|PATCH|DELETE|OPTIONS|HEAD)$"
            field_to_match {
              method {}
            }
            text_transformation {
              priority = 0
              type     = "NONE"
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "method-allow"
      sampled_requests_enabled   = true
    }
  }

  # 4. body cap (the gateway and the API enforce the same 256 KB)
  rule {
    name     = "body-size"
    priority = 4
    action {
      block {}
    }
    statement {
      size_constraint_statement {
        comparison_operator = "GT"
        size                = 262144
        field_to_match {
          body {
            oversize_handling = "MATCH"
          }
        }
        text_transformation {
          priority = 0
          type     = "NONE"
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "body-size"
      sampled_requests_enabled   = true
    }
  }

  # 10. credential stuffing on the token endpoint: tight per-IP rate
  rule {
    name     = "rate-token-endpoint"
    priority = 10
    action {
      block {
        custom_response {
          response_code            = 429
          custom_response_body_key = "rate_limited"
        }
      }
    }
    statement {
      rate_based_statement {
        limit                 = var.token_rate_limit_per_5min
        aggregate_key_type    = "IP"
        evaluation_window_sec = 300
        scope_down_statement {
          byte_match_statement {
            search_string         = "/api/v1/auth/"
            positional_constraint = "STARTS_WITH"
            field_to_match {
              uri_path {}
            }
            text_transformation {
              priority = 0
              type     = "LOWERCASE"
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "rate-token-endpoint"
      sampled_requests_enabled   = true
    }
  }

  # 11. per-IP flood guard. Set ABOVE the API's own per-IP limit (5000/min = 25000/5 min), so a
  # well-behaved heavy client gets a 429 with Retry-After from the API long before the WAF
  # blocks it; the WAF only catches floods that would otherwise reach the pods.
  rule {
    name     = "rate-per-ip"
    priority = 11
    action {
      block {
        custom_response {
          response_code            = 429
          custom_response_body_key = "rate_limited"
        }
      }
    }
    statement {
      rate_based_statement {
        limit                 = var.ip_rate_limit_per_5min
        aggregate_key_type    = "IP"
        evaluation_window_sec = 300
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "rate-per-ip"
      sampled_requests_enabled   = true
    }
  }

  # 20-32. AWS managed rule groups: IP reputation, anonymous IPs, OWASP common (XSS, LFI, RFI,
  # bad bots), known bad inputs (Log4Shell, Java deserialisation), SQL injection
  dynamic "rule" {
    for_each = local.managed
    content {
      name     = rule.value.name
      priority = rule.value.priority
      override_action {
        dynamic "none" {
          for_each = contains(var.count_only_rules, rule.value.name) ? [] : [1]
          content {}
        }
        dynamic "count" {
          for_each = contains(var.count_only_rules, rule.value.name) ? [1] : []
          content {}
        }
      }
      statement {
        managed_rule_group_statement {
          vendor_name = "AWS"
          name        = rule.value.name
          dynamic "rule_action_override" {
            for_each = rule.value.overrides
            content {
              name = rule_action_override.value
              action_to_use {
                count {}
              }
            }
          }
        }
      }
      visibility_config {
        cloudwatch_metrics_enabled = true
        metric_name                = rule.value.name
        sampled_requests_enabled   = true
      }
    }
  }

  # 40. bot detection. Our legitimate callers ARE non-browser HTTP libraries, so those two
  # signals only label; scrapers, scanners, and unverified bots claiming to be search engines
  # are blocked. Scoped to /api/ so health checks are not billed.
  rule {
    name     = "bot-control"
    priority = 40
    override_action {
      dynamic "none" {
        for_each = contains(var.count_only_rules, "AWSManagedRulesBotControlRuleSet") ? [] : [1]
        content {}
      }
      dynamic "count" {
        for_each = contains(var.count_only_rules, "AWSManagedRulesBotControlRuleSet") ? [1] : []
        content {}
      }
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesBotControlRuleSet"
        managed_rule_group_configs {
          aws_managed_rules_bot_control_rule_set {
            inspection_level = "COMMON"
          }
        }
        rule_action_override {
          name = "CategoryHttpLibrary"
          action_to_use {
            count {}
          }
        }
        rule_action_override {
          name = "SignalNonBrowserUserAgent"
          action_to_use {
            count {}
          }
        }
        scope_down_statement {
          byte_match_statement {
            search_string         = "/api/"
            positional_constraint = "STARTS_WITH"
            field_to_match {
              uri_path {}
            }
            text_transformation {
              priority = 0
              type     = "NONE"
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "bot-control"
      sampled_requests_enabled   = true
    }
  }

  # Same error model as the API (docs/api.md), so clients need one parser
  custom_response_body {
    key          = "rate_limited"
    content_type = "APPLICATION_JSON"
    content      = jsonencode({ error = { code = "RATE_LIMITED", message = "too many requests (edge)", request_id = null, details = null } })
  }
  custom_response_body {
    key          = "forbidden"
    content_type = "APPLICATION_JSON"
    content      = jsonencode({ error = { code = "FORBIDDEN", message = "request blocked", request_id = null, details = null } })
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.name
    sampled_requests_enabled   = true
  }
}

resource "aws_wafv2_web_acl_association" "alb" {
  for_each     = toset(var.alb_arns)
  resource_arn = each.value
  web_acl_arn  = aws_wafv2_web_acl.pricing.arn
}

# ------------------------------------------------------------------------------ logging
resource "aws_cloudwatch_log_group" "waf" {
  name              = "aws-waf-logs-${local.name}" # the prefix is required by WAF
  retention_in_days = var.log_retention_days
}

resource "aws_wafv2_web_acl_logging_configuration" "pricing" {
  resource_arn            = aws_wafv2_web_acl.pricing.arn
  log_destination_configs = [aws_cloudwatch_log_group.waf.arn]

  # bearer tokens and client secrets never reach the logs
  redacted_fields {
    single_header {
      name = "authorization"
    }
  }
  redacted_fields {
    single_header {
      name = "cookie"
    }
  }

  # keep every block and count, sample nothing that was simply allowed
  logging_filter {
    default_behavior = "DROP"
    filter {
      behavior    = "KEEP"
      requirement = "MEETS_ANY"
      condition {
        action_condition {
          action = "BLOCK"
        }
      }
      condition {
        action_condition {
          action = "COUNT"
        }
      }
    }
  }
}

# ------------------------------------------------------------------------------ Shield Advanced
# Subscription is account-wide (USD 3,000/month, 1-year commitment) and is created once, by hand
# or by the org account; this module only adds protections when var.enable_shield_advanced.
resource "aws_shield_protection" "alb" {
  for_each     = var.enable_shield_advanced ? toset(var.alb_arns) : toset([])
  name         = "${local.name}-alb"
  resource_arn = each.value
}

resource "aws_shield_protection" "zone" {
  count        = var.enable_shield_advanced && var.route53_zone_arn != "" ? 1 : 0
  name         = "${local.name}-dns"
  resource_arn = var.route53_zone_arn
}

# Health-based detection: Shield's detector uses the API's own health to tell an attack from a
# traffic peak, and the SRT engages proactively when it fires.
resource "aws_shield_protection_health_check_association" "alb" {
  for_each             = { for arn, p in aws_shield_protection.alb : arn => p.id if var.health_check_arn != "" }
  shield_protection_id = each.value
  health_check_arn     = var.health_check_arn
}

# L7 automatic mitigation: Shield writes WAF rules into this web ACL during an attack.
resource "aws_shield_application_layer_automatic_response" "alb" {
  for_each     = var.enable_shield_advanced ? toset(var.alb_arns) : toset([])
  resource_arn = each.value
  action       = var.shield_auto_response_action
  depends_on   = [aws_shield_protection.alb, aws_wafv2_web_acl_association.alb]
}

resource "aws_shield_protection_group" "pricing" {
  count               = var.enable_shield_advanced ? 1 : 0
  protection_group_id = local.name
  aggregation         = "MAX"
  pattern             = "ARBITRARY"
  members             = concat(var.alb_arns, var.route53_zone_arn != "" ? [var.route53_zone_arn] : [])
  depends_on          = [aws_shield_protection.alb, aws_shield_protection.zone]
}

# ------------------------------------------------------------------------------ alarms
resource "aws_sns_topic" "edge" {
  name = "${local.name}-edge-alerts"
}

# PagerDuty "Amazon CloudWatch" integration on the security service (deployments/pagerduty):
# the integration URL is a secret.
resource "aws_sns_topic_subscription" "pagerduty" {
  count                  = var.pagerduty_cloudwatch_url != "" ? 1 : 0
  topic_arn              = aws_sns_topic.edge.arn
  protocol               = "https"
  endpoint               = var.pagerduty_cloudwatch_url
  endpoint_auto_confirms = true
}

resource "aws_cloudwatch_metric_alarm" "blocked_spike" {
  alarm_name          = "${local.name}-waf-blocked-spike"
  alarm_description   = "WAF blocks above baseline: attack or false positives. Runbook: docs/security/waf-ddos.md"
  namespace           = "AWS/WAFV2"
  metric_name         = "BlockedRequests"
  dimensions          = { WebACL = aws_wafv2_web_acl.pricing.name, Region = var.region, Rule = "ALL" }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  threshold           = var.blocked_requests_alarm_per_5min
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.edge.arn]
  ok_actions          = [aws_sns_topic.edge.arn]
}

resource "aws_cloudwatch_metric_alarm" "ddos_detected" {
  for_each            = var.enable_shield_advanced ? toset(var.alb_arns) : toset([])
  alarm_name          = "${local.name}-ddos-detected"
  alarm_description   = "Shield Advanced detected a DDoS event. Runbook: docs/security/waf-ddos.md"
  namespace           = "AWS/DDoSProtection"
  metric_name         = "DDoSDetected"
  dimensions          = { ResourceArn = each.value }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.edge.arn]
  ok_actions          = [aws_sns_topic.edge.arn]
}

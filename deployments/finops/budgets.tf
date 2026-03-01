# AWS cost guardrails for the pricing system (issue #25): monthly cost budgets per owning team,
# filtered by the same `team` / `cost-center` tags the Helm chart puts on workloads (Karpenter /
# the EKS node groups propagate them to EC2), with forecast and actual alerts to email + SNS.
#
#   terraform init && terraform apply -var-file=finops.tfvars
#
# The tags must be activated as cost-allocation tags once (aws_ce_cost_allocation_tag below, or
# Billing console -> Cost allocation tags) before budgets can filter on them; activation takes
# up to 24 h. Budgets mirror config/finops/cost_model.yaml so the in-cluster estimate
# (Prometheus cost:* rules) and the bill are judged against the same numbers.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.80" }
  }
}

provider "aws" {
  region = var.region
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "cost_center" {
  type    = string
  default = "pricing-platform"
}

variable "team_budgets_usd" {
  description = "Monthly budget per team (USD); keep in step with config/finops/cost_model.yaml."
  type        = map(number)
  default = {
    platform      = 1500
    pricing       = 3000
    data          = 2500
    "ml-platform" = 2000
    streaming     = 2500
    security      = 300
  }
}

variable "alert_emails" {
  type        = list(string)
  description = "Recipients of budget alerts (FinOps / team leads)."
}

variable "forecast_threshold_pct" {
  type    = number
  default = 80
}

resource "aws_ce_cost_allocation_tag" "tags" {
  for_each = toset(["team", "cost-center", "environment"])
  tag_key  = each.key
  status   = "Active"
}

resource "aws_sns_topic" "budget_alerts" {
  name = "pricing-budget-alerts"
}

resource "aws_sns_topic_policy" "budget_alerts" {
  arn = aws_sns_topic.budget_alerts.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.budget_alerts.arn
    }]
  })
}

locals {
  # name => { limit, tag filter }: the whole cost center (what finance reads) plus one per team
  budgets = merge(
    { (var.cost_center) = { limit = sum(values(var.team_budgets_usd)), filter = "user:cost-center$${var.cost_center}" } },
    { for team, usd in var.team_budgets_usd : team => { limit = usd, filter = "user:team$${team}" } },
  )
}

resource "aws_budgets_budget" "monthly" {
  for_each     = local.budgets
  name         = "pricing-${each.key}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(each.value.limit)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = [each.value.filter]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = var.forecast_threshold_pct
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = var.alert_emails
    subscriber_sns_topic_arns  = [aws_sns_topic.budget_alerts.arn]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = var.alert_emails
    subscriber_sns_topic_arns  = [aws_sns_topic.budget_alerts.arn]
  }
}

# Cost Anomaly Detection on the cost-center tag: catches a runaway that the monthly forecast
# would only flag days later.
resource "aws_ce_anomaly_monitor" "pricing" {
  name         = "pricing-cost-center"
  monitor_type = "CUSTOM"
  monitor_specification = jsonencode({
    Tags = { Key = "cost-center", Values = [var.cost_center], MatchOptions = ["EQUALS"] }
  })
}

resource "aws_ce_anomaly_subscription" "pricing" {
  name             = "pricing-anomalies"
  frequency        = "IMMEDIATE"
  monitor_arn_list = [aws_ce_anomaly_monitor.pricing.arn]
  subscriber {
    type    = "SNS"
    address = aws_sns_topic.budget_alerts.arn
  }
  threshold_expression {
    dimension {
      key           = "ANOMALY_TOTAL_IMPACT_ABSOLUTE"
      match_options = ["GREATER_THAN_OR_EQUAL"]
      values        = ["100"]
    }
  }
}

output "budget_alerts_topic_arn" {
  value = aws_sns_topic.budget_alerts.arn
}

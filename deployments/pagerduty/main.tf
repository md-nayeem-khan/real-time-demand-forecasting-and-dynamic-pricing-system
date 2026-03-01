# PagerDuty as code (issue #24): one team + service + escalation policy + two on-call schedules per
# owning team (the `team` label on every Prometheus alert), and one Events API v2 integration per
# service whose key Alertmanager reads from /tmp/pagerduty-<team>.
#
#   cd deployments/pagerduty
#   terraform init && terraform apply -var-file=oncall.tfvars      # PAGERDUTY_TOKEN in the env
#   terraform output -json routing_keys  ->  the `alertmanager-pagerduty` Secret (keys = team names)
#
# Escalation: primary on-call (acknowledge within 15 min) -> secondary on-call (15 min) -> team
# lead. Critical alerts are high urgency (phone, any hour); warnings are low urgency (push/e-mail,
# no wake-ups) via severity_based urgency. Incidents auto-resolve when Alertmanager resolves them.

terraform {
  required_version = ">= 1.6"
  required_providers {
    pagerduty = {
      source  = "PagerDuty/pagerduty"
      version = "~> 3.15"
    }
  }
}

provider "pagerduty" {} # token from PAGERDUTY_TOKEN

locals {
  members = merge([
    for team, t in var.teams : {
      for email in distinct(concat(t.primary, t.secondary, [t.lead])) : "${team}/${email}" => {
        team  = team
        email = email
      }
    }
  ]...)
  users = toset(flatten([for t in var.teams : concat(t.primary, t.secondary, [t.lead])]))
}

data "pagerduty_user" "u" {
  for_each = local.users
  email    = each.value
}

resource "pagerduty_team" "t" {
  for_each    = var.teams
  name        = "pricing-${each.key}"
  description = each.value.description
}

resource "pagerduty_team_membership" "m" {
  for_each = local.members
  team_id  = pagerduty_team.t[each.value.team].id
  user_id  = data.pagerduty_user.u[each.value.email].id
  role     = "responder"
}

# Weekly rotation handed over on Monday 10:00 in the team's time zone (never on a Friday night).
resource "pagerduty_schedule" "primary" {
  for_each  = var.teams
  name      = "pricing-${each.key} primary"
  time_zone = each.value.time_zone
  teams     = [pagerduty_team.t[each.key].id]

  layer {
    name                         = "weekly"
    start                        = var.rotation_start
    rotation_virtual_start       = var.rotation_start
    rotation_turn_length_seconds = 604800
    users                        = [for e in each.value.primary : data.pagerduty_user.u[e].id]
  }
}

resource "pagerduty_schedule" "secondary" {
  for_each  = var.teams
  name      = "pricing-${each.key} secondary"
  time_zone = each.value.time_zone
  teams     = [pagerduty_team.t[each.key].id]

  layer {
    name                         = "weekly"
    start                        = var.rotation_start
    rotation_virtual_start       = var.rotation_start
    rotation_turn_length_seconds = 604800
    users                        = [for e in each.value.secondary : data.pagerduty_user.u[e].id]
  }
}

resource "pagerduty_escalation_policy" "p" {
  for_each  = var.teams
  name      = "pricing-${each.key}"
  num_loops = 2
  teams     = [pagerduty_team.t[each.key].id]

  rule {
    escalation_delay_in_minutes = 15
    target {
      type = "schedule_reference"
      id   = pagerduty_schedule.primary[each.key].id
    }
  }
  rule {
    escalation_delay_in_minutes = 15
    target {
      type = "schedule_reference"
      id   = pagerduty_schedule.secondary[each.key].id
    }
  }
  rule {
    escalation_delay_in_minutes = 30
    target {
      type = "user_reference"
      id   = data.pagerduty_user.u[each.value.lead].id
    }
  }
}

resource "pagerduty_service" "s" {
  for_each                = var.teams
  name                    = "pricing-${each.key}"
  description             = "Alerts routed by Alertmanager for team=${each.key}"
  escalation_policy       = pagerduty_escalation_policy.p[each.key].id
  acknowledgement_timeout = 1800 # re-page if acknowledged but not resolved within 30 min
  auto_resolve_timeout    = "null"
  alert_creation          = "create_alerts_and_incidents"

  incident_urgency_rule {
    type = "constant"
    # severity_based: Events API severity critical/error -> high, warning/info -> low
    urgency = "severity_based"
  }
}

# Intelligent grouping: one incident per outage, not one per alert.
resource "pagerduty_alert_grouping_setting" "g" {
  name     = "pricing-intelligent"
  type     = "intelligent"
  services = [for s in pagerduty_service.s : s.id]
  config {}
}

resource "pagerduty_service_integration" "alertmanager" {
  for_each = var.teams
  name     = "Alertmanager"
  type     = "events_api_v2_inbound_integration"
  service  = pagerduty_service.s[each.key].id
}

# Business service: the status page / stakeholder view ("is pricing up?") across team services.
resource "pagerduty_business_service" "pricing" {
  name        = "Dynamic pricing"
  description = "Rider-facing price computation and the data pipeline behind it"
}

resource "pagerduty_service_dependency" "d" {
  for_each = var.teams
  dependency {
    dependent_service {
      id   = pagerduty_business_service.pricing.id
      type = "business_service"
    }
    supporting_service {
      id   = pagerduty_service.s[each.key].id
      type = "service"
    }
  }
}

variable "teams" {
  description = <<-EOT
    One entry per `team` label used in deployments/observability/prometheus/rules. Users are
    looked up by e-mail and must already exist in PagerDuty (SSO provisioning).
  EOT
  type = map(object({
    description = string
    time_zone   = string
    primary     = list(string) # weekly rotation, in order
    secondary   = list(string)
    lead        = string # last escalation step
  }))

  validation {
    condition     = alltrue([for t in values(var.teams) : length(t.primary) >= 2 && length(t.secondary) >= 1])
    error_message = "Each team needs at least two people in the primary rotation and one secondary."
  }
}

variable "rotation_start" {
  description = "RFC 3339 start of the weekly rotations: a Monday 10:00 local time"
  type        = string
  default     = "2027-01-04T10:00:00+06:00"
}

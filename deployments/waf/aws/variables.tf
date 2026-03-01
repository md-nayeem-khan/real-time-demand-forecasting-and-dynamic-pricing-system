variable "region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "production"
}

variable "cost_center" {
  type    = string
  default = "pricing-platform"
}

variable "alb_arns" {
  description = "ARNs of the regional ALBs in front of ingress-nginx (pricing + ingestion APIs)."
  type        = list(string)
}

variable "allow_cidrs" {
  description = "Partner egress / synthetic monitoring CIDRs that skip the rate-based rules."
  type        = list(string)
  default     = []
}

variable "block_cidrs" {
  description = "Incident blocks. Prefer short-lived entries; review weekly."
  type        = list(string)
  default     = []
}

variable "blocked_countries" {
  description = "ISO 3166-1 alpha-2 codes to block (sanctions / unserved markets). Owned by legal."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for c in var.blocked_countries : can(regex("^[A-Z]{2}$", c))])
    error_message = "Use upper-case ISO 3166-1 alpha-2 country codes, e.g. \"KP\"."
  }
}

variable "ip_rate_limit_per_5min" {
  description = "Per-IP requests per 5 minutes before the edge blocks. Keep above the API's own per-IP limit (25,000 / 5 min)."
  type        = number
  default     = 40000
  validation {
    condition     = var.ip_rate_limit_per_5min > 25000
    error_message = "Must stay above the API's per-IP limit, or clients lose the Retry-After contract."
  }
}

variable "token_rate_limit_per_5min" {
  description = "Per-IP requests per 5 minutes to /api/v1/auth/* (credential stuffing)."
  type        = number
  default     = 300
}

variable "count_only_rules" {
  description = "Managed rule groups to run in COUNT mode (new rules start here for a week)."
  type        = list(string)
  default     = ["AWSManagedRulesBotControlRuleSet"]
}

variable "log_retention_days" {
  type    = number
  default = 90
}

variable "blocked_requests_alarm_per_5min" {
  description = "Blocked requests per 5 minutes that page the security on-call."
  type        = number
  default     = 5000
}

variable "enable_shield_advanced" {
  description = "Add Shield Advanced protections (needs the account-level subscription)."
  type        = bool
  default     = false
}

variable "route53_zone_arn" {
  description = "Hosted zone to protect with Shield Advanced (optional)."
  type        = string
  default     = ""
}

variable "health_check_arn" {
  description = "Route 53 health check on /health of the pricing API, for health-based detection."
  type        = string
  default     = ""
}

variable "shield_auto_response_action" {
  description = "Shield L7 automatic mitigation: COUNT while tuning, BLOCK once trusted."
  type        = string
  default     = "COUNT"
  validation {
    condition     = contains(["COUNT", "BLOCK"], var.shield_auto_response_action)
    error_message = "COUNT or BLOCK."
  }
}

variable "pagerduty_cloudwatch_url" {
  description = "PagerDuty CloudWatch integration URL (security service). Empty: no subscription."
  type        = string
  default     = ""
  sensitive   = true
}

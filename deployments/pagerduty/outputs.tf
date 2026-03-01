output "routing_keys" {
  description = "Events API v2 integration keys per team: the alertmanager-pagerduty Secret"
  value       = { for k, v in pagerduty_service_integration.alertmanager : k => v.integration_key }
  sensitive   = true
}

output "services" {
  value = { for k, v in pagerduty_service.s : k => v.html_url }
}

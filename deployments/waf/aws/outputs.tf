output "web_acl_arn" {
  value = aws_wafv2_web_acl.pricing.arn
}

output "block_ip_set_id" {
  description = "For incident blocks: aws wafv2 update-ip-set --id <this> ... (docs/security/waf-ddos.md)"
  value       = aws_wafv2_ip_set.block.id
}

output "waf_log_group" {
  value = aws_cloudwatch_log_group.waf.name
}

output "edge_alerts_topic_arn" {
  value = aws_sns_topic.edge.arn
}

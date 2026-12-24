output "database_endpoint" {
  value = aws_db_instance.pg.address
}

output "gateway_dns" {
  value = "gateway.${aws_service_discovery_private_dns_namespace.ns.name}:8780"
}

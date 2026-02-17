#!/bin/sh
# Runs once, on first start of the primary (docker-entrypoint-initdb.d).
set -e

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
  -- streaming replication role + a slot so the primary retains WAL the replica still needs
  CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '${REPLICATION_PASSWORD}';
  SELECT pg_create_physical_replication_slot('replica_1');

  -- PgBouncer authenticates clients via auth_query against this SECURITY DEFINER
  -- function, so no password hashes are copied into PgBouncer's config.
  CREATE ROLE pgbouncer LOGIN PASSWORD '${PGBOUNCER_AUTH_PASSWORD}';
  CREATE SCHEMA pgbouncer AUTHORIZATION ${POSTGRES_USER};
  CREATE FUNCTION pgbouncer.get_auth(p_usename TEXT) RETURNS TABLE(usename name, passwd text)
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS
    \$\$ SELECT usename, passwd FROM pg_shadow WHERE usename = p_usename \$\$;
  REVOKE ALL ON FUNCTION pgbouncer.get_auth(TEXT) FROM PUBLIC;
  GRANT USAGE ON SCHEMA pgbouncer TO pgbouncer;
  GRANT EXECUTE ON FUNCTION pgbouncer.get_auth(TEXT) TO pgbouncer;

  CREATE DATABASE mlflow OWNER ${POSTGRES_USER};
  CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
EOSQL

echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"

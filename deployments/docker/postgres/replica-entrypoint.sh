#!/bin/sh
# Hot-standby replica: on first start clone the primary with pg_basebackup
# (using the replication slot created by primary-init.sh), then follow it.
set -e
PGDATA="${PGDATA:-/var/lib/postgresql/data}"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "replica: waiting for primary..."
  until pg_isready -h postgres-primary -U "$POSTGRES_USER" -q; do sleep 1; done
  rm -rf "${PGDATA:?}"/* 2>/dev/null || true
  echo "replica: cloning primary"
  PGPASSWORD="$REPLICATION_PASSWORD" pg_basebackup \
    -h postgres-primary -U replicator -D "$PGDATA" \
    -R -X stream -S replica_1 --checkpoint=fast --progress
  # -R wrote primary_conninfo (+ standby.signal); make sure the password is in it.
  if ! grep -q "password=" "$PGDATA/postgresql.auto.conf"; then
    echo "primary_conninfo = 'host=postgres-primary port=5432 user=replicator password=${REPLICATION_PASSWORD} application_name=replica_1'" >> "$PGDATA/postgresql.auto.conf"
  fi
  chmod 700 "$PGDATA"
fi

exec postgres -c hot_standby=on -c hot_standby_feedback=on -c max_connections=200

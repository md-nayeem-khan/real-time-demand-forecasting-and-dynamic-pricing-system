#!/bin/sh
# Restore PostgreSQL to a point in time from the MinIO/S3 backups.
#
#   scripts/pitr_restore.sh <target-time|latest> [base-backup-id]
#   scripts/pitr_restore.sh "2026-01-11 10:30:00+00"
#
# Starts a throw-away container ("pricing-pitr") with the recovered database on
# localhost:5440 so you can inspect / dump what you need BEFORE promoting
# anything. It never touches the live primary.
#
# Two images on purpose: amazon/aws-cli downloads (it has no tar/gzip), postgres extracts.
set -eu
TARGET="${1:?usage: pitr_restore.sh <target-time|latest> [base-backup-id]}"
BASE_ID="${2:-}"
NETWORK="${COMPOSE_NETWORK:-$(docker network ls --format '{{.Name}}' | grep -E '(^|_)default$' | grep -i pricing | head -n1)}"
BUCKET="${BACKUP_BUCKET:-backups}"
ENDPOINT="${S3_ENDPOINT_URL:-http://minio:9000}"
VOLUME="pricing-pitr-data"
# Recovery aborts if these are LOWER than on the primary (postgres-primary runs max_connections=200).
MAX_CONNECTIONS="${RESTORE_MAX_CONNECTIONS:-200}"
[ -n "$NETWORK" ] || { echo "restore: cannot find the compose network; set COMPOSE_NETWORK" >&2; exit 2; }

docker rm -f pricing-pitr >/dev/null 2>&1 || true
docker volume rm "$VOLUME" >/dev/null 2>&1 || true
docker volume create "$VOLUME" >/dev/null

# 1. download the base backup + all archived WAL
docker run --rm --network "$NETWORK" -v "$VOLUME:/restore" \
  -e AWS_ACCESS_KEY_ID="${S3_ACCESS_KEY:-minioadmin}" -e AWS_SECRET_ACCESS_KEY="${S3_SECRET_KEY:-minioadmin}" \
  -e AWS_DEFAULT_REGION=us-east-1 --entrypoint sh amazon/aws-cli -c "
    set -eu
    S3='aws --endpoint-url $ENDPOINT s3'
    BASE='$BASE_ID'
    if [ -z \"\$BASE\" ]; then BASE=\$(\$S3 ls s3://$BUCKET/postgres/base/ | awk '{print \$2}' | sort | tail -n1 | tr -d /); fi
    [ -n \"\$BASE\" ] || { echo 'restore: no base backup found in s3://$BUCKET/postgres/base/' >&2; exit 1; }
    echo \"restore: base backup \$BASE\"
    mkdir -p /restore/wal
    \$S3 cp s3://$BUCKET/postgres/base/\$BASE/base.tar.gz /restore/base.tar.gz --only-show-errors
    \$S3 sync s3://$BUCKET/postgres/wal/ /restore/wal --only-show-errors
  "

# 2. unpack as the postgres user, with the permissions postgres insists on
docker run --rm -v "$VOLUME:/restore" --entrypoint sh postgres:17-alpine -c "
  set -eu
  mkdir -p /restore/pgdata
  tar -xzf /restore/base.tar.gz -C /restore/pgdata
  rm -f /restore/base.tar.gz
  chown -R postgres:postgres /restore && chmod 700 /restore/pgdata
"

if [ "$TARGET" = "latest" ]; then RECOVERY_TARGET=""; else RECOVERY_TARGET="recovery_target_time = '$TARGET'
recovery_target_action = 'promote'"; fi

# 3. start in recovery; the WAL is replayed up to the target
docker run -d --name pricing-pitr --network "$NETWORK" -p 5440:5432 -v "$VOLUME:/restore" \
  -e PGDATA=/restore/pgdata --user postgres --entrypoint sh postgres:17-alpine -c "
    touch /restore/pgdata/recovery.signal
    cat >> /restore/pgdata/postgresql.auto.conf <<EOC
restore_command = 'cp /restore/wal/%f %p'
$RECOVERY_TARGET
EOC
    exec postgres -c archive_mode=off -c hot_standby=on -c max_connections=$MAX_CONNECTIONS -c max_wal_senders=10
  " >/dev/null
echo "restore: recovering... follow with: docker logs -f pricing-pitr"
echo "restore: when ready:  psql -h localhost -p 5440 -U pricing pricing"

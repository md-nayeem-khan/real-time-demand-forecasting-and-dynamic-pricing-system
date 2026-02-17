#!/bin/sh
# Takes a base backup every BASE_BACKUP_INTERVAL_SECONDS (and once at start) into /base/<ts>/.
# A backup is written to <ts>.tmp and renamed only when complete, so the uploader never sees a
# partial one. Uploading + remote retention is the postgres-backup service's job (aws-cli image),
# which keeps this image free of S3 tooling (no `apk add`: Docker builds behind restrictive
# networks cannot reach the package CDN).
set -eu
EVERY="${BASE_BACKUP_INTERVAL_SECONDS:-21600}"
KEEP_LOCAL="${LOCAL_KEEP:-2}"

until pg_isready -h postgres-primary -U "$POSTGRES_USER" -q; do sleep 2; done
export PGPASSWORD="$REPLICATION_PASSWORD"

while true; do
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  rm -rf "/base/$ts.tmp"
  pg_basebackup -h postgres-primary -U replicator -D "/base/$ts.tmp" -F tar -z -X fetch --checkpoint=fast
  mv "/base/$ts.tmp" "/base/$ts"
  echo "basebackup: $ts complete ($(du -sh "/base/$ts" | cut -f1))"
  # keep only the newest few locally; older ones are already in S3
  ls -1d /base/2* 2>/dev/null | sort | head -n "-$KEEP_LOCAL" | while read -r old; do rm -rf "$old"; done
  sleep "$EVERY"
done

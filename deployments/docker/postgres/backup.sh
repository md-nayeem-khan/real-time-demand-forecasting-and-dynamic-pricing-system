#!/bin/sh
# Continuous PITR shipping to S3/MinIO (runs in the amazon/aws-cli image):
#   * WAL segments archived by the primary (archive_command -> /wal_archive) are synced to
#     s3://$BACKUP_BUCKET/postgres/wal/ every WAL_SYNC_SECONDS.
#   * Complete base backups written by postgres-basebackup (/base/<ts>/) are uploaded once
#     (marker file .uploaded), then old ones beyond BACKUP_RETENTION_COUNT are pruned from S3.
#   * Remote WAL is expired by the bucket lifecycle rule (see minio/init.sh), not here.
# Restore: scripts/pitr_restore.sh  (runbook: docs/runbooks/postgres-pitr.md)
set -eu
BUCKET="${BACKUP_BUCKET:-backups}"
S3="aws --endpoint-url ${S3_ENDPOINT_URL} s3"
WAL_SYNC="${WAL_SYNC_SECONDS:-15}"
KEEP="${BACKUP_RETENTION_COUNT:-7}"
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"

until $S3 ls "s3://$BUCKET" >/dev/null 2>&1; do echo "backup: waiting for bucket $BUCKET"; sleep 2; done

upload_new_base_backups() {
  for dir in /base/2*; do
    [ -d "$dir" ] || continue
    [ -f "$dir/.uploaded" ] && continue
    ts=$(basename "$dir")
    $S3 cp --only-show-errors "$dir/base.tar.gz" "s3://$BUCKET/postgres/base/$ts/base.tar.gz"
    [ -f "$dir/backup_manifest" ] && $S3 cp --only-show-errors "$dir/backup_manifest" "s3://$BUCKET/postgres/base/$ts/backup_manifest"
    touch "$dir/.uploaded"
    echo "backup: base backup $ts uploaded"
    prune_remote
  done
}

prune_remote() {
  count=$($S3 ls "s3://$BUCKET/postgres/base/" | wc -l)
  if [ "$count" -gt "$KEEP" ]; then
    $S3 ls "s3://$BUCKET/postgres/base/" | awk '{print $2}' | sort | head -n "$((count - KEEP))" | while read -r old; do
      $S3 rm --recursive --only-show-errors "s3://$BUCKET/postgres/base/$old"
      echo "backup: pruned $old"
    done
  fi
}

while true; do
  $S3 sync --only-show-errors /wal_archive "s3://$BUCKET/postgres/wal/"
  upload_new_base_backups
  sleep "$WAL_SYNC"
done

#!/bin/sh
# Buckets: models (versioned artifacts), features (offline store, 2y), backups (PITR),
# mlflow (experiment artifacts), flink (checkpoints + savepoints: s3://flink/...).
# Uses the AWS CLI (any S3-compatible store works the same way in production).
set -eu
export AWS_ACCESS_KEY_ID="$MINIO_ROOT_USER" AWS_SECRET_ACCESS_KEY="$MINIO_ROOT_PASSWORD" AWS_DEFAULT_REGION=us-east-1
S3="aws --endpoint-url http://minio:9000"

until $S3 s3 ls >/dev/null 2>&1; do sleep 1; done
for b in models features backups mlflow flink compliance-archive; do
  $S3 s3api head-bucket --bucket "$b" 2>/dev/null || $S3 s3 mb "s3://$b"
done

# Every model artifact version is kept: rollback = point at an older version (never overwrite).
$S3 s3api put-bucket-versioning --bucket models --versioning-configuration Status=Enabled

# features: 2-year offline retention. backups: WAL is only useful together with a base backup,
# and base backups are pruned by backup.sh, so WAL older than 3 days is dead weight.
$S3 s3api put-bucket-lifecycle-configuration --bucket features --lifecycle-configuration \
  '{"Rules":[{"ID":"features-2y","Status":"Enabled","Filter":{"Prefix":""},"Expiration":{"Days":730}}]}' || true
$S3 s3api put-bucket-lifecycle-configuration --bucket backups --lifecycle-configuration \
  '{"Rules":[{"ID":"wal-3d","Status":"Enabled","Filter":{"Prefix":"postgres/wal/"},"Expiration":{"Days":3}}]}' || true
# compliance-archive: pruned compliance audit log segments + privacy request proofs (2 years).
$S3 s3api put-bucket-versioning --bucket compliance-archive --versioning-configuration Status=Enabled
$S3 s3api put-bucket-lifecycle-configuration --bucket compliance-archive --lifecycle-configuration \
  '{"Rules":[{"ID":"compliance-2y","Status":"Enabled","Filter":{"Prefix":""},"Expiration":{"Days":730}}]}' || true

# Encryption at rest (issue #18): default SSE-S3 (AES-256) on every bucket, served by the KMS key
# configured on the minio service (MINIO_KMS_SECRET_KEY). Fails loudly if no KMS is configured.
for b in models features backups mlflow flink compliance-archive; do
  $S3 s3api put-bucket-encryption --bucket "$b" --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
done
echo "minio buckets ready (SSE-S3 enabled)"

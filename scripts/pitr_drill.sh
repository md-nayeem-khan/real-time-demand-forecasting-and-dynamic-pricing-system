#!/bin/sh
# Prove that PITR works on THIS stack: insert a marker row, note the time, delete the row ("the
# accident"), restore to the moment before the delete into a throw-away instance, check the row is
# back, then clean up. Needs `make up-core` to have been running for a couple of minutes (a base
# backup must exist).     scripts/pitr_drill.sh
set -eu
PRIMARY="${PRIMARY_CONTAINER:-$(docker ps --format '{{.Names}}' | grep -E 'postgres-primary' | head -n1)}"
[ -n "$PRIMARY" ] || { echo "drill: postgres-primary is not running (make up-core)" >&2; exit 2; }
q() { docker exec "$PRIMARY" psql -U pricing -d pricing -Atc "$1"; }
MARK="pitr-drill-$(date +%s)"
cleanup() { docker rm -f pricing-pitr >/dev/null 2>&1 || true; docker volume rm pricing-pitr-data >/dev/null 2>&1 || true; q "DELETE FROM products WHERE product_type='$MARK'" >/dev/null 2>&1 || true; }
trap cleanup EXIT

q "INSERT INTO products(product_type,name) VALUES ('$MARK','pitr drill')" >/dev/null
sleep 3
T_GOOD=$(q "SELECT to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')||'+00'")
sleep 3
q "DELETE FROM products WHERE product_type='$MARK'" >/dev/null
echo "drill: marker '$MARK' inserted, deleted at T+6s; recovery target $T_GOOD"

q "SELECT pg_switch_wal()" >/dev/null           # close the segment holding the DELETE so it is archived
echo "drill: waiting for the WAL to reach S3..."; sleep "${WAL_WAIT_SECONDS:-35}"

sh "$(dirname "$0")/pitr_restore.sh" "$T_GOOD" >/dev/null
echo "drill: recovering..."
for _ in $(seq 1 60); do
  if [ "$(docker exec pricing-pitr psql -U pricing -d pricing -Atc 'select pg_is_in_recovery()' 2>/dev/null || echo x)" = "f" ]; then break; fi
  sleep 3
done
FOUND=$(docker exec pricing-pitr psql -U pricing -d pricing -Atc "SELECT count(*) FROM products WHERE product_type='$MARK'" 2>/dev/null || echo 0)
LIVE=$(q "SELECT count(*) FROM products WHERE product_type='$MARK'")
if [ "$FOUND" = "1" ] && [ "$LIVE" = "0" ]; then
  echo "drill: PASS - row restored in the recovered instance, still deleted on the live primary"
else
  echo "drill: FAIL - recovered=$FOUND (want 1), live=$LIVE (want 0)" >&2; exit 1
fi

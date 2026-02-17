#!/bin/sh
# One-shot: form the 6-node cluster (3 masters, 1 replica each). Idempotent.
set -eu
NODES="redis-node-1:7001 redis-node-2:7002 redis-node-3:7003 redis-node-4:7004 redis-node-5:7005 redis-node-6:7006"
ADDRS=""
for n in $NODES; do
  host="${n%%:*}"; port="${n##*:}"
  until redis-cli -h "$host" -p "$port" ping >/dev/null 2>&1; do sleep 1; done
  ip=$(getent hosts "$host" | awk '{print $1}')   # redis-cli --cluster create wants IPs
  ADDRS="$ADDRS $ip:$port"
done
if redis-cli -h redis-node-1 -p 7001 cluster info | grep -q "cluster_state:ok"; then
  echo "cluster already formed"; exit 0
fi
# shellcheck disable=SC2086
redis-cli --cluster create $ADDRS --cluster-replicas 1 --cluster-yes
until redis-cli -h redis-node-1 -p 7001 cluster info | grep -q "cluster_state:ok"; do sleep 1; done
echo "cluster ready"

#!/bin/bash
# 檢查 MongoDB replica set:成員數正確、剛好 1 個 PRIMARY、其餘都是 SECONDARY、全部健康。
# 用法:scripts/mongo_rs_check.sh [預期節點數,預設 3]     不符合就 exit 1(可以放進腳本或 CI)
# 可調:NAMESPACE(預設 default)
set -euo pipefail
EXPECTED=${1:-3}
NS=${NAMESPACE:-default}

# 用任何一個活著的節點問狀態(被殺掉的那個可能正在重建)。帳密用 Pod 裡已有的環境變數,不經過這台電腦。
for i in $(seq 0 $((EXPECTED - 1))); do
  out=$(kubectl -n "$NS" exec "mongo-$i" -c mongo -- bash -c 'mongosh --quiet -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --eval "rs.status().members.forEach(m => print(m.name.split(\".\")[0], m.stateStr, m.health))"' 2>/dev/null) && [ -n "$out" ] && break
done
[ -n "${out:-}" ] || { echo "FAIL: no mongo pod answered rs.status()"; exit 1; }
echo "$out"

total=$(echo "$out" | wc -l | tr -d ' ')
primary=$(echo "$out" | grep -c ' PRIMARY 1$' || true)
secondary=$(echo "$out" | grep -c ' SECONDARY 1$' || true)
if [ "$total" = "$EXPECTED" ] && [ "$primary" = 1 ] && [ "$secondary" = $((EXPECTED - 1)) ]; then
  echo "OK: $total members, 1 PRIMARY, $secondary SECONDARY"
else
  echo "FAIL: expected $EXPECTED healthy members with 1 PRIMARY, got total=$total primary=$primary secondary=$secondary"; exit 1
fi

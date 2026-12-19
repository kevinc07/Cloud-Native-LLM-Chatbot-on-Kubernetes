#!/bin/bash
# 從 scripts/backup.sh 產生的備份還原 MongoDB。
# 用法:scripts/restore.sh <備份檔 | latest> --yes
# 可調:NAMESPACE(default)、BACKUP_DIR(./backups)、DB(chatbot)
#
# 會「覆蓋」:--drop 先刪掉現有的 collection 再還原,備份之後才寫入的對話會消失(= RPO)。所以必須明確加 --yes。
# 還原後要清掉 Redis 的 chat:* 快取,否則使用者會讀到還原前的舊歷史(快取命中時不看 Mongo 內容)。
set -euo pipefail
NS=${NAMESPACE:-default}
BACKUP_DIR=${BACKUP_DIR:-./backups}
DB=${DB:-chatbot}
src=${1:-}
[[ "$DB" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "invalid DB name"; exit 1; }
[ -n "$src" ] || { echo "usage: $0 <backup file | latest> --yes"; exit 1; }
if [ "$src" = latest ]; then src=$(ls -1 "$BACKUP_DIR/$DB"-*.archive.gz 2>/dev/null | sort -r | head -1); fi
[ -f "$src" ] || { echo "backup not found: ${src:-none in $BACKUP_DIR}"; exit 1; }
gzip -t "$src" || { echo "corrupt backup: $src"; exit 1; }
if [ "${2:-}" != "--yes" ]; then
  echo "This REPLACES database '$DB' in context '$(kubectl config current-context)' (namespace $NS) with $src"
  echo "Conversations written after that backup will be lost. Re-run with --yes to continue."; exit 1
fi

pod=$(kubectl -n "$NS" get pod -l app=mongo -o jsonpath='{range .items[*]}{.metadata.name} {.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' | awk '$2=="True"{print $1; exit}')
[ -n "$pod" ] || { echo "no Ready mongo pod"; exit 1; }
kubectl -n "$NS" exec -i "$pod" -c mongo -- bash -c 'mongorestore --host "${MONGO_TOOLS_HOST:-localhost:27017}" -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --nsInclude "$0.*" --archive --gzip --drop --stopOnError' "$DB" < "$src"

if kubectl -n "$NS" get deploy redis >/dev/null 2>&1; then
  kubectl -n "$NS" exec deploy/redis -- sh -c 'redis-cli --scan --pattern "chat:*" | xargs -r -n 500 redis-cli del >/dev/null; echo "redis chat:* keys left: $(redis-cli --scan --pattern "chat:*" | wc -l)"' \
    || echo "WARNING: could not clear the Redis cache; clear it by hand or wait for the TTL (30 min)"
fi
echo "restored from $src"

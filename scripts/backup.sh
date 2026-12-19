#!/bin/bash
# 備份 MongoDB(mongodump)到本機目錄,檔名帶時間戳,只保留最近 N 份。
# 用法:scripts/backup.sh
# 可調:NAMESPACE(default)、BACKUP_DIR(./backups)、KEEP(7)、DB(chatbot)
#
# mongodump 在 mongo Pod 裡執行、結果直接串流到本機:不需要在本機裝 MongoDB 工具,也不需要開 port。
# 先寫到 .partial,成功且通過檢查才改名:中途失敗不會留下「看起來正常」的壞備份,也不會因此刪掉舊備份。
set -euo pipefail
NS=${NAMESPACE:-default}
BACKUP_DIR=${BACKUP_DIR:-./backups}
KEEP=${KEEP:-7}
DB=${DB:-chatbot}
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || { echo "KEEP must be a positive integer"; exit 1; }
[[ "$DB" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "invalid DB name"; exit 1; }

umask 077   # 備份含完整對話內容,只有自己能讀
mkdir -p "$BACKUP_DIR"
file="$BACKUP_DIR/$DB-$(date -u +%Y%m%dT%H%M%SZ).archive.gz"
trap 'rm -f "$file.partial"' EXIT

# 任何一個 Ready 的節點都可以執行;MONGO_TOOLS_HOST 是整個 replica set,工具會自己連到 primary。
pod=$(kubectl -n "$NS" get pod -l app=mongo -o jsonpath='{range .items[*]}{.metadata.name} {.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' | awk '$2=="True"{print $1; exit}')
[ -n "$pod" ] || { echo "no Ready mongo pod"; exit 1; }

kubectl -n "$NS" exec "$pod" -c mongo -- bash -c 'mongodump --quiet --host "${MONGO_TOOLS_HOST:-localhost:27017}" -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --db "$0" --archive --gzip' "$DB" > "$file.partial"
gzip -t "$file.partial" && [ -s "$file.partial" ] || { echo "backup is empty or corrupt"; exit 1; }
mv "$file.partial" "$file"
echo "backup written: $file ($(wc -c < "$file" | tr -d ' ') bytes)"

# 保留最近 N 份(檔名的 UTC 時間戳字典序 = 時間序)
ls -1 "$BACKUP_DIR/$DB"-*.archive.gz | sort -r | tail -n +$((KEEP + 1)) | while read -r old; do rm -f "$old"; echo "removed old backup: $old"; done

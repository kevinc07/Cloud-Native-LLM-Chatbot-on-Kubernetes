"""對話紀錄的儲存層:MongoDB = source of truth,Redis = 快取(cache-aside)。

main.py 只呼叫這裡的 get_history / append_turn,不直接碰 pymongo 或 redis。

讀取(get_history):
    1. 先查 Redis(key = chat:<conversation_id>,值是最近 N 則訊息)。命中就直接回。
    2. 沒命中(miss:過期、冷啟動、新對話)→ 從 Mongo 讀最近 N 則 → 回填 Redis 並設 TTL。
    3. Redis 連不上 → 降級為直讀 Mongo(變慢但不壞),不回填,記一筆 error。
寫入(append_turn):
    1. 先寫 Mongo(唯一的 source of truth)。失敗就丟例外,呼叫端回 503;寫入結果不明(逾時)所以作廢該對話的快取。
    2. Mongo 成功後更新 Redis:key 還在就 append + 截斷 + 重設 TTL;key 不在就不寫(下次讀取從 Mongo 重建)。
       寫 Redis 失敗就嘗試 DEL 該 key,只記 log、不中斷服務;TTL 是最後一道保險。

Redis 的每個指令都經過 circuit breaker(circuit_breaker.py):Redis 壞掉時直接跳過,不讓每個請求都等逾時。

不變的規則:無論命中與否,送給 LLM 的永遠是「最近 N 則」——快取只影響延遲,不影響模型看到的內容。
同一段對話同時寫入:用 version 欄位做樂觀鎖(見 append_turn),偵測到衝突就重試並作廢快取。
"""
import json
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote_plus

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError
from redis.exceptions import RedisError

from circuit_breaker import ALLOW, DENY, PROBE, STATE_VALUE, CircuitBreaker
from metrics import (
    CACHE_REQUESTS,
    REDIS_BREAKER_DEGRADED,
    REDIS_BREAKER_STATE,
    REDIS_BREAKER_TRIPS,
    VERSION_CONFLICTS,
)

__all__ = ["ChatHistoryStore", "PyMongoError", "DuplicateKeyError", "VersionConflict"]

KEY_PREFIX = "chat:"
TITLE_MAX_CHARS = 30
DIRTY_MAX = 10_000  # breaker 跳閘期間記住「快取可能過期」的對話數上限,超過就退回 SCAN 清理


class VersionConflict(Exception):
    """同一段對話一直有別人搶先寫入,重試次數用完。呼叫端回 409。"""


class _Bypassed(Exception):
    """breaker 跳閘中,這次沒有碰 Redis。不是錯誤,呼叫端直接走降級路徑。"""


def build_mongo_uri(host: str, port: str, username: str, password: str) -> str:
    """單節點:MONGO_HOST=mongo。Replica set:MONGO_HOST 放逗號分隔的多個節點,並設 MONGO_REPLICA_SET。

    replica set 模式下:
      - 把所有節點列給 driver,它自己找出 primary、failover 後自動換(不需要負載平衡器)。
      - w=majority:寫入要「多數節點(3 個裡的 2 個)」確認才算成功。primary 當場掛掉時,已回報成功的寫入
        不會在選舉後消失(沒有 majority 確認的寫入,新 primary 可能沒有,會被 rollback)。代價是寫入多等一次複製。
      - wTimeoutMS:拿不到 majority 時最多等這麼久就回錯,不無限等(例如 3 個節點掛了 2 個)。
      - readPreference=primary(預設):讀到的一定是最新的。讀 secondary 會有複製延遲,
        而這個服務「寫完馬上讀」(下一輪對話立刻要用剛寫入的歷史),過期的讀取會讓模型少看到最近的對話。
      - retryWrites / retryReads:選舉期間遇到可重試的錯誤,driver 自動重試一次。
    """
    hosts = ",".join(h.strip() if ":" in h else f"{h.strip()}:{port}" for h in host.split(",") if h.strip())
    uri = f"mongodb://{quote_plus(username)}:{quote_plus(password)}@{hosts}/?authSource=admin"
    replica_set = os.getenv("MONGO_REPLICA_SET", "")
    if replica_set:
        uri += (
            f"&replicaSet={replica_set}"
            f"&w={os.getenv('MONGO_WRITE_CONCERN', 'majority')}"
            f"&wTimeoutMS={os.getenv('MONGO_WRITE_TIMEOUT_MS', '5000')}"
            f"&readPreference={os.getenv('MONGO_READ_PREFERENCE', 'primary')}"
            "&retryWrites=true&retryReads=true"
        )
    return uri


def make_breaker() -> CircuitBreaker:
    """參數可由環境變數調整(values.yaml 的 redis.breaker.*);預設值的理由見 docs/circuit-breaker-drill.md。"""
    return CircuitBreaker(
        consecutive_failures=int(os.getenv("REDIS_BREAKER_CONSECUTIVE_FAILURES", "5")),
        window_seconds=float(os.getenv("REDIS_BREAKER_WINDOW_SECONDS", "10")),
        failure_rate=float(os.getenv("REDIS_BREAKER_FAILURE_RATE", "0.5")),
        min_calls=int(os.getenv("REDIS_BREAKER_MIN_CALLS", "10")),
        open_seconds=float(os.getenv("REDIS_BREAKER_OPEN_SECONDS", "30")),
        on_state_change=lambda old, new: (
            REDIS_BREAKER_STATE.set(STATE_VALUE[new]),
            print(f"[redis] circuit breaker {old} -> {new}", flush=True),
        ),
        on_trip=lambda: REDIS_BREAKER_TRIPS.inc(),
    )


class ChatHistoryStore:
    def __init__(self, col=None, redis_client=None, ttl_seconds=1800, max_messages=20, breaker=None, write_retries=3):
        # col=None(沒設 Mongo,例如本機直接跑)→ 退回程序內的 dict,只供開發用。
        self._col = col
        self._redis = redis_client
        self._ttl = ttl_seconds
        self._max = max_messages
        self._write_retries = write_retries  # 版本衝突時最多重試幾次(不含第一次)
        self._index_ready = False
        self._local: dict[str, list[dict]] = {}
        self._local_meta: dict[str, dict] = {}  # 無 Mongo 時:cid → {user_id, title, updated_at}
        # breaker 跳閘期間,我們「寫了 Mongo 但沒能更新 / 刪除 Redis」的對話。Redis 恢復時,
        # 裡面可能還留著舊資料(例如只是網路中斷、Redis 沒重啟),所以恢復的當下要把這些 key 清掉,
        # 否則下一次讀取會命中過期的歷史(少了跳閘期間的對話)。
        self._breaker = breaker
        self._dirty: set[str] = set()
        self._dirty_overflow = False
        self._dirty_lock = threading.Lock()
        if breaker is not None:
            breaker._on_close = self._invalidate_dirty

    @property
    def enabled(self) -> bool:
        return self._col is not None

    @property
    def cache_enabled(self) -> bool:
        return self._redis is not None

    @classmethod
    def from_env(cls) -> "ChatHistoryStore":
        """帳密由 K8s Secret 注入(MONGO_USERNAME / MONGO_PASSWORD),不寫死。"""
        host = os.getenv("MONGO_HOST", "")
        port = os.getenv("MONGO_PORT", "27017")
        username = os.getenv("MONGO_USERNAME", "")
        password = os.getenv("MONGO_PASSWORD", "")
        db = os.getenv("MONGO_DB", "chatbot")

        col = None
        if host and username and password:
            # 帳密要 URL-encode,密碼含 @ : / 之類字元時才不會把 URI 弄壞。
            client = MongoClient(
                build_mongo_uri(host, port, username, password),
                serverSelectionTimeoutMS=int(os.getenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "3000")),
            )
            col = client[db]["conversations"]

        redis_client = None
        redis_host = os.getenv("REDIS_HOST", "")
        if redis_host:
            import redis

            # 短逾時:Redis 掛掉時要快速失敗並降級,不能把每個請求都拖住。
            redis_client = redis.Redis(
                host=redis_host,
                port=int(os.getenv("REDIS_PORT", "6379")),
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
                decode_responses=True,
            )
        breaker = make_breaker() if redis_client is not None and os.getenv("REDIS_BREAKER_ENABLED", "true").lower() == "true" else None
        return cls(
            col=col,
            redis_client=redis_client,
            ttl_seconds=int(os.getenv("REDIS_TTL_SECONDS", "1800")),
            max_messages=int(os.getenv("HISTORY_MAX_MESSAGES", "20")),
            breaker=breaker,
            write_retries=int(os.getenv("CHAT_WRITE_RETRIES", "3")),
        )

    # ---- Redis 呼叫的統一入口(circuit breaker)---------------------------------------
    def _rx(self, fn, *args, **kwargs):
        """所有 Redis 指令都經過這裡。breaker 跳閘 → 直接丟 _Bypassed(不碰 Redis、不等逾時);
        否則照常呼叫,並把成功/失敗回報給 breaker。"""
        br = self._breaker
        if br is None:
            return fn(*args, **kwargs)
        verdict = br.allow()
        if verdict == DENY:
            REDIS_BREAKER_DEGRADED.inc()
            raise _Bypassed()
        if verdict == PROBE:
            # 半開:先用 PING 試探,確認 Redis 回來了,並在「真正的指令」之前先清掉過期 key
            # (避免這次讀取就命中舊資料)。PING 失敗 → 重新跳閘,這次請求降級。
            try:
                self._redis.ping()
            except RedisError:
                br.record_failure()
                REDIS_BREAKER_DEGRADED.inc()
                raise _Bypassed()
            br.record_success()  # 觸發 on_close → _invalidate_dirty
        try:
            result = fn(*args, **kwargs)
        except RedisError:
            br.record_failure()
            raise
        br.record_success()
        return result

    def _mark_dirty(self, conversation_id: str) -> None:
        with self._dirty_lock:
            if len(self._dirty) >= DIRTY_MAX:
                self._dirty_overflow = True
                self._dirty.clear()
            if not self._dirty_overflow:
                self._dirty.add(conversation_id)

    def _invalidate_dirty(self) -> None:
        """breaker 從跳閘恢復為 closed 時呼叫:清掉跳閘期間可能過期的 key。失敗只記 log,TTL 兜底。"""
        with self._dirty_lock:
            ids, overflow = list(self._dirty), self._dirty_overflow
            self._dirty.clear()
            self._dirty_overflow = False
        try:
            if overflow:  # 記不下了:掃描所有 chat:* 清掉(代價:全部對話下次讀取都 miss 一次)
                for key in self._redis.scan_iter(match=KEY_PREFIX + "*", count=500):
                    self._redis.delete(key)
            elif ids:
                self._redis.delete(*[KEY_PREFIX + i for i in ids])
            if ids or overflow:
                print(f"[redis] recovery: invalidated {'all' if overflow else len(ids)} possibly stale cache keys", flush=True)
        except RedisError as e:
            print(f"[redis] recovery invalidation failed (TTL will expire them): {e}", flush=True)

    # ---- Mongo ------------------------------------------------------------
    def ensure_index(self) -> None:
        """替 conversation_id 建唯一索引(冪等)。啟動時 Mongo 可能還沒 ready,
        所以失敗只記 log,第一次寫入前會再試一次。"""
        if not self.enabled or self._index_ready:
            return
        try:
            self._col.create_index([("conversation_id", ASCENDING)], unique=True)
            # 「列出某使用者的對話,最近更新的在前」用的索引
            self._col.create_index([("user_id", ASCENDING), ("updated_at", DESCENDING)])
            self._index_ready = True
        except PyMongoError as e:
            print(f"[mongo] create_index failed, will retry: {e}", flush=True)

    def _mongo_history(self, conversation_id: str) -> list[dict]:
        doc = self._col.find_one(
            {"conversation_id": conversation_id},
            {"_id": 0, "messages": {"$slice": -self._max}},
        )
        if not doc:
            return []
        return [{"role": m["role"], "content": m["content"]} for m in doc["messages"]]

    # ---- 讀 ---------------------------------------------------------------
    def get_history(self, conversation_id: str) -> list[dict]:
        """回傳最近 N 則 [{"role","content"}, ...]。Mongo 讀取失敗會丟 PyMongoError。"""
        if not self.enabled:
            return list(self._local.get(conversation_id, []))[-self._max :]

        key = KEY_PREFIX + conversation_id
        cache_ok = self._redis is not None
        if cache_ok:
            try:
                raw = self._rx(self._redis.lrange, key, 0, -1)
                if raw:
                    CACHE_REQUESTS.labels("hit").inc()
                    return [json.loads(x) for x in raw]
                CACHE_REQUESTS.labels("miss").inc()
            except _Bypassed:
                cache_ok = False  # breaker 跳閘:直讀 Mongo,不記 error(跳閘本身有專屬指標)
            except RedisError as e:
                cache_ok = False
                CACHE_REQUESTS.labels("error").inc()
                print(f"[redis] read failed, falling back to mongo: {e}", flush=True)

        history = self._mongo_history(conversation_id)
        if cache_ok and history:
            self._refill(key, history)
        return history

    def _refill(self, key: str, history: list[dict]) -> None:
        def run():
            pipe = self._redis.pipeline()  # 預設 transaction=True(MULTI/EXEC)
            pipe.delete(key)
            pipe.rpush(key, *[json.dumps(m, ensure_ascii=False) for m in history])
            pipe.expire(key, self._ttl)
            pipe.execute()

        try:
            self._rx(run)
        except _Bypassed:
            pass
        except RedisError as e:
            print(f"[redis] refill failed (ignored): {e}", flush=True)

    # ---- 寫 ---------------------------------------------------------------
    def append_turn(
        self,
        conversation_id: str,
        user_id: str,
        user_text: str,
        bot_text: str,
        expected_version: Optional[int] = None,
    ) -> int:
        """把一輪對話(user + bot 兩則)寫進 Mongo,成功後更新快取,回傳新的 version。

        樂觀鎖:expected_version 是「讀歷史時看到的版本」(None = 現在才讀)。寫入的 filter 帶著它,
        版本對不上代表期間有人先寫了 → 重讀版本再試,最多重試 write_retries 次,還是不行就丟 VersionConflict。
        重試只重做「寫入」,不會重新呼叫 LLM(理由見 docs/design.md)。

        Mongo 寫入失敗會丟 PyMongoError;對話屬於別人會丟 DuplicateKeyError。"""
        if not self.enabled:
            hist = self._local.setdefault(conversation_id, [])
            hist += [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": bot_text},
            ]
            del hist[: -self._max]
            now = datetime.now(timezone.utc)
            meta = self._local_meta.setdefault(
                conversation_id,
                {"user_id": user_id, "title": _make_title(user_text), "created_at": now, "version": 0},
            )
            meta["updated_at"] = now
            meta["version"] += 1
            return meta["version"]

        self.ensure_index()
        version = expected_version
        if version is None:
            meta = self._read_meta(conversation_id)
            version = meta[1] if meta else 0
        conflicted = False
        for attempt in range(self._write_retries + 1):
            try:
                if self._try_append(conversation_id, user_id, user_text, bot_text, version):
                    break
                meta = self._read_meta(conversation_id)
            except DuplicateKeyError:
                raise
            except PyMongoError:
                # 結果不明的寫入:例如 primary 已寫入、但在逾時前沒等到 majority 確認。Mongo 裡可能「已經有」這一輪,
                # 快取卻沒有 → 作廢快取,下次從 Mongo 重建,不猜哪一邊是對的。也不在這裡重試,避免寫兩次。
                self._drop_cache(conversation_id)
                raise
            if meta and meta[0] != user_id:
                raise DuplicateKeyError("conversation belongs to another user")
            if meta is None and version > 0:
                # 讀歷史之後對話被刪了:不能重試成「新建」,否則刪掉的對話會復活
                raise VersionConflict(conversation_id)
            conflicted = True
            if attempt == self._write_retries:
                VERSION_CONFLICTS.labels("exhausted").inc()
                raise VersionConflict(conversation_id)
            VERSION_CONFLICTS.labels("retried").inc()
            print(f"[mongo] version conflict on {conversation_id}: expected {version}, retrying", flush=True)
            version = meta[1] if meta else 0
            time.sleep(random.uniform(0, 0.02) * (attempt + 1))  # 錯開,避免同時撞在一起的請求又同時重試

        if conflicted:
            # 有人同時在寫:兩邊各自更新快取的先後,不保證和 Mongo 的順序一樣 → 作廢,從 Mongo 重建
            self._drop_cache(conversation_id)
        elif self._redis is not None:
            self._update_cache(conversation_id, user_text, bot_text)
        return version + 1

    def _try_append(self, conversation_id: str, user_id: str, user_text: str, bot_text: str, version: int) -> bool:
        """版本相符才寫入(比對與寫入是 Mongo 的單一原子操作)。True = 寫成功,False = 版本不符。"""
        now = datetime.now(timezone.utc)
        new = version == 0
        # version 0 = 新對話,或加入 version 欄位之前的舊資料(欄位不存在,用 None 比對得到)。
        # 只有這種情況才 upsert:其他版本找不到就是衝突,不能順手建出一份新的。
        flt = {
            "conversation_id": conversation_id,
            "user_id": user_id,
            "version": {"$in": [0, None]} if new else version,
        }
        try:
            res = self._col.update_one(
                flt,
                {
                    "$setOnInsert": {
                        "title": _make_title(user_text),
                        "created_at": now,
                        "summary": None,
                        "summarized_up_to": 0,
                    },
                    "$push": {
                        "messages": {
                            "$each": [
                                {"role": "user", "content": user_text, "ts": now},
                                {"role": "assistant", "content": bot_text, "ts": now},
                            ]
                        }
                    },
                    "$set": {"updated_at": now},
                    "$inc": {"version": 1},
                },
                upsert=new,
            )
        except DuplicateKeyError:
            # upsert 變成「插入」並撞上 conversation_id 唯一索引:同一個人搶先建好了(= 版本衝突),
            # 或這個 id 是別人的。由 append_turn 重讀後分辨。
            return False
        return res.matched_count == 1 or res.upserted_id is not None

    # ---- 對話列表 / 擁有者(Day 28:一個使用者多段對話)-------------------------
    def get_meta(self, conversation_id: str) -> Optional[tuple[str, int]]:
        """(擁有者, version);不存在回 None。Mongo 失敗會丟 PyMongoError。
        要在讀歷史「之前」呼叫:之後若有人寫入,版本就會對不上,append_turn 才偵測得到。"""
        if not self.enabled:
            meta = self._local_meta.get(conversation_id)
            return (meta["user_id"], meta["version"]) if meta else None
        return self._read_meta(conversation_id)

    def _read_meta(self, conversation_id: str) -> Optional[tuple[str, int]]:
        doc = self._col.find_one({"conversation_id": conversation_id}, {"_id": 0, "user_id": 1, "version": 1})
        return (doc.get("user_id"), doc.get("version") or 0) if doc else None

    def list_conversations(self, user_id: str, limit: int = 50) -> list[dict]:
        """某使用者的對話,最近更新的在前。標題缺(舊資料)就取第一則訊息。"""
        if not self.enabled:
            rows = [
                {"id": cid, "title": m["title"], "updated_at": m["updated_at"]}
                for cid, m in self._local_meta.items()
                if m["user_id"] == user_id
            ]
            rows.sort(key=lambda r: r["updated_at"], reverse=True)
            return [_public(r) for r in rows[:limit]]
        cur = (
            self._col.find(
                {"user_id": user_id},
                {"_id": 0, "conversation_id": 1, "title": 1, "updated_at": 1, "messages": {"$slice": 1}},
            )
            .sort("updated_at", DESCENDING)
            .limit(limit)
        )
        rows = []
        for d in cur:
            first = (d.get("messages") or [{}])[0].get("content", "")
            rows.append(
                {
                    "id": d["conversation_id"],
                    "title": d.get("title") or _make_title(first),
                    "updated_at": d.get("updated_at"),
                }
            )
        return [_public(r) for r in rows]

    def get_conversation(self, conversation_id: str, user_id: str) -> Optional[dict]:
        """完整訊息(不受 N 則上限限制,給畫面顯示用)。不存在或不是這個使用者的 → None。"""
        if not self.enabled:
            meta = self._local_meta.get(conversation_id)
            if not meta or meta["user_id"] != user_id:
                return None
            msgs = list(self._local.get(conversation_id, []))
            return {"id": conversation_id, "title": meta["title"], "messages": msgs}
        doc = self._col.find_one(
            {"conversation_id": conversation_id, "user_id": user_id},
            {"_id": 0, "title": 1, "messages": 1},
        )
        if not doc:
            return None
        msgs = [
            {"role": m["role"], "content": m["content"], "ts": _iso(m.get("ts"))}
            for m in doc.get("messages", [])
        ]
        title = doc.get("title") or _make_title(msgs[0]["content"] if msgs else "")
        return {"id": conversation_id, "title": title, "messages": msgs}

    def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        """刪除對話(Mongo 為準,再清快取)。不存在或不是這個使用者的 → False。"""
        if not self.enabled:
            meta = self._local_meta.get(conversation_id)
            if not meta or meta["user_id"] != user_id:
                return False
            self._local_meta.pop(conversation_id, None)
            self._local.pop(conversation_id, None)
            return True
        res = self._col.delete_one({"conversation_id": conversation_id, "user_id": user_id})
        if res.deleted_count == 0:
            return False
        if self._redis is not None:
            self._drop_cache(conversation_id)  # Redis 掛著時會記下來,恢復後再清:已刪的對話不能「復活」
        return True

    def _drop_cache(self, conversation_id: str) -> None:
        """作廢一段對話的快取。做不到(Redis 掛了 / breaker 跳閘)就記下來,恢復時再清;TTL 是最後兜底。"""
        if self._redis is None:
            return
        try:
            self._rx(self._redis.delete, KEY_PREFIX + conversation_id)
        except (RedisError, _Bypassed):
            self._mark_dirty(conversation_id)

    def _update_cache(self, conversation_id: str, user_text: str, bot_text: str) -> None:
        key = KEY_PREFIX + conversation_id
        new = [
            json.dumps({"role": "user", "content": user_text}, ensure_ascii=False),
            json.dumps({"role": "assistant", "content": bot_text}, ensure_ascii=False),
        ]

        def txn(pipe):
            # WATCH 著 key:EXISTS 之後到 EXEC 之前若有人動過它,交易會失敗並重試。
            # key 不在就不寫——只寫進 2 則會讓快取裡出現「殘缺的歷史」,下次讀取從 Mongo 重建才正確。
            if pipe.exists(key):
                pipe.multi()
                pipe.rpush(key, *new)
                pipe.ltrim(key, -self._max, -1)
                pipe.expire(key, self._ttl)

        try:
            self._rx(self._redis.transaction, txn, key)
        except _Bypassed:
            self._mark_dirty(conversation_id)  # Mongo 已寫、Redis 沒更新:恢復時要清掉這個 key
        except RedisError as e:
            print(f"[redis] write failed, invalidating key: {e}", flush=True)
            self._drop_cache(conversation_id)


def _make_title(text: str) -> str:
    text = " ".join((text or "").split())
    if not text:
        return "新對話"
    return text if len(text) <= TITLE_MAX_CHARS else text[:TITLE_MAX_CHARS] + "…"


def _iso(ts) -> Optional[str]:
    """PyMongo 預設讀回「不帶時區」的 UTC 時間;直接輸出會讓瀏覽器當成本地時間,相對時間(「2 小時前」)會錯。
    所以一律補上 UTC 再輸出(結尾是 +00:00)。"""
    if not ts:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.isoformat()


def _public(row: dict) -> dict:
    return {"id": row["id"], "title": row["title"], "updated_at": _iso(row.get("updated_at"))}

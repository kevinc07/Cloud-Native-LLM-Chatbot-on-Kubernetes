"""Redis circuit breaker:狀態機本身(用假時鐘,不會真的等),以及它接在 ChatHistoryStore 上的行為(fakeredis)。"""
import fakeredis
import pytest

from chat_store import KEY_PREFIX, ChatHistoryStore
from circuit_breaker import ALLOW, CLOSED, DENY, HALF_OPEN, OPEN, PROBE, CircuitBreaker
from conftest import FakeCol
from metrics import REDIS_BREAKER_DEGRADED, REDIS_BREAKER_TRIPS


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def make(clock=None, **kw):
    clock = clock or Clock()
    return CircuitBreaker(clock=clock, **kw), clock


# ---- 狀態機 -----------------------------------------------------------------
def test_starts_closed_and_allows():
    br, _ = make()
    assert br.state == CLOSED and br.allow() == ALLOW


def test_trips_after_consecutive_failures():
    br, _ = make(consecutive_failures=5)
    for _ in range(4):
        br.record_failure()
    assert br.state == CLOSED  # 第 4 次還沒到
    br.record_failure()
    assert br.state == OPEN and br.allow() == DENY


def test_a_success_resets_the_consecutive_count():
    br, _ = make(consecutive_failures=3, min_calls=1000)  # 關掉失敗率條件,只測連續失敗
    br.record_failure(); br.record_failure()
    br.record_success()
    br.record_failure(); br.record_failure()
    assert br.state == CLOSED


def test_trips_on_failure_rate_within_window():
    # 失敗夾著成功出現:永遠不會連續 5 次失敗,但窗口內失敗率 > 50%
    br, clock = make(consecutive_failures=5, min_calls=10, failure_rate=0.5, window_seconds=10)
    for ok in [True, False, False, False, True, False, False, False, True]:  # 9 次呼叫(6 失敗),樣本還不足
        (br.record_success if ok else br.record_failure)()
        clock.advance(0.1)
    assert br.state == CLOSED  # 還沒到 min_calls=10
    br.record_failure()  # 第 10 次呼叫:失敗 7 / 10 = 70% > 50%(連續失敗只有 1,不是連續條件觸發的)
    assert br.state == OPEN


def test_failure_rate_needs_min_calls():
    br, _ = make(consecutive_failures=100, min_calls=10)
    for _ in range(9):
        br.record_failure()  # 100% 失敗,但只有 9 次呼叫
    assert br.state == CLOSED


def test_old_calls_fall_out_of_the_window():
    br, clock = make(consecutive_failures=100, min_calls=4, failure_rate=0.5, window_seconds=10)
    for _ in range(3):
        br.record_failure()
    clock.advance(11)  # 前面 3 次失敗已滑出 10 秒窗口
    br.record_success()
    br.record_success()
    br.record_success()
    br.record_success()
    assert br.state == CLOSED


def test_open_blocks_until_open_seconds_then_one_probe():
    br, clock = make(consecutive_failures=1, open_seconds=30)
    br.record_failure()
    clock.advance(29)
    assert br.allow() == DENY
    clock.advance(1)
    assert br.allow() == PROBE and br.state == HALF_OPEN
    assert br.allow() == DENY  # 試探還在路上,其他請求照樣被擋


def test_half_open_success_closes():
    br, clock = make(consecutive_failures=1, open_seconds=30)
    br.record_failure(); clock.advance(30)
    assert br.allow() == PROBE
    br.record_success()
    assert br.state == CLOSED and br.allow() == ALLOW


def test_half_open_failure_reopens_and_restarts_the_timer():
    br, clock = make(consecutive_failures=1, open_seconds=30)
    br.record_failure(); clock.advance(30)
    assert br.allow() == PROBE
    br.record_failure()
    assert br.state == OPEN
    clock.advance(29)
    assert br.allow() == DENY  # 重新計時,不是接著上一輪
    clock.advance(1)
    assert br.allow() == PROBE


def test_lost_probe_does_not_wedge_the_breaker():
    br, clock = make(consecutive_failures=1, open_seconds=30)
    br.record_failure(); clock.advance(30)
    assert br.allow() == PROBE  # 試探請求之後沒有回報結果
    clock.advance(30)
    assert br.allow() == PROBE  # 過了 open_seconds 就放下一個


def test_callbacks_fire():
    events = []
    br, clock = make(
        consecutive_failures=1, open_seconds=30,
        on_trip=lambda: events.append("trip"), on_close=lambda: events.append("close"),
        on_state_change=lambda o, n: events.append(f"{o}>{n}"),
    )
    br.record_failure(); clock.advance(30); br.allow(); br.record_success()
    assert events == ["closed>open", "trip", "open>half_open", "half_open>closed", "close"]


# ---- 接在 ChatHistoryStore 上 ---------------------------------------------------
@pytest.fixture
def rig():
    server = fakeredis.FakeServer()
    r = fakeredis.FakeRedis(server=server, decode_responses=True)
    clock = Clock()
    br = CircuitBreaker(consecutive_failures=3, open_seconds=30, clock=clock, on_trip=REDIS_BREAKER_TRIPS.inc)
    store = ChatHistoryStore(col=FakeCol(), redis_client=r, ttl_seconds=60, max_messages=20, breaker=br)
    return store, server, r, br, clock


def seed(store, cid="c"):
    store.append_turn(cid, "u", "q1", "a1")
    store.get_history(cid)  # 回填快取


def test_store_trips_and_then_stops_calling_redis(rig):
    store, server, r, br, clock = rig
    seed(store)
    server.connected = False
    trips0 = REDIS_BREAKER_TRIPS._value.get()
    for _ in range(3):
        assert len(store.get_history("c")) == 2  # Redis 壞了,仍然從 Mongo 讀得到
    assert br.state == OPEN and REDIS_BREAKER_TRIPS._value.get() == trips0 + 1

    calls = []
    real = r.lrange
    r.lrange = lambda *a, **k: calls.append(1) or real(*a, **k)
    d0 = REDIS_BREAKER_DEGRADED._value.get()
    assert len(store.get_history("c")) == 2
    assert calls == []  # open 時完全沒有碰 Redis(也就沒有逾時可等)
    assert REDIS_BREAKER_DEGRADED._value.get() == d0 + 1


def test_store_half_open_success_recovers_and_uses_redis_again(rig):
    store, server, r, br, clock = rig
    seed(store)
    server.connected = False
    for _ in range(3):
        store.get_history("c")
    assert br.state == OPEN
    server.connected = True
    clock.advance(30)
    store.get_history("c")  # 試探請求
    assert br.state == CLOSED
    store.get_history("c")
    assert r.exists(KEY_PREFIX + "c") == 1  # 快取又在運作


def test_store_half_open_failure_trips_again(rig):
    store, server, r, br, clock = rig
    seed(store)
    server.connected = False
    for _ in range(3):
        store.get_history("c")
    clock.advance(30)  # Redis 仍然是壞的
    trips0 = REDIS_BREAKER_TRIPS._value.get()
    assert len(store.get_history("c")) == 2  # 試探失敗,這個請求仍然正常回答(降級)
    assert br.state == OPEN
    assert REDIS_BREAKER_TRIPS._value.get() == trips0 + 1


def test_writes_during_open_do_not_leave_stale_cache_after_recovery(rig):
    """跳閘期間寫了 Mongo、沒更新 Redis;Redis 恢復(資料還在)時,不能讀到少了這幾則的舊快取。"""
    store, server, r, br, clock = rig
    seed(store)  # 快取裡有 q1/a1
    server.connected = False
    for _ in range(3):
        store.get_history("c")
    assert br.state == OPEN
    store.append_turn("c", "u", "q2", "a2")  # Mongo 寫入成功,Redis 被跳過
    server.connected = True  # 網路恢復;fakeredis 的資料還在 = 舊快取還在
    assert r.llen(KEY_PREFIX + "c") == 2
    clock.advance(30)
    hist = store.get_history("c")
    assert [m["content"] for m in hist] == ["q1", "a1", "q2", "a2"]


def test_delete_during_open_does_not_resurrect_after_recovery(rig):
    store, server, r, br, clock = rig
    seed(store)
    server.connected = False
    for _ in range(3):
        store.get_history("c")
    assert store.delete_conversation("c", "u") is True
    server.connected = True
    clock.advance(30)
    assert store.get_history("c") == []  # 不會從舊快取復活


def test_without_breaker_behaviour_is_unchanged():
    r = fakeredis.FakeRedis(decode_responses=True)
    store = ChatHistoryStore(col=FakeCol(), redis_client=r, max_messages=20)
    store.append_turn("c", "u", "q", "a")
    assert len(store.get_history("c")) == 2

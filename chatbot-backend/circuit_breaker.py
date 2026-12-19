"""Circuit breaker:依賴(Redis)壞掉時,直接跳過它,不要每個請求都去等逾時。

三個狀態:
    closed     正常。每次呼叫的結果都記下來;失敗夠多就跳閘(→ open)。
    open       跳閘中。allow() 一律回 False,呼叫端直接走降級路徑(讀 Mongo),完全不碰 Redis、不等逾時。
    half_open  open 滿 open_seconds 後,放「一個」試探請求去探路;其他請求仍被擋。
               試探成功 → closed;失敗 → 重新 open(重新計時)。

跳閘條件(兩個擇一,都在 closed 狀態判斷):
    1. 連續失敗 consecutive_failures 次(預設 5)
    2. 最近 window_seconds 秒(預設 10)內,失敗率 > failure_rate(預設 0.5),且呼叫數 >= min_calls(預設 10)

為什麼需要 min_calls:只有 1 次呼叫、1 次失敗時失敗率是 100%,不該因此跳閘。樣本太少時只靠「連續失敗」條件。

執行緒安全:FastAPI 的同步 endpoint 跑在 thread pool,多個執行緒會同時呼叫,所以所有狀態改動都在 lock 裡。
callback(on_close)在 lock 外呼叫,避免 callback 裡再碰 breaker 造成死鎖。
"""
import threading
import time
from collections import deque
from typing import Callable, Optional

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"

# allow() 的回傳:
ALLOW = "allow"  # 正常放行
PROBE = "probe"  # 你是半開狀態下的那個試探請求
DENY = "deny"  # 跳閘中,走降級路徑

STATE_VALUE = {CLOSED: 0, OPEN: 1, HALF_OPEN: 2}  # 給 Prometheus gauge 用


class CircuitBreaker:
    def __init__(
        self,
        consecutive_failures: int = 5,
        window_seconds: float = 10.0,
        failure_rate: float = 0.5,
        min_calls: int = 10,
        open_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        on_state_change: Optional[Callable[[str, str], None]] = None,
        on_trip: Optional[Callable[[], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
    ):
        self.consecutive_failures = consecutive_failures
        self.window_seconds = window_seconds
        self.failure_rate = failure_rate
        self.min_calls = min_calls
        self.open_seconds = open_seconds
        self._clock = clock
        self._on_state_change = on_state_change
        self._on_trip = on_trip
        self._on_close = on_close

        self._lock = threading.Lock()
        self._state = CLOSED
        self._consecutive = 0
        self._window: deque = deque()  # (時間, 是否成功)
        self._opened_at = 0.0
        self._probe_started: Optional[float] = None

    @property
    def state(self) -> str:
        return self._state

    # ---- 呼叫前 -------------------------------------------------------------
    def allow(self) -> str:
        with self._lock:
            now = self._clock()
            if self._state == CLOSED:
                return ALLOW
            if self._state == OPEN:
                if now - self._opened_at < self.open_seconds:
                    return DENY
                self._set(HALF_OPEN)
                self._probe_started = now
                return PROBE
            # HALF_OPEN:已經有一個試探在路上,其他請求繼續被擋。
            # 試探若遲遲沒回報(例如呼叫端丟了非預期例外),過了 open_seconds 就放下一個,不讓 breaker 卡死。
            if self._probe_started is not None and now - self._probe_started < self.open_seconds:
                return DENY
            self._probe_started = now
            return PROBE

    # ---- 呼叫後 -------------------------------------------------------------
    def record_success(self) -> None:
        closed_now = False
        with self._lock:
            now = self._clock()
            if self._state == HALF_OPEN:
                self._reset()
                self._set(CLOSED)
                closed_now = True
            elif self._state == CLOSED:
                self._consecutive = 0
                self._add(now, True)
        if closed_now and self._on_close:
            self._on_close()

    def record_failure(self) -> None:
        tripped = False
        with self._lock:
            now = self._clock()
            if self._state == HALF_OPEN:
                self._trip(now)
                tripped = True
            elif self._state == CLOSED:
                self._consecutive += 1
                self._add(now, False)
                if self._should_trip():
                    self._trip(now)
                    tripped = True
        if tripped and self._on_trip:
            self._on_trip()

    # ---- 內部(都在 lock 裡呼叫)-------------------------------------------------
    def _add(self, now: float, ok: bool) -> None:
        self._window.append((now, ok))
        cutoff = now - self.window_seconds
        while self._window and self._window[0][0] < cutoff:
            self._window.popleft()

    def _should_trip(self) -> bool:
        if self._consecutive >= self.consecutive_failures:
            return True
        total = len(self._window)
        if total >= self.min_calls:
            failures = sum(1 for _, ok in self._window if not ok)
            return failures / total > self.failure_rate
        return False

    def _trip(self, now: float) -> None:
        self._opened_at = now
        self._probe_started = None
        self._consecutive = 0
        self._window.clear()
        self._set(OPEN)

    def _reset(self) -> None:
        self._consecutive = 0
        self._window.clear()
        self._probe_started = None

    def _set(self, new: str) -> None:
        old, self._state = self._state, new
        if old != new and self._on_state_change:
            self._on_state_change(old, new)

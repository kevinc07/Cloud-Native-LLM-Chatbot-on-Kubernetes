"""樂觀鎖:同一段對話同時寫入時,兩邊的訊息都要在、version 正確遞增、衝突會重試、重試用完回 409。

store 層的測試跑兩種 collection:假的(一律跑)和真的 MongoDB(設了 MONGO_TEST_URI 才跑,
例如 MONGO_TEST_URI=mongodb://localhost:27018)。真的那組用來確認 filter / upsert 的行為不是假 collection 自己編的。
"""
import os
import threading
import uuid

import fakeredis
import pytest

import main
from chat_store import KEY_PREFIX, ChatHistoryStore, DuplicateKeyError, VersionConflict
from conftest import FakeCol, StubLLM
from metrics import VERSION_CONFLICTS


def conflicts(outcome):
    return VERSION_CONFLICTS.labels(outcome)._value.get()


@pytest.fixture(params=["fake", "real"])
def store(request):
    redis = fakeredis.FakeRedis(decode_responses=True)
    if request.param == "fake":
        yield ChatHistoryStore(col=FakeCol(), redis_client=redis)
        return
    uri = os.getenv("MONGO_TEST_URI")
    if not uri:
        pytest.skip("MONGO_TEST_URI not set")
    from pymongo import MongoClient

    client = MongoClient(uri, serverSelectionTimeoutMS=3000)
    name = "test_" + uuid.uuid4().hex
    try:
        yield ChatHistoryStore(col=client[name]["conversations"], redis_client=redis)
    finally:
        client.drop_database(name)


def contents(store, cid="c"):
    return [m["content"] for m in store.get_conversation(cid, "u")["messages"]]


def test_version_starts_at_one_and_increments(store):
    assert store.append_turn("c", "u", "q1", "a1", expected_version=0) == 1
    assert store.append_turn("c", "u", "q2", "a2", expected_version=1) == 2
    assert store.get_meta("c") == ("u", 2)


def test_stale_version_is_retried_and_nothing_is_lost(store):
    store.append_turn("c", "u", "q1", "a1", expected_version=0)
    store.append_turn("c", "u", "q2", "a2", expected_version=1)
    before = conflicts("retried")
    assert store.append_turn("c", "u", "q3", "a3", expected_version=1) == 3  # 讀到版本 1 之後,q2 先寫了
    assert conflicts("retried") == before + 1
    assert contents(store) == ["q1", "a1", "q2", "a2", "q3", "a3"]


def test_two_concurrent_writers_both_survive(store):
    store.append_turn("c", "u", "q0", "a0", expected_version=0)
    before = conflicts("retried")
    barrier, versions = threading.Barrier(2), []

    def write(name):
        barrier.wait()
        versions.append(store.append_turn("c", "u", f"q-{name}", f"a-{name}", expected_version=1))

    threads = [threading.Thread(target=write, args=(n,)) for n in ("x", "y")]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert sorted(versions) == [2, 3] and store.get_meta("c") == ("u", 3)
    assert conflicts("retried") == before + 1  # 兩邊都帶版本 1,剛好一個輸、重試一次
    got = contents(store)
    assert len(got) == 6
    # 兩輪都在,而且每一輪的問與答相鄰,沒有互相穿插
    assert {tuple(got[2:4]), tuple(got[4:6])} == {("q-x", "a-x"), ("q-y", "a-y")}


def test_two_concurrent_creators_of_the_same_new_conversation(store):
    barrier, versions = threading.Barrier(2), []

    def write(name):
        barrier.wait()
        versions.append(store.append_turn("c", "u", f"q-{name}", f"a-{name}", expected_version=0))

    store.ensure_index()
    threads = [threading.Thread(target=write, args=(n,)) for n in ("x", "y")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(versions) == [1, 2] and len(contents(store)) == 4


def test_gives_up_after_three_retries(store, monkeypatch):
    store.append_turn("c", "u", "q1", "a1")
    attempts = []
    monkeypatch.setattr(store, "_try_append", lambda *a: attempts.append(a[-1]) or False)
    before = conflicts("exhausted")
    with pytest.raises(VersionConflict):
        store.append_turn("c", "u", "q2", "a2")
    assert len(attempts) == 4  # 第一次 + 重試 3 次
    assert conflicts("exhausted") == before + 1


def test_documents_written_before_the_version_field_existed(store):
    store.ensure_index()
    legacy = {"conversation_id": "c", "user_id": "u", "messages": []}  # 沒有 version 欄位
    if isinstance(store._col, FakeCol):
        store._col.docs["c"] = legacy
    else:
        store._col.insert_one(legacy)
    assert store.get_meta("c") == ("u", 0)
    assert store.append_turn("c", "u", "q1", "a1", expected_version=0) == 1
    assert contents(store) == ["q1", "a1"]


def test_someone_elses_conversation_is_not_a_conflict(store):
    store.append_turn("c", "u", "q1", "a1")
    with pytest.raises(DuplicateKeyError):
        store.append_turn("c", "intruder", "q2", "a2", expected_version=0)
    with pytest.raises(DuplicateKeyError):
        store.append_turn("c", "intruder", "q2", "a2", expected_version=1)
    assert contents(store) == ["q1", "a1"]


def test_conversation_deleted_meanwhile_is_not_resurrected(store):
    store.append_turn("c", "u", "q1", "a1")
    assert store.delete_conversation("c", "u")
    with pytest.raises(VersionConflict):
        store.append_turn("c", "u", "q2", "a2", expected_version=1)
    assert store.get_meta("c") is None


def test_conflict_invalidates_the_cache(store):
    store.append_turn("c", "u", "q1", "a1")
    store.get_history("c")  # 快取熱的
    store.append_turn("c", "u", "q2", "a2", expected_version=0)  # 過期版本 → 衝突
    assert not store._redis.exists(KEY_PREFIX + "c")
    assert [m["content"] for m in store.get_history("c")] == ["q1", "a1", "q2", "a2"]


# ---- API 層 --------------------------------------------------------------------
@pytest.fixture
def api_store(monkeypatch):
    s = ChatHistoryStore(col=FakeCol(), redis_client=fakeredis.FakeRedis(decode_responses=True))
    monkeypatch.setattr(main, "store", s)
    return s


def chat(client, text, cid="c"):
    return client.post("/chat", json={"message": text, "conversation_id": cid}, headers={"X-User-Id": "u"})


def test_api_write_during_llm_call_is_detected_and_retried_without_a_second_llm_call(client, api_store, monkeypatch):
    assert chat(client, "q1").status_code == 200

    class SlowLLM(StubLLM):
        def invoke(self, messages):
            if not self.calls:  # LLM 還在想的時候,另一個分頁先寫了一輪
                api_store.append_turn("c", "u", "other-tab", "other-answer")
            return super().invoke(messages)

    llm = SlowLLM()
    monkeypatch.setattr(main, "llm", llm)
    before = conflicts("retried")
    assert chat(client, "q2").status_code == 200
    assert conflicts("retried") == before + 1
    assert len(llm.calls) == 1  # 只重做寫入,不重新花一次 LLM 費用
    assert contents(api_store)[2:] == ["other-tab", "other-answer", "q2", "stub reply"]


def test_api_returns_409_when_retries_run_out(client, api_store, monkeypatch):
    assert chat(client, "q1").status_code == 200
    monkeypatch.setattr(api_store, "_try_append", lambda *a: False)
    assert chat(client, "q2").status_code == 409
    assert contents(api_store) == ["q1", "[mock reply] got: q1 (history=0)"]

"""連線字串:單節點維持原樣;replica set 模式帶 majority write concern、primary 讀取、全部節點。"""
import fakeredis
import pytest
from pymongo.errors import WTimeoutError

import chat_store
from chat_store import KEY_PREFIX, ChatHistoryStore, build_mongo_uri
from conftest import FakeCol

RS_ENV = ("MONGO_REPLICA_SET", "MONGO_WRITE_CONCERN", "MONGO_WRITE_TIMEOUT_MS", "MONGO_READ_PREFERENCE")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in RS_ENV:
        monkeypatch.delenv(k, raising=False)


def test_single_node_uri_is_unchanged():
    uri = build_mongo_uri("mongo", "27017", "root", "pw")
    assert uri == "mongodb://root:pw@mongo:27017/?authSource=admin"
    assert "replicaSet" not in uri and "w=" not in uri


def test_credentials_are_url_encoded():
    assert "root:p%40ss%3A%2Fw@" in build_mongo_uri("mongo", "27017", "root", "p@ss:/w")


def test_replica_set_lists_all_members_and_sets_majority(monkeypatch):
    monkeypatch.setenv("MONGO_REPLICA_SET", "rs0")
    uri = build_mongo_uri("mongo-0.mongo:27017,mongo-1.mongo:27017,mongo-2.mongo:27017", "27017", "u", "p")
    for i in range(3):
        assert f"mongo-{i}.mongo:27017" in uri
    assert "replicaSet=rs0" in uri
    assert "w=majority" in uri and "wTimeoutMS=5000" in uri
    assert "readPreference=primary" in uri
    assert "retryWrites=true" in uri and "retryReads=true" in uri


def test_hosts_without_port_get_the_default_port(monkeypatch):
    monkeypatch.setenv("MONGO_REPLICA_SET", "rs0")
    assert "@a:27017,b:27017/" in build_mongo_uri("a,b", "27017", "u", "p")


def test_replica_set_settings_are_overridable(monkeypatch):
    monkeypatch.setenv("MONGO_REPLICA_SET", "rs0")
    monkeypatch.setenv("MONGO_WRITE_CONCERN", "1")
    monkeypatch.setenv("MONGO_WRITE_TIMEOUT_MS", "100")
    monkeypatch.setenv("MONGO_READ_PREFERENCE", "primaryPreferred")
    uri = build_mongo_uri("a", "27017", "u", "p")
    assert "w=1" in uri and "wTimeoutMS=100" in uri and "readPreference=primaryPreferred" in uri


def test_from_env_passes_the_uri_and_selection_timeout_to_the_driver(monkeypatch):
    seen = {}

    class FakeClient(dict):
        def __init__(self, uri, **kw):
            seen["uri"], seen["kw"] = uri, kw
            super().__init__(chatbot={"conversations": object()})

    monkeypatch.setattr(chat_store, "MongoClient", FakeClient)
    monkeypatch.setenv("MONGO_HOST", "h0,h1,h2")
    monkeypatch.setenv("MONGO_USERNAME", "u")
    monkeypatch.setenv("MONGO_PASSWORD", "p")
    monkeypatch.setenv("MONGO_REPLICA_SET", "rs0")
    monkeypatch.setenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "10000")
    monkeypatch.delenv("REDIS_HOST", raising=False)
    store = chat_store.ChatHistoryStore.from_env()
    assert store.enabled
    assert "h0:27017,h1:27017,h2:27017" in seen["uri"] and "replicaSet=rs0" in seen["uri"]
    assert seen["kw"]["serverSelectionTimeoutMS"] == 10000


def test_ambiguous_write_drops_the_cache_so_it_is_rebuilt_from_mongo():
    """majority 逾時:primary 已經寫入、但回報失敗。快取若留著就會少一輪。"""
    r = fakeredis.FakeRedis(decode_responses=True)
    col = FakeCol()
    store = ChatHistoryStore(col=col, redis_client=r, max_messages=20)
    store.append_turn("c", "u", "q1", "a1")
    store.get_history("c")
    assert r.exists(KEY_PREFIX + "c")
    real = col.update_one

    def applied_but_timed_out(*a, **k):
        real(*a, **k)
        raise WTimeoutError("waiting for replication timed out")

    col.update_one = applied_but_timed_out
    with pytest.raises(WTimeoutError):
        store.append_turn("c", "u", "q2", "a2")
    assert not r.exists(KEY_PREFIX + "c")
    assert [m["content"] for m in store.get_history("c")] == ["q1", "a1", "q2", "a2"]

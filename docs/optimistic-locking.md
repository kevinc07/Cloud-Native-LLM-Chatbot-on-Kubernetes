# Optimistic Locking for Conversations

**Problem:** two requests can write to the same conversation at once (two browser tabs, a double click, a client retry). Without a check, neither notices that the history it read is already out of date.

## How it works

Each conversation document has a `version` number.

1. `/chat` reads the version **before** it reads the history.
2. The write only matches if the version is unchanged, and adds 1 to it. MongoDB does the comparison and the update as one atomic step.
3. If nothing matches, someone else wrote first. The service re-reads the version and retries, up to **3 times**.
4. If it still fails, the API returns **409** and nothing is stored.

A conflict also deletes the Redis copy, so the next read is rebuilt from MongoDB. Conversations created before this change have no `version`; they are treated as version 0. If the conversation was deleted in the meantime, the write returns 409 instead of bringing it back.

**The retry repeats the write, not the Gemini call.** Both message pairs are kept, but the second answer was generated without seeing the first. Calling Gemini again would cost a second request and several more seconds for a rare case.

## Why optimistic and not pessimistic

| | Optimistic (chosen) | Pessimistic |
|---|---|---|
| Idea | Write, and detect a conflict | Lock first, then work |
| Normal case | No extra round trip: the version comes with the ownership check | Every request takes and releases a lock |
| Slow work | Nothing is held during the LLM call | The lock is held for the whole LLM call, often several seconds |
| Pod crash | Nothing to clean up | The lock must expire, and the timeout is hard to choose |
| Best when | Conflicts are rare | Conflicts are common |

One person rarely sends two messages to the same conversation at the same moment, so conflicts are rare here.

## Results

Measured 2026-12-19 on a local single-node k3s cluster (1 backend pod, 3-member replica set, `FAKE_LLM` with no delay). Every writer sent 50 messages to the **same** conversation as fast as it could. This is a worst case, not normal use.

| Writers | Requests | Stored (200) | Rejected (409) | Retries | Lost | Duplicated |
|---|---|---|---|---|---|---|
| 2 | 100 | 95 | 5 | 22 | **0** | **0** |
| 5 | 250 | 215 | 35 | 129 | **0** | **0** |
| 10 | 500 | 331 | 169 | 606 | **0** | **0** |

"Lost" means a message that got a 200 but was missing afterwards. The final `version` equalled the number of stored turns in all three runs, and each question stayed next to its answer.

The table also shows the limit: under constant contention many requests get 409. A workload like that would need a queue per conversation.

## Tests

`chatbot-backend/tests/test_optimistic_lock.py` covers two concurrent writers, two concurrent creators, the retry, giving up after 3 retries, 409 from the API, old documents and deleted conversations. The store tests also run against a real MongoDB when `MONGO_TEST_URI` is set:

```bash
docker run -d --rm --name mongo-test -p 127.0.0.1:27018:27017 mongo:7
```

```bash
cd chatbot-backend && MONGO_TEST_URI=mongodb://127.0.0.1:27018 python -m pytest tests/test_optimistic_lock.py
```

CI does not start a MongoDB, so there it runs only the fake-collection version.

Metric: `conversation_version_conflicts_total{outcome="retried"|"exhausted"}`.

## Known limitations

- The frontend has no special message for 409.
- Between a write to MongoDB and the cache update there is a window of milliseconds in which another request can read the older history from Redis. Its write is still checked against MongoDB.

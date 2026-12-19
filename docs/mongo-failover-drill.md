# MongoDB Failover Drill

**Question:** if the MongoDB primary dies, how long are writes blocked, and is any acknowledged message lost?

**Answer:** no acknowledged message was lost in any run. Deleting the primary pod caused no failed requests on AKS or locally; killing the process (local cluster only) blocked writes for **10.2–10.6 s**, after which the waiting request succeeded.

## Setup

- 3-member replica set `rs0`: a StatefulSet plus a headless Service, so each member has a stable DNS name (`mongo-0.mongo…`). Each has its own volume.
- **Writes use `w: majority`.** A write is confirmed only once 2 of 3 members have it. A new primary must be elected by a majority, so it always has every confirmed write. With `w: 1`, a primary could confirm a write and die before copying it. The cost is waiting for one replication round.
- **Reads use the primary.** Replication is asynchronous, and the next turn of a chat reads what was just written. A secondary could return a history missing the latest turn.
- **Single-node mode** for local use: `--set mongo.replicaSet.enabled=false`.

## Environment

Measured 2026-12-19 on a **local single-node k3s cluster** (Docker Desktop, arm64), 1 backend pod, `FAKE_LLM`. One sequential client wrote numbered messages with 0.05 s between them. Three runs per scenario. The pod-delete case was repeated on **AKS** (one arm64 node, client inside the backend pod). The `SIGKILL` case was not measured on AKS (未量測), because it needs privileged access to the node.

## Results

| Scenario | Run | New primary after | Longest gap between writes | Acknowledged | Failed | Lost |
|---|---|---|---|---|---|---|
| AKS, `kubectl delete pod` | 1 | 0.59 s | 1.07 s | 669 | 0 | **0** |
| | 2 | 0.59 s | 1.02 s | 676 | 0 | **0** |
| | 3 | 0.65 s | 1.03 s | 676 | 0 | **0** |
| k3s, `kubectl delete pod` | 1 | 0.06 s | 1.02 s | 496 | 0 | **0** |
| | 2 | 0.06 s | 0.10 s | 509 | 0 | **0** |
| | 3 | 0.06 s | 1.03 s | 495 | 0 | **0** |
| k3s, `SIGKILL`, driver waits 10 s | 1 | 10.06 s | 10.17 s | 215 | 1 × 503 | **0** |
| | 2 | 10.83 s | 10.90 s | 201 | 1 × 503 | **0** |
| | 3 | 10.73 s | 10.79 s | 209 | 1 × 503 | **0** |
| k3s, `SIGKILL`, driver waits 15 s | 1 | 10.08 s | 10.15 s | 216 | 0 | **0** |
| | 2 | 10.08 s | 10.20 s | 218 | 0 | **0** |
| | 3 | 10.52 s | 10.60 s | 201 | 0 | **0** |

"Lost" compares every message that got a 200 with the conversation read back afterwards. There were no duplicates and the order was correct.

**Why the two cases differ.** On a pod delete, `mongod` gets SIGTERM and hands over before it exits. After SIGKILL nobody is told: the other members wait for the election timeout (10 s by default) before they vote.

**What the drill changed.** The driver first waited 10 s for a primary, slightly less than a crash election takes, so each crash cost one 503. `serverSelectionTimeoutMs` is now 15 s. `electionTimeoutMillis` was left at its default: lowering it speeds up recovery but risks needless elections when a node is briefly slow.

In five of the six delete runs a ~1 s gap came about 15 s after the delete, not at the election. That is probably when the old pod finally exited and replication re-routed; this was not investigated.

**Converting existing data.** Upgrading a single-node install that held 50 messages to the replica set took 50 s, and all 50 were intact. The backend cannot reach a primary for part of that time, so treat it as planned downtime. On AKS, the live database (390 conversations) was backed up and converted the same way: all three members ended with the same content hash as before. That conversion was not timed cleanly (未量測), because pods were waiting for CPU. Three members fit on the node only after the MongoDB CPU request was lowered from 50m to 25m (measured use: 4–9m).

## Reproduce

Use a test cluster with `fakeLlm.enabled=true`. Check that the set is healthy:

```bash
scripts/mongo_rs_check.sh
```

```bash
kubectl port-forward deploy/chatbot-backend 8000:8000
```

Write numbered messages while you do the next step in another terminal:

```bash
python3 scripts/drill_client.py write --out run.jsonl --seconds 40 --interval 0.05
```

Delete the current primary (replace `mongo-0` with the PRIMARY shown by the check):

```bash
date +%s; kubectl delete pod mongo-0
```

Find when the new primary took over, then check for lost messages and health:

```bash
for i in 0 1 2; do kubectl logs mongo-$i -c mongo --since=2m | grep "Transition to primary complete"; done
```

```bash
python3 scripts/drill_client.py verify --out run.jsonl
```

```bash
scripts/mongo_rs_check.sh
```

For a real crash, the `mongod` process needs a SIGKILL **from the node**. `kubectl exec … kill` does not work, because a container's PID 1 ignores it; our first attempt had no effect and was discarded. Always check that the pod's restart count went up. On k3s in Docker:

```bash
CID=$(kubectl get pod mongo-0 -o jsonpath='{.status.containerStatuses[0].containerID}' | sed 's#.*//##')
docker exec <k3s-container> sh -c "kill -9 \$(crictl inspect --output go-template --template '{{.info.pid}}' $CID)"
```

## Known limitations

- **All 3 members run on one node on AKS today.** This survives a pod or process failure, not the loss of the node. The anti-affinity rule spreads them only if more nodes exist.
- Losing 2 of 3 members stops writes (no majority). This case was not measured (未量測).
- A write that times out waiting for the majority returns 503 but may still have been stored, so a user who retries can create a duplicate turn.
- The members' shared key file is derived from the root password, to avoid one more hand-made Secret. A production setup should use a separate random key.

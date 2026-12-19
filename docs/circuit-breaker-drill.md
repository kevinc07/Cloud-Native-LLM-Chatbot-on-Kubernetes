# Redis Circuit Breaker Drill

**Question:** when Redis is down, does the service stay fast, and does it recover by itself?

**Answer:** yes. Median `/chat` latency during the outage on AKS stayed at **12.9 ms** with the breaker, against **1,517 ms** without it. No request failed in any run.

## Environment

Measured 2026-12-19 on **AKS** (one arm64 node) and on a **local single-node k3s cluster** (Docker Desktop, arm64). Both ran this chart with 1 backend pod, 3-node MongoDB, 1 Redis, and `FAKE_LLM` so Gemini latency does not hide the effect. One sequential client, 0.1 s between requests, one run per row. On AKS the client ran inside the backend pod. The scaled-to-0 case was not measured on AKS (未量測).

Two kinds of failure:

- **Blackhole:** packets to Redis get no answer (a dead node or network partition). The client waits for its full timeout.
- **Redis scaled to 0:** the Service exists but has no pod behind it.

## Results

| Cluster | Scenario | Breaker | p50 before | p50 during outage | p95 during outage | Non-200 |
|---|---|---|---|---|---|---|
| AKS | Blackhole | off | 12.4 ms | **1,517.4 ms** | 1,522.2 ms | 0 |
| AKS | Blackhole | on | 12.7 ms | **12.9 ms** | 19.0 ms | 0 |
| k3s | Blackhole | off | 24.9 ms | **1,548.1 ms** | 1,571.0 ms | 0 |
| k3s | Blackhole | on | 23.4 ms | **23.5 ms** | 33.0 ms | 0 |
| k3s | Scaled to 0 | off | 23.7 ms | **1,040.6 ms** | 1,563.2 ms | 0 |
| k3s | Scaled to 0 | on | 24.0 ms | **23.7 ms** | 30.9 ms | 0 |

"During outage" starts once the Redis pod is gone. Every acknowledged message was read back afterwards: 0 lost, 0 duplicated in all six runs.

Breaker timeline, k3s blackhole run (from the backend log):

| Time (UTC) | Event |
|---|---|
| 11:10:10.9 | Redis gone |
| 11:10:13.1 | closed → open |
| 11:10:43.1 | open → half-open, one probe. It fails after 0.5 s → open again |
| 11:10:44.8 | Redis is Ready again |
| 11:11:13.7 | open → half-open → **closed**; 1 possibly stale cache key invalidated |

Only two requests were slow before it tripped (1.5 s and 1.0 s), plus the one that carried the failed probe (0.5 s).

Recovery is not instant: the breaker closed about **25 s (AKS) to 29 s (k3s) after Redis was Ready**, because it only probes every 30 s. The service is healthy during that time, just uncached.

## How it works

| State | Behaviour |
|---|---|
| closed | Normal. Failures are counted. |
| open | Redis is skipped with no call and no wait. Reads go to MongoDB. |
| half-open | After 30 s, one request sends a `PING`. Success closes the breaker, failure reopens it. |

| Parameter (`redis.breaker.*`) | Default | Why |
|---|---|---|
| `consecutiveFailures` | 5 | One `/chat` makes up to 3 Redis calls at up to 0.5 s each, so this trips within about 2 slow requests but ignores a single blip |
| `failureRate` / `windowSeconds` | 0.5 / 10 | Catches a Redis that fails intermittently and never reaches 5 in a row |
| `minCalls` | 10 | Below this the failure rate is noise (1 of 2 is 50%) |
| `openSeconds` | 30 | Long enough for a pod restart; short enough that the cache is not lost for long |

**Stale cache after recovery.** While the breaker is open, writes reach MongoDB but not Redis. If Redis comes back with its old data, it would serve a history with missing turns. The service remembers which conversations it could not update and deletes those keys before it uses Redis again.

Metrics: `redis_breaker_state` (0 closed, 1 open, 2 half-open), `redis_breaker_trips_total`, `redis_breaker_degraded_requests_total`. The last one counts skipped Redis *operations*, so one `/chat` adds several. The `RedisCircuitBreakerOpen` alert fires when the breaker has not been closed for 5 minutes. The alert rule renders, but its firing was **not measured (未量測)**: the drills were shorter than 5 minutes.

## Reproduce

Use a test cluster. On AKS, ArgoCD self-heal reverts manual changes, so pause auto-sync first and restore it afterwards. The backend must run with `fakeLlm.enabled=true`.

```bash
kubectl port-forward deploy/chatbot-backend 8000:8000
```

```bash
python3 scripts/drill_client.py write --out run.jsonl --seconds 120 --interval 0.1
```

Stop Redis (scaled-to-0 scenario) and note the time:

```bash
date +%s; kubectl scale deploy redis --replicas=0
```

Watch the breaker:

```bash
kubectl logs -f --timestamps deploy/chatbot-backend | grep "circuit breaker"
```

Recover:

```bash
kubectl scale deploy redis --replicas=1
```

Compare the periods (epoch seconds) and check for lost messages:

```bash
python3 scripts/drill_client.py stats --out run.jsonl --since <STOP_TIME> --until <RECOVER_TIME>
```

```bash
python3 scripts/drill_client.py verify --out run.jsonl
```

For the blackhole scenario, also point the Service at an address that never answers:

```bash
kubectl patch svc redis -p '{"spec":{"selector":{"app":"redis-down"}}}'
kubectl apply -f - <<'YAML'
apiVersion: discovery.k8s.io/v1
kind: EndpointSlice
metadata: {name: redis-blackhole, labels: {kubernetes.io/service-name: redis}}
addressType: IPv4
endpoints: [{addresses: ["192.0.2.1"], conditions: {ready: true}}]
ports: [{port: 6379, protocol: TCP}]
YAML
```

and undo it with:

```bash
kubectl delete endpointslice redis-blackhole && kubectl patch svc redis -p '{"spec":{"selector":{"app":"redis"}}}'
```

To measure without the breaker, deploy with `--set redis.breaker.enabled=false`.

## Known limitations

- **State is per pod.** Each replica trips and recovers on its own. While one pod's breaker is open and another's is closed, the second can briefly read a cache entry the first could not update.
- The list of keys to invalidate is in memory. If a pod restarts while its breaker is open, those keys are only cleaned up by the 30-minute TTL.
- The state changes only when requests arrive, so with no traffic the metric keeps its last value.
